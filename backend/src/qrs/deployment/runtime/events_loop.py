"""在已核验发布中消费带时间戳的输入流，以实际时钟驱动同一策略和账户会话。"""

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerQuote
from qrs.config import get_settings
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.releases.releases import verify_release
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.storage.event_journal import EventJournal
from qrs.strategy.definition.registry import get_strategy
from qrs.strategy.runtime.driver import GenericStrategyRuntimeAdapter


class DecisionInput(BaseModel):
    """决策绑定原始特征、版本及实际可知时刻。"""

    model_config = ConfigDict(extra="forbid")
    available_at: AwareDatetime
    signal_at: AwareDatetime
    input_version: str = Field(min_length=1)
    features: dict[str, Any]
    model_digests: tuple[str, ...] = ()


class DeploymentEvent(BaseModel):
    """每条消息显式标明身份，可只推进报价和部分成交。"""

    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(min_length=1)
    quotes: tuple[BrokerQuote, ...] = ()
    decision: DecisionInput | None = None


@dataclass(frozen=True)
class NativeStrategyInput:
    """为受信输入适配器提供已冻结的程序、参数和账户身份，发送权限留在平台。"""

    executable: Path
    sha256: str
    parameters: dict
    account_digest: str


def continuous_events(core, session):
    """按发布节奏轮询输入；即使策略无信号，也继续核对在途委托和停单状态。"""
    interval = session.manifest.observation.poll_seconds
    expiry = session.manifest.execution_policy.authorization_expires_at
    while session.registry.permits_submission(
        session.manifest.deployment_id, session.clock.now()
    ):
        now = session.clock.now()
        if session.kill_switch.status().state == "halted" or expiry and now >= expiry:
            return
        events = core.poll_inputs(now)
        yield from (DeploymentEvent.model_validate(item) for item in events)
        yield DeploymentEvent(event_id="poll-" + now.isoformat())
        time.sleep(interval)


def run_events(settings, manifest, events, *, confirm: bool, switch_from=None):
    """从账户原状态恢复；未完成的外部动作需先核对，禁止重发。"""
    if manifest.observation_only or manifest.strategy_id is None:
        raise ValueError("纯观察发布禁止执行策略")
    if not manifest.symbols or len(set(manifest.symbols)) != len(manifest.symbols):
        raise ValueError("运行策略需要唯一的完整标的清单")
    if manifest.native_model_sha256:
        import os

        from qrs.io import read_json, sha256_file
        from qrs.strategy.definition.mt5 import Mt5Registration

        folder = Path(os.environ["QRS_RELEASE_ROOT"]) / "native_model"
        record = Mt5Registration.model_validate(read_json(folder / "registration.json"))
        executable = folder / (record.program + ".ex5")
        if (
            record.definition.strategy_id != manifest.strategy_id
            or sha256_file(executable) != manifest.native_model_sha256
        ):
            raise ValueError("原生运行与冻结模型身份不符")
        parameters = record.registration()[2].model_validate(
            manifest.strategy_parameters
        )
        core = NativeStrategyInput(
            executable,
            manifest.native_model_sha256,
            parameters.model_dump(),
            manifest.account_digest,
        )
    else:
        _, factory, parameters = get_strategy(manifest.strategy_id)
        core = factory(
            **parameters.model_validate(manifest.strategy_parameters).model_dump()
        )
    if manifest.deployment_hook:
        from qrs.plugins import plugin_entries

        hook = plugin_entries("qrs.deployment_hooks")[manifest.deployment_hook].load()
        core = hook(core)
    if not callable(getattr(core, "decide", None)) and not callable(
        getattr(core, "on_bar", None)
    ):
        raise ValueError("策略未实现可部署的中性决策合同")
    continuous = events is None
    if continuous and not callable(getattr(core, "poll_inputs", None)):
        raise ValueError("连续运行需要已冻结的 poll_inputs 输入适配器")
    session = BrokerDeploymentSession(settings, manifest)
    registry = session.registry

    def recover(journal, switching):
        """在发送锁内核对事件、账户和新策略能否接续原检查点。"""
        nonlocal store, runtime
        path = registry.directory(manifest.deployment_id) / "journals" / journal
        others = {p.parent.name for p in path.parent.glob("*/events.sqlite3")}
        if others and journal not in others:
            raise ValueError("存在其他发布的持续日志，需要先核对原活动发布")
        if switching and not (path / "events.sqlite3").is_file():
            raise ValueError("原发布的持续日志缺失")
        identity = JournalIdentity(
            deployment_id=manifest.deployment_id,
            release_id=journal,
            strategy_id=manifest.strategy_id,
            created_at=registry.get(manifest.deployment_id).baseline_at,
        )
        store = EventJournal(identity, path)
        pending = {
            e.event_id.removeprefix("input:")
            for e in store.iter_kind_events({"deployment_input"})
        }
        pending -= {
            e.event_id.removeprefix("complete:")
            for e in store.iter_kind_events({"deployment_complete"})
        }
        if pending:
            raise ValueError("上次部署事件中断，需核对券商事实与事件日志")
        runtime = GenericStrategyRuntimeAdapter(
            core, session, store, symbols=manifest.symbols
        )
        if switching:
            from qrs.strategy.definition.core import core_state

            checkpoint = store.latest_payload("generic_checkpoint")
            if runtime.pending or (
                checkpoint and checkpoint["state"] != core_state(core)
            ):
                raise ValueError("检查点未结或新策略无法完整恢复原状态")
            baseline = store.latest_payload("deployment_contract")
            if not baseline or baseline["symbols"] != list(manifest.symbols):
                raise ValueError("检查点标的与新发布不一致")
        store.append(
            "deployment_contract",
            {"symbols": list(manifest.symbols), "release": manifest.release_id},
            "release:" + manifest.release_id,
        )

    store = runtime = None
    try:
        session.connect()
        session.arm(confirm=confirm, switch_from=switch_from, recover=recover)
        stream = (
            continuous_events(core, session)
            if continuous
            else (DeploymentEvent.model_validate_json(line) for line in events)
        )
        for event in stream:
            key = event.event_id
            previous = store.event("input:" + key)
            payload = event.model_dump(mode="json")
            if previous:
                if previous.payload != payload:
                    raise ValueError("同一部署事件身份对应不同内容")
                if store.event("complete:" + key):
                    continue
                raise ValueError("部署事件中断，需核对账户与日志后恢复")
            store.append("deployment_input", payload, "input:" + key)
            runtime.expire_pending()
            for quote in event.quotes:
                if not isinstance(session.broker, PaperSimBroker):
                    raise ValueError("外部券商会话只使用已授权的实时报价")
                if (
                    quote.symbol not in manifest.symbols
                    or quote.observed_at > session.clock.now()
                ):
                    raise ValueError("报价标的或可知时间无效")
                session.broker.process_quote(quote)
            for _ in range(3):
                orders = runtime.activate()
                if not orders or any(
                    order.state in {"open", "partially_filled"} for order in orders
                ):
                    break
            if event.decision:
                decision = event.decision
                if decision.signal_at > session.clock.now():
                    raise ValueError("外部策略输入时间边界无效")
                runtime.decide(
                    features=decision.features,
                    input_version=decision.input_version,
                    available_at=decision.available_at,
                    decision_at=None if continuous else decision.signal_at,
                    model_digests=decision.model_digests,
                    decision_id=key,
                )
            runtime.observe()
            store.append("deployment_complete", {"event_id": key}, "complete:" + key)
    finally:
        session.disconnect()


def main():
    """重验发布完整性，通过标准输入接收逐行 JSON，文件结束即释放账户。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--switch-from")
    parser.add_argument("--continuous", action="store_true")
    args = parser.parse_args()
    release = args.directory.resolve()
    if not Path(__file__).resolve().is_relative_to(release / "backend/src"):
        raise ValueError("策略必须从冻结发布启动")
    verify_release(release, args.sha256)
    run_events(
        get_settings(),
        load_deployment_manifest(release / "deployment.yaml"),
        None if args.continuous else sys.stdin,
        confirm=args.confirm,
        switch_from=args.switch_from,
    )


if __name__ == "__main__":
    main()
