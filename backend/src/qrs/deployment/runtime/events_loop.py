"""在已核验发布中消费带时间戳的输入流，以实际时钟驱动同一策略和账户会话。"""

import argparse
import hashlib
import json
import os
import secrets
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter_ns
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.accounts.read_timing import measure_read, read_scope
from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import AccountSnapshotChanged, BrokerQuote
from qrs.brokers.orders.working import account_read_pending
from qrs.config import get_settings
from qrs.deployment.controls.session_inputs import SETTLEMENT_WINDOW
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.releases.releases import verify_release
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.storage.event_journal import EventJournal
from qrs.strategy.definition.registry import get_strategy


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
    build_id: str
    run_id: str
    inbox_directory: Path


def continuous_events(
    core,
    session,
    stop=None,
    *,
    observations=None,
    protect=None,
    protection_deadline=None,
):
    """按发布节奏轮询输入；即使策略无信号，也继续核对在途委托和停单状态。"""
    interval = session.manifest.observation.poll_seconds
    expiry = session.manifest.execution_policy.authorization_expires_at
    stop = stop or threading.Event()
    inbox = getattr(core, "inbox", None)
    next_poll = session.clock.now()
    account = 0
    served_account = False
    drained = 0
    pending_until = None
    while not stop.is_set() and session.registry.permits_submission(
        session.manifest.deployment_id, session.clock.now()
    ):
        now = session.clock.now()
        if session.kill_switch.status().state == "halted" or expiry and now >= expiry:
            return
        grant = getattr(session, "session_grant", None)
        if (
            grant
            and now
            >= datetime.fromisoformat(grant["terms"]["closed"]) + SETTLEMENT_WINDOW
        ):
            return
        if inbox is None:
            items = list(core.poll_inputs(now))
            if grant and len(items) > 1:
                raise ValueError("时段输入每次只能推进一项已知事实")
            yield from (DeploymentEvent.model_validate(item) for item in items)
            if not items or not grant:
                yield DeploymentEvent(event_id="poll-" + now.isoformat())
                stop.wait(interval)
            continue
        sequence, changed, _ = inbox.snapshot()
        if observations:
            # 保护只消费已核实的成交增量，普通决策继续等待一致的账户快照。
            urgent = inbox.account_state()["urgent"]
            if protect and urgent > max(account, drained):
                protect()
                drained = urgent
            if observations[0]():
                observations.pop()
            else:
                core.receive_pending(now)
                inbox.wait(sequence, 0.01)
            continue
        facts = inbox.account_state()
        changed = facts["sequence"]
        # 只有带同代证明的整户观察才能消费普通通知。委托、成交和未知变更独立核验。
        outstanding = {k for k, v in facts["changes"].items() if v > account}
        if changed == facts["covered"] and outstanding <= {
            "valuation",
            "balance",
            "position",
        }:
            account = changed
        urgent = facts["urgent"] > account
        retry = protection_deadline() if protection_deadline else None
        if protect and (urgent and facts["urgent"] > drained or retry and now >= retry):
            # 先消费已落账的增量，普通账户事件仍须独立核实原票和整户。
            protect()
            drained = max(drained, facts["urgent"])
            retry = protection_deadline() if protection_deadline else None
        if account_read_pending(session):
            # 观察已返回但同连接的读取还未结束。原读取持有者负责归还，
            # 普通事件保留在原队列。即使原读取者失联也不可无限等待。
            if pending_until is None:
                seconds = getattr(
                    session.manifest.execution_policy, "protection_recheck_seconds", 0
                )
                pending_until = now + timedelta(seconds=seconds or 60)
            if now >= pending_until:
                raise TimeoutError("整户查询持有者未按期归还连接，禁止重复查询")
            core.receive_pending(now)
            inbox.wait(sequence, 0.01)
            continue
        pending_until = None
        if urgent or (
            changed != account
            and not served_account
            and outstanding - {"valuation", "balance", "position"}
        ):
            account = changed
            served_account = True
            yield DeploymentEvent(event_id=f"account-{now.isoformat()}-{changed}")
            continue
        events = core.poll_inputs(now)
        if not events:
            facts = inbox.account_state()
            changed = facts["sequence"]
        if not events and changed != account:
            kinds = {k for k, v in facts["changes"].items() if v > account}
            ordinary = bool(kinds) and kinds <= {"balance", "valuation", "position"}
            prefix = "account-ordinary" if ordinary else "account"
            account = changed
            served_account = True
            yield DeploymentEvent(event_id=f"{prefix}-{now.isoformat()}-{changed}")
            continue
        served_account = False
        if len(events) > 1:
            raise ValueError("唤醒式输入每轮只能冻结一项")
        if events or now >= next_poll:
            if now >= next_poll:
                next_poll += timedelta(
                    seconds=interval
                    * (1 + int((now - next_poll).total_seconds() // interval))
                )
            yield (
                DeploymentEvent.model_validate(events[0])
                if events
                else DeploymentEvent(event_id="poll-" + now.isoformat())
            )
            continue
        now = session.clock.now()
        deadline = min(next_poll, core.next_deadline(now), expiry or next_poll)
        if retry:
            deadline = min(deadline, max(now + timedelta(milliseconds=10), retry))
        inbox.wait(sequence, max(0, min(0.25, (deadline - now).total_seconds())))


def _start_observation(session, inputs, store, key, scheduled, reasons):
    """同一时刻仅允许一次查询，开始和完成分开留证。"""
    start = session.clock.now()
    before = inputs.inbox.account_state()
    reads = {}
    started = perf_counter_ns()
    proof = dict(
        event_id=key,
        connection=inputs.connection,
        scheduled=scheduled.isoformat(),
        started=start.isoformat(),
        before=before,
        reasons=reasons,
    )
    store.append("observation_started", proof, "observe-start:" + key)
    generator = session.poll_observation()

    def advance():
        """只核销起止间没有失效的普通唤醒，强制责任后续仍单独执行。"""
        try:
            with read_scope(reads, inputs.receive_pending):
                coverage = next(generator)
        except AccountSnapshotChanged as exc:
            store.append(
                "observation_complete",
                dict(
                    **proof,
                    acknowledged=False,
                    coverage=None,
                    completed=session.clock.now().isoformat(),
                    invalidation=str(exc),
                    reads=reads,
                    elapsed_ns=perf_counter_ns() - started,
                ),
                "observe-end:" + key,
            )
            return True
        if coverage is None:
            return False
        if inputs.connection != proof["connection"]:
            raise ConnectionError("账户观察中行情连接发生变化")
        valid = inputs.inbox.confirm_observation(before)
        at = session.clock.now()
        store.append(
            "observation_complete",
            dict(
                **proof,
                coverage=coverage,
                after=inputs.inbox.account_state(),
                acknowledged=valid,
                invalidation=None if valid else "account_changed",
                completed=at.isoformat(),
                elapsed_ns=perf_counter_ns() - started,
                late_seconds=max(0, (at - scheduled).total_seconds()),
                reads=reads,
            ),
            "observe-end:" + key,
        )
        return True

    return advance


def runtime_identity(manifest):
    """绑定可恢复的策略、输入源、账户、代码与依赖，允许同一实现更新部署授权。"""
    release = os.environ.get("QRS_RELEASE_ROOT")
    if release is None:
        return None
    from qrs.io import read_json

    files = read_json(Path(release) / "release.json")["files"]
    return frozen_runtime_identity(manifest, files)


def frozen_runtime_identity(manifest, files):
    """运行和跨策略交接均按已核验的同一发布文件集计算恢复身份。"""
    contract = manifest.model_dump(
        mode="json",
        include={
            "strategy_id",
            "symbols",
            "broker",
            "account_digest",
            "strategy_parameters",
            "native_model_sha256",
            "deployment_hook",
            "fixed_replay_run_id",
            "environment",
        },
    )
    contract["code"] = {
        k: v
        for k, v in files.items()
        if k.startswith(("backend/", "native_model/")) or k == "replay-inputs.json"
    }
    return hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()


def _same_decision(store, source, marker, grant, release):
    """逐笔唤醒只能核销无信号输入。真实决策还要逐一匹配上下文、记录与当日版本。"""
    key = source.payload["event_id"]
    original = store.event("context:" + key)
    if source.payload["decision"] is None:
        return (
            key.startswith(("account-", "poll-"))
            and source.payload["quotes"] == []
            and marker.payload["context"] is None
            and original is None
        )
    if not (
        original
        and original.kind == "strategy_input"
        and marker.payload["context"] == original.digest
        and source.sequence < original.sequence < marker.sequence
        and grant.payload["terms"]["revision"]["digest"]
        == source.payload["decision"]["input_version"]
        == original.payload["input_version"]
    ):
        return False
    version = original.payload["input_version"]
    when = datetime.fromisoformat(original.payload["decision_at"])
    records = [
        row
        for row in store.iter_kind_events(
            {"decision_record"},
            after_sequence=original.sequence,
            through_sequence=marker.sequence,
        )
        if row.payload.get("input_event_id") == version + ":" + when.isoformat()
    ]
    return (
        len(records) == 1
        and records[0].event_id == "decision:" + records[0].payload["decision_id"]
        and records[0].payload["release_id"] == release
        and records[0].payload["input_version"] == version
    )


def _finish_consumed(session, store):
    """停机核实后仅补同一事务已提交的消费回执。没有水位的旧决策保留缺口。"""
    source = store.latest_event("deployment_input")
    if not source:
        return
    key = source.payload["event_id"]
    marker = store.event("consumed:" + key)
    checkpoint = store.event("committed:" + key)
    if not marker and not checkpoint:
        return
    grant = store.latest_event("session_authorization")
    final = store.latest_event("vnpy_checkpoint")
    shutdown = store.latest_event("vnpy_shutdown")
    manifest = session.manifest
    if not (
        marker
        and checkpoint
        and grant
        and final
        and shutdown
        and session.shutdown_only
        and not session.armed
        and session.kill_switch.status().state == "halted"
        and shutdown.payload["state"] == "verified"
        and marker.kind == "market_input_state"
        and marker.payload["event_id"] == key
        and marker.payload["session"] == grant.payload["terms"]["session"]
        and marker.payload["source"] == source.digest
        and source.event_id == "input:" + key
        and grant.sequence < source.sequence < marker.sequence
        and _same_decision(store, source, marker, grant, manifest.release_id)
        and checkpoint.sequence == marker.sequence + 1
        and checkpoint.previous_digest == marker.digest
        and checkpoint.kind == final.kind == "vnpy_checkpoint"
        and checkpoint.payload["release"]
        == manifest.release_id
        == final.payload["release"]
        and checkpoint.payload["runtime_identity"] == final.payload["runtime_identity"]
        and set(checkpoint.payload["fills"]) <= set(final.payload["fills"])
        and set(checkpoint.payload["fees"]) <= set(final.payload["fees"])
        and checkpoint.sequence <= final.sequence < shutdown.sequence
    ):
        raise PermissionError("无法从同次决策、策略检查点与核实停机恢复行情水位")
    session.require_known_outcomes()
    rows = []
    started = store.event("observe-start:" + key)
    if started and not store.event("observe-end:" + key):
        # 旧连接的覆盖范围不可推断。另取原账户快照，保留中断事实。
        session.observe()
        rows.append(
            (
                "observation_complete",
                dict(
                    **started.payload,
                    acknowledged=False,
                    coverage=None,
                    invalidation="interrupted_before_recovery",
                    completed=session.clock.now().isoformat(),
                ),
                "observe-end:" + key,
            )
        )
    if not store.event("complete:" + key):
        rows.append(
            (
                "deployment_complete",
                dict(
                    event_id=key,
                    recovered=True,
                    consumed=marker.digest,
                    checkpoint=checkpoint.digest,
                    verified=shutdown.digest,
                    at=session.clock.now().isoformat(),
                ),
                "complete:" + key,
            )
        )
    if rows:
        store.append_many(rows, expected_tail=(shutdown.sequence, shutdown.digest))


def _observe_overnight(session, runtime, store, stop, opened):
    """在唯一发送者内处置盘后的已知传输故障。重连期间零发送，不覆盖任何否决。"""
    from qrs.deployment.controls.session_inputs import checked_cycle

    try:
        runtime.observe_carry()
        return
    except (ConnectionError, TimeoutError, RuntimeError) as error:
        manifest = session.manifest
        original = session.broker
        if (
            manifest.broker.kind != "ibkr"
            or manifest.environment != "paper"
            or not manifest.execution_policy.cycle_sessions
            or not runtime.stopping
            or runtime.market_inputs is not None
            or original.market_stream is not None
            or original.market_reader is not None
            or not original.carry_reconnectable(error)
        ):
            raise
        reason = type(error).__name__
    session._recovering_transport = True
    gate = session.kill_switch.epoch
    started = session.clock.now()
    limit = min(opened, started + timedelta(minutes=12))

    def verify():
        """开盘、人工停单、授权改变、归属变化或未知提交均立即中止重连。"""
        if stop.is_set():
            raise InterruptedError("隔夜重连已收到停止指令")
        if not started <= session.clock.now() < limit:
            raise TimeoutError("隔夜重连已到上限或开盘时间")
        if (
            session._writer is None
            or not session.armed
            or session.shutdown_only
            or session.kill_switch.blocked
            or session.kill_switch.epoch != gate
            or checked_cycle(session.registry, manifest, switch=session.kill_switch)
            != session.session_grant["cycle"]
        ):
            raise PermissionError("隔夜重连期间账户许可、写锁或开关已改变")
        session.require_known_outcomes()

    for attempt in range(1, 21):
        verify()
        delay = min(30, 2**attempt, (limit - session.clock.now()).total_seconds())
        store.append(
            "account_reconnection",
            dict(
                state="waiting",
                attempt=attempt,
                delay=delay,
                reason=reason,
                at=session.clock.now().isoformat(),
                deadline=limit.isoformat(),
            ),
        )
        session.broker.disconnect()
        stop.wait(max(0, delay))
        verify()
        try:
            session.reconnect_carry(original, runtime.gateway.specs)
            verify()
            runtime.observe_carry()
        except (ConnectionError, TimeoutError, RuntimeError) as error:
            if not session.broker.carry_reconnectable(error):
                raise
            reason = type(error).__name__
            continue
        verify()
        store.append(
            "account_reconnection",
            dict(
                state="verified",
                attempt=attempt,
                at=session.clock.now().isoformat(),
                since=started.isoformat(),
            ),
        )
        session._recovering_transport = False
        return
    raise TimeoutError("隔夜重连已达次数上限，保留停单与原票")


def _wait_session(session, runtime, store, day, stop):
    """保持唯一写者。盘后只核对账户和保护，下一日预热前重新验收独立日包。"""
    import exchange_calendars as calendars

    from qrs.deployment.controls.session_inputs import checked_cycle, derive_session
    from qrs.deployment.releases.input_revisions import read_input_revisions

    stop = stop or threading.Event()
    manifest = session.manifest
    registry = session.registry
    folder = registry.directory(manifest.deployment_id) / "session-inputs"
    opened = calendars.get_calendar("XNYS").session_open(day).to_pydatetime()
    interval = manifest.observation.poll_seconds
    while not stop.is_set():
        now = session.clock.now()
        checked_cycle(registry, manifest)
        if now >= opened:
            store.append(
                "session_pending", dict(session=day, reason="盘前未取得有效日包")
            )
            raise PermissionError("开盘前未核实日包，禁止补签或沿用昨日输入")
        _observe_overnight(session, runtime, store, stop, opened)
        now = session.clock.now()
        if now >= opened - timedelta(minutes=30):
            candidates = [
                row
                for row in read_input_revisions(folder)
                if row.publish_before == opened
                and row.strategy_id == manifest.strategy_id
            ]
            if candidates:
                return derive_session(registry, manifest, day, now)
        stop.wait(min(interval, max(0, (opened - now).total_seconds())))
    return None


def run_events(
    settings,
    manifest,
    events,
    *,
    confirm: bool,
    switch_from=None,
    stop=None,
    repair_shutdown=False,
    account_release=None,
    prepared=False,
):
    """从账户原状态恢复；未完成的外部动作需先核对，禁止重发。"""
    if manifest.observation_only or manifest.strategy_id is None:
        raise ValueError("纯观察发布禁止执行策略")
    if repair_shutdown and (
        manifest.native_model_sha256 or switch_from or events is None
    ):
        raise ValueError("停机修复只允许原 VN.py 发布的停机核对")
    if not manifest.symbols or len(set(manifest.symbols)) != len(manifest.symbols):
        raise ValueError("运行策略需要唯一的完整标的清单")
    proof = None
    cursor = 0
    if manifest.fixed_replay_run_id:
        from qrs.io import read_json

        comparison = read_json(
            Path(os.environ["QRS_RELEASE_ROOT"]) / "source-experiment-comparison.json"
        )
        if comparison["fixed_replay_run_id"] != manifest.fixed_replay_run_id:
            raise ValueError("固定回放运行与冻结发布不一致")
        from qrs.deployment.releases.replay import check_input, check_journal

        proof = read_json(Path(os.environ["QRS_RELEASE_ROOT"]) / "replay-inputs.json")[
            "inputs"
        ]
        if not proof or events is None:
            raise ValueError("固定回放需要完整的冻结依据和显式事件流")
    if manifest.native_model_sha256:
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
        from qrs.strategy.definition.mt5_build import producer_build_id

        run_id = secrets.token_hex(24)
        core = NativeStrategyInput(
            executable,
            manifest.native_model_sha256,
            parameters.model_dump(),
            manifest.account_digest,
            producer_build_id(folder, manifest.native_model_sha256),
            run_id,
            settings.runtime_root
            / "terminal_signals"
            / manifest.account_digest
            / run_id,
        )
    else:
        _, factory, parameters = get_strategy(manifest.strategy_id)
        parameters.model_validate(manifest.strategy_parameters)
        core = factory
    inputs = None
    hook = None
    if manifest.deployment_hook:
        from qrs.plugins import plugin_entries

        hook = plugin_entries("qrs.deployment_hooks")[manifest.deployment_hook].load()
        if manifest.native_model_sha256:
            inputs = hook(core)
    continuous = events is None
    scoped = manifest.execution_policy.session_scoped
    if (
        scoped
        and (account_release or switch_from or continuous != bool(hook))
        and not repair_shutdown
    ):
        raise PermissionError("按时段模拟必须使用同版独占的冻结输入入口")
    preview = scoped and not manifest.execution_policy.allow_order_submission
    if preview and (not continuous or repair_shutdown):
        raise PermissionError("无发送演练只允许冻结的持续输入")
    expires = manifest.execution_policy.authorization_expires_at
    if continuous and hook is None:
        raise ValueError("连续运行需要已冻结的 poll_inputs 输入适配器")
    staged = None
    if prepared:
        from .prepared_market import wait_prepared

        if (
            not (continuous and scoped and confirm and stop is not None)
            or not manifest.execution_policy.cycle_sessions
            or preview
            or manifest.environment != "paper"
            or manifest.broker.kind != "ibkr"
            or manifest.native_model_sha256
            or repair_shutdown
            or switch_from
            or account_release
        ):
            raise PermissionError("只允许受管的模拟周期在原账户停单期间准备行情")
        staged = wait_prepared(settings, manifest, core, hook, stop)
    if account_release:
        from .attached import AttachedSession, require_account_input

        if switch_from or repair_shutdown or not confirm:
            raise PermissionError("独立账户接入只接受已授权的同版输入")
        require_account_input(manifest, continuous=continuous)
        session = AttachedSession(settings, manifest, *account_release)
    else:
        try:
            session = BrokerDeploymentSession(settings, manifest)
        except BaseException:
            if staged:
                staged[0].disconnect()
            raise
    registry = session.registry

    def open_journal(journal, *, readonly=False):
        """读取当前部署与原始冻结身份匹配的持久日志。"""
        path = registry.directory(manifest.deployment_id) / "journals" / journal
        identity = JournalIdentity(
            deployment_id=manifest.deployment_id,
            release_id=journal,
            strategy_id=manifest.strategy_id,
            created_at=registry.get(manifest.deployment_id).baseline_at,
        )
        return EventJournal(
            identity,
            path,
            readonly=readonly,
            reuse_rollback=continuous and not readonly,
        )

    def shutdown_pending(journal):
        """持有账户锁后，只用原日志确认是否需要接续已中断的原生会话。"""
        if manifest.native_model_sha256:
            return False
        state = (
            open_journal(journal, readonly=True).latest_payload("vnpy_shutdown") or {}
        )
        return state.get("state") in {"running", "pending"}

    frozen_inputs = {}

    def recover(journal, switching):
        """在发送锁内核对事件、账户和新策略能否接续原检查点。"""
        nonlocal store, runtime, inputs, recovering_owner, cursor
        path = registry.directory(manifest.deployment_id) / "journals" / journal
        others = {p.parent.name for p in path.parent.glob("*/events.sqlite3")}
        if others and journal not in others:
            raise ValueError("存在其他发布的持续日志，需要先核对原活动发布")
        if switching and not (path / "events.sqlite3").is_file():
            raise ValueError("原发布的持续日志缺失")
        store = open_journal(journal)
        if proof is not None and not repair_shutdown:
            cursor = check_journal(
                proof,
                store.iter_kind_events({"deployment_input", "deployment_complete"}),
                complete=False,
            )
        pending = {
            e.event_id.removeprefix("input:")
            for e in store.iter_kind_events({"deployment_input"})
        }
        pending -= {
            e.event_id.removeprefix("complete:")
            for e in store.iter_kind_events({"deployment_complete"})
        }
        started_observation = store.latest_payload("observation_started")
        finished_observation = store.latest_payload("observation_complete")
        if started_observation and (
            not finished_observation
            or started_observation["event_id"] != finished_observation["event_id"]
        ):
            pending.add("observation:" + started_observation["event_id"])
        shutdown = store.latest_payload("vnpy_shutdown") or {}
        if repair_shutdown:
            if (
                switching
                or shutdown.get("state") not in {"pending", "running"}
                or registry.control(manifest.deployment_id)["state"] != "paused"
                or session.kill_switch.status().state != "halted"
            ):
                raise PermissionError("停机修复要求原发布待核对、部署暂停且账户停单")
            from qrs.io import sha256_file

            source = Path(__file__).resolve().parents[3]
            store.append(
                "shutdown_repair",
                {
                    "state": "started",
                    "release": manifest.release_id,
                    "runtime_identity": runtime_identity(manifest),
                    "maintenance_code": {
                        str(p.relative_to(source)): sha256_file(p)
                        for p in sorted(source.rglob("*.py"))
                        if "_frozen_plugins" not in p.parts
                    },
                    "checkpoint_digest": (
                        store.latest_event("vnpy_checkpoint").digest
                        if store.latest_event("vnpy_checkpoint")
                        else None
                    ),
                },
            )
        if pending and shutdown.get("state") not in {"pending", "running"}:
            raise ValueError("上次部署事件中断，需核对券商事实与事件日志")
        binding = runtime_identity(manifest)
        if carry := store.latest_payload("strategy_release_handoff"):
            if (
                carry["to_release"] != manifest.release_id
                or carry["runtime_identity"] != binding
                or not (continuous or repair_shutdown)
                or not hook
            ):
                raise PermissionError("带仓换版要求同一冻结发布和持续行情入口")
        prior = store.latest_payload("deployment_contract") or {}
        if store.latest_payload("generic_checkpoint") or (
            switching and (not binding or binding != prior.get("runtime_identity"))
        ):
            raise ValueError(
                "需要先核对原发布状态、委托及保护单，当前执行端禁止自动移交"
            )
        recovering_owner = not switching
        if manifest.native_model_sha256:
            from qrs.deployment.runtime.mt5.signals import TerminalSignals

            if not callable(getattr(inputs, "on_bar", None)):
                raise ValueError("原生终端缺少已冻结的目标转换入口")
            runtime = TerminalSignals(inputs, session, store, core)
        else:
            from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio

            if scoped and not session.shutdown_only:
                from qrs.deployment.controls.session_inputs import (
                    session_contracts,
                    verified_inputs,
                )

                grant = session.session_grant
                terms = grant["terms"]
                if prep := grant.get("cycle", {}).get("preparation"):
                    from qrs.deployment.controls.session_inputs import (
                        _cycle_binding,
                        _cycle_path,
                    )
                    from qrs.deployment.controls.strategy_transfer import (
                        verify_inheritance,
                    )

                    verify_inheritance(
                        _cycle_path(registry, manifest),
                        grant["cycle"],
                        _cycle_binding(registry, manifest),
                        store,
                        open_journal(prep["source"], readonly=True),
                    )
                frozen_inputs.clear()
                frozen_inputs.update(verified_inputs(terms))
                session.verified_contracts = {}

                def verify(*args):
                    """发送连接按当天独立资格审查，历史终态票据仅作核对。"""
                    evidence = session.broker.require_regular_session(*args)
                    if staged and evidence != staged[3]["contracts"]:
                        raise PermissionError("行情与发送端当日合约原件不一致")
                    session.verified_contracts.update(evidence)
                    store.append(
                        "session_contracts",
                        dict(session=terms["session"], contracts=evidence),
                    )

                session.contract_symbols = session_contracts(
                    core,
                    manifest,
                    terms,
                    store.latest_payload("vnpy_checkpoint"),
                    verify=verify if manifest.broker.kind == "ibkr" else None,
                )
            elif (
                scoped
                and session.shutdown_only
                and callable(getattr(core, "session_instruments", None))
            ):
                keys = store.latest_payload("vnpy_checkpoint")["symbols"]
                symbols = tuple(k.removesuffix(".SMART") for k in keys)
                if (
                    not symbols
                    or len(set(symbols)) != len(keys)
                    or not set(symbols) <= set(manifest.symbols)
                    or any(
                        key != symbol + ".SMART"
                        for key, symbol in zip(keys, symbols, strict=True)
                    )
                ):
                    raise PermissionError("停机合约与冻结发布不符")
                session.contract_symbols = symbols
            runtime = NativePortfolio(
                core,
                session,
                store,
                runtime_identity=binding,
            )
            if runtime.stopping:
                return
            if scoped:
                runtime.verify_carry()
                prior = store.latest_payload("session_authorization")
                restriction = "restricted:" + terms["session"]
                if prior and callable(
                    getattr(runtime.strategy.rule, "session_settlement", None)
                ):
                    previous = prior["terms"]["session"]
                    if previous != terms["session"] and not store.event(
                        "settled:" + previous
                    ):
                        store.append(
                            "session_restricted",
                            dict(session=terms["session"], missing=previous),
                            restriction,
                        )
                blocked = store.event(restriction)
                runtime.restriction = blocked.payload if blocked else None
                preflight = getattr(runtime.strategy.rule, "preflight", None)
                if preflight and not blocked:
                    preflight(
                        frozen_inputs,
                        terms["session"],
                        datetime.fromisoformat(terms["opened"]),
                        terms["revision"]["symbols"],
                    )
                store.append(
                    "session_authorization", grant, "session:" + terms["session"]
                )
            if hook:
                inputs = (
                    staged[1]
                    if staged
                    else hook(getattr(runtime.strategy, "rule", runtime.strategy))
                )
                if carry:
                    from .market_inputs import ScheduledMarketInputs

                    if not isinstance(inputs, ScheduledMarketInputs) or not callable(
                        getattr(inputs, "bind_inputs", None)
                    ):
                        raise PermissionError("带仓换版要求绑定已核准的持续行情")
                checkpoint = store.latest_payload("market_input_state")
                if staged and (checkpoint or carry or runtime.restriction):
                    raise PermissionError("准备交接只允许首日首次运行并已核实上日收盘")
                if (
                    not staged
                    and scoped
                    and grant.get("cycle", {}).get("preparation")
                    and terms["session"] == manifest.execution_policy.cycle_sessions[0]
                    and (
                        not checkpoint
                        or not store.latest_payload("prepared_market_handoff")
                    )
                ):
                    raise PermissionError("首日启动缺少原受管进程的连续行情")
                if scoped:
                    inputs.bind_session(
                        terms, registry.directory(manifest.deployment_id)
                    )
                if checkpoint and (
                    not scoped or checkpoint.get("session") == terms["session"]
                ):
                    inputs.load_state(checkpoint["state"])
                elif (
                    scoped
                    and grant.get("cycle", {}).get("continuation")
                    and terms["session"] == manifest.execution_policy.cycle_sessions[0]
                ):
                    from qrs.deployment.controls.startup_recovery import (
                        inherited_market,
                    )

                    if checkpoint or store.latest_payload("deployment_input"):
                        raise PermissionError("首个决策后不能恢复为空分钟账")
                    inputs.start_after_handoff(
                        inherited_market(
                            registry.directory(manifest.deployment_id),
                            grant["cycle"],
                            store,
                        )
                    )
                # 交接凭证只建立首个行情检查点。跨日保留账户和持仓，行情从新日包开始。
                elif checkpoint is None and (
                    handoff := store.latest_payload("protected_release_handoff")
                ):
                    from decimal import Decimal

                    from .market_inputs import ScheduledMarketInputs

                    protection = runtime.protection_coverage()
                    reference = runtime.input_reference
                    settled = (handoff.get("inline_review") or {}).get("closed_session")
                    if not reference and handoff.get("inline_review"):
                        inherited = store.latest_payload("inherited_strategy_input")
                        if (
                            not inherited
                            or handoff["target_identity"] != binding
                            or not handoff.get("minute_state")
                        ):
                            raise ValueError("持仓接续缺少内联日包或目标身份")
                        reference = {"version": inherited["input_version"]}
                    if (
                        manifest.environment != "paper"
                        or handoff["to_release"] != manifest.release_id
                        or not isinstance(inputs, ScheduledMarketInputs)
                        or not reference
                        or handoff["revision"] != reference["version"]
                        or (not protection and not settled)
                        or not all(p["confirmed"] for p in protection)
                        or {p["symbol"]: Decimal(p["owned"]) for p in protection}
                        != {k: Decimal(v) for k, v in handoff["protection"].items()}
                    ):
                        raise PermissionError("持仓接续的发布、输入或保护已变化")
                    if settled:
                        if (
                            not scoped
                            or manifest.broker.kind != "ibkr"
                            or grant["cycle"].get("repair", {}).get("closed_session")
                            != settled
                            or terms["session"]
                            != manifest.execution_policy.cycle_sessions[1]
                        ):
                            raise PermissionError("原结算与下一交易日授权不符")
                        # 原分钟仅作凭证。新行情必须从下一交易日的独立日包开始。
                        runtime._execution_start()
                    else:
                        inputs.start_after_handoff(handoff)
        if continuous and not callable(getattr(inputs, "poll_inputs", None)):
            raise ValueError("工作区输入入口缺少 poll_inputs")
        store.append(
            "deployment_contract",
            {
                "symbols": list(manifest.symbols),
                "release": manifest.release_id,
                "runtime_identity": binding,
            },
            "release:" + manifest.release_id,
        )

    def run_day():
        """按原生顺序消化一个交易日，包括收盘事件及仍在进行的整户请求。"""
        nonlocal cursor, staged
        if continuous and callable(getattr(inputs, "bind_inputs", None)):
            from qrs.deployment.runtime.input_resources import MarketInputResources

            if staged:
                from .prepared_market import attach_prepared

                attach_prepared(staged, session, runtime, store, stop)
                staged = None
            else:
                inputs.bind_inputs(
                    MarketInputResources(
                        session.broker,
                        getattr(session, "contract_symbols", manifest.symbols),
                    ),
                    session.clock.now(),
                )
            from .market_inputs import ScheduledMarketInputs

            if carry := store.latest_payload("strategy_release_handoff"):
                if (
                    not isinstance(inputs, ScheduledMarketInputs)
                    or inputs.lineage["revision"] != carry["input_revision"]
                    or inputs.opened.date().isoformat() != carry["session"]
                ):
                    raise PermissionError("交接后的实际行情未绑定核准的日包与交易日")

            if isinstance(inputs, ScheduledMarketInputs):
                from qrs.deployment.runtime.vnpy.portfolio import NativePortfolio

                if not isinstance(runtime, NativePortfolio):
                    raise ValueError("调度行情需要原生组合输入")
                runtime.market_inputs = inputs
        stream = (
            continuous_events(
                inputs,
                session,
                stop,
                observations=observations,
                protect=getattr(runtime, "drain_protection", None),
                protection_deadline=getattr(runtime, "next_protection_check", None),
            )
            if continuous
            else (DeploymentEvent.model_validate_json(line) for line in events)
        )
        adaptive = continuous and getattr(inputs, "inbox", None) is not None
        next_observe = session.clock.now()
        period = manifest.observation.poll_seconds
        previous_commit = None
        for event in stream:
            started = perf_counter_ns()
            event_started = session.clock.now()
            store.timings = []
            if (
                (stop and stop.is_set())
                or (expires and session.clock.now() >= expires)
                or session.kill_switch.status().state == "halted"
                or not registry.permits_submission(
                    manifest.deployment_id, session.clock.now()
                )
            ):
                break
            if scoped:
                terms = session.session_grant["terms"]
                opened = datetime.fromisoformat(terms["opened"])
                closed = datetime.fromisoformat(terms["closed"])
                if event_started >= closed + SETTLEMENT_WINDOW:
                    store.append(
                        "session_cutoff",
                        dict(
                            session=terms["session"],
                            event_id=event.event_id,
                            at=event_started.isoformat(),
                        ),
                    )
                    break
                if any(
                    not opened <= quote.observed_at <= closed for quote in event.quotes
                ):
                    raise ValueError("报价超出当日交易时段")
                if event.decision and (
                    event.decision.input_version != terms["revision"]["digest"]
                    or "session_inputs" in event.decision.features
                    or not opened <= event.decision.signal_at <= closed
                ):
                    raise ValueError("决策与当日授权输入或时段不符")
                if event_started >= closed:
                    if (
                        event.decision
                        and event.decision.signal_at == closed
                        and not runtime.restriction
                    ):
                        if not closed <= event.decision.available_at <= event_started:
                            raise ValueError("结算事实可知时间不符")
                        runtime.receive_settlement(event, frozen_inputs, event_started)
                        if continuous:
                            break
                    continue
            key = event.event_id
            previous = store.event("input:" + key)
            payload = event.model_dump(mode="json")
            if previous:
                if previous.payload != payload:
                    raise ValueError("同一部署事件身份对应不同内容")
                if store.event("complete:" + key):
                    continue
                raise ValueError("部署事件中断，需核对账户与日志后恢复")
            if proof is not None:
                check_input(proof, cursor, payload)
            source = store.append("deployment_input", payload, "input:" + key)
            skip_reason = session.begin_input() if account_release else None
            for quote in event.quotes:
                if manifest.broker.kind != "paper_sim" or (
                    not account_release
                    and not isinstance(session.broker, PaperSimBroker)
                ):
                    raise ValueError("外部券商会话只使用已授权的实时报价")
                if (
                    quote.symbol not in manifest.symbols
                    or quote.observed_at > session.clock.now()
                ):
                    raise ValueError("报价标的或可知时间无效")
                session.broker.process_quote(quote)
            if skip_reason:
                session.observe()
                store.append(
                    "deployment_complete",
                    dict(event_id=key, paused=True, reason=skip_reason),
                    "complete:" + key,
                )
                continue
            if event.decision and event.decision.signal_at > session.clock.now():
                raise ValueError("外部策略输入时间边界无效")
            persisted = perf_counter_ns()
            reads = {}
            progress = getattr(inputs, "receive_pending", None) if adaptive else None
            # 只在纯轮询到期后以本轮独立发起的全账户读取办理巡查。
            # 有行情决策、账户变化、原票、保护或强制核对时仍走独立读取。
            periodic_poll = (
                adaptive
                and scoped
                and manifest.environment == "paper"
                and key.startswith("poll-")
                and not event.decision
                and not event.quotes
                and not runtime.restriction
                and not runtime.observation_due
                and event_started >= next_observe
            )
            ordinary = (
                inputs.inbox.account_state()
                if periodic_poll or (adaptive and key.startswith("account-ordinary-"))
                else None
            )
            if scoped and runtime.restriction:
                event = event.model_copy(update={"decision": None})
            if scoped and event.decision:
                from copy import deepcopy

                event.decision.features["session_inputs"] = deepcopy(frozen_inputs)
            with read_scope(reads, progress):
                if (
                    scoped
                    and adaptive
                    and (
                        event.decision
                        or (
                            not source.payload["decision"]
                            and not event.quotes
                            and key.startswith(("account-", "poll-"))
                        )
                    )
                    and manifest.execution_policy.cycle_sessions
                    and getattr(runtime, "market_inputs", None) is inputs
                ):
                    batch = runtime.process(event, source=source)
                else:
                    batch = runtime.process(event)
            processed = perf_counter_ns()
            runtime_returned = session.clock.now()
            if adaptive:
                inputs.after_decision(session.clock.now())
            tail = []
            if (
                inputs is not None
                and not manifest.native_model_sha256
                and hasattr(inputs, "dump_state")
            ):
                tail.append(
                    (
                        "market_input_state",
                        {
                            "state": inputs.dump_state(),
                            **({"session": terms["session"]} if scoped else {}),
                        },
                        None,
                    )
                )
            now = session.clock.now()
            observation_late = (
                max(0, (now - next_observe).total_seconds()) if adaptive else None
            )
            reasons = []
            if not adaptive or now >= next_observe:
                reasons.append("periodic" if adaptive else "fixed")
            if key.startswith("account-"):
                reasons.append("account")
            if adaptive and runtime.observation_due:
                reasons.append("order")
            observation = None
            if reasons:
                schedule = min(now, next_observe)
                can_poll = (
                    adaptive
                    and callable(
                        getattr(type(session.broker), "poll_observation", None)
                    )
                    and callable(getattr(inputs, "receive_pending", None))
                )
                coverage = None
                if (
                    can_poll
                    and batch is not None
                    and ordinary
                    and (
                        (
                            periodic_poll
                            and reasons == ["periodic"]
                            and ordinary["sequence"] == ordinary["covered"]
                        )
                        or (
                            reasons == ["account"]
                            and key.endswith(f"-{ordinary['sequence']}")
                        )
                    )
                    and ordinary == inputs.inbox.account_state()
                ):
                    with (
                        read_scope(reads, progress),
                        measure_read("record_idle_observation"),
                    ):
                        coverage = (
                            session.record_ordinary(batch, scheduled=event_started)
                            if periodic_poll
                            else session.record_ordinary(batch)
                        )
                if coverage is not None:
                    acknowledged = inputs.inbox.confirm_observation(ordinary)
                    observation = dict(
                        reasons=reasons,
                        pending=False,
                        shared=True,
                        **(
                            {"scheduled": schedule.isoformat()} if periodic_poll else {}
                        ),
                        started=coverage["started_at"],
                        completed=session.clock.now().isoformat(),
                        connection=inputs.connection,
                        before=ordinary,
                        after=inputs.inbox.account_state(),
                        coverage=coverage,
                        acknowledged=acknowledged,
                        invalidation=None if acknowledged else "account_changed",
                    )
                elif can_poll:
                    if observations:
                        raise RuntimeError("已有未完成观察")
                    observations.append(
                        _start_observation(
                            session, inputs, store, key, schedule, reasons
                        )
                    )
                    observation = dict(reasons=reasons, pending=True)
                else:
                    before = session.clock.now()
                    with (
                        read_scope(reads, progress),
                        measure_read("independent_observation"),
                    ):
                        session.observe()
                    observation = dict(
                        reasons=reasons,
                        started=before.isoformat(),
                        completed=session.clock.now().isoformat(),
                        pending=False,
                    )
                if adaptive:
                    runtime.observation_due = False
                    if now >= next_observe:
                        next_observe += timedelta(
                            seconds=period
                            * (1 + int((now - next_observe).total_seconds() // period))
                        )
            if adaptive and event.decision:
                tail.append(
                    ("market_health", inputs.market_health(session.clock.now()), None)
                )
            elapsed = dict(
                input_ns=persisted - started,
                process_ns=processed - persisted,
                after_ns=perf_counter_ns() - processed,
                commits=store.timings,
                reads=reads,
                previous_tail_commit=previous_commit,
                observation_late_seconds=observation_late,
                observation=observation,
                account_wake=inputs.inbox.account_state() if adaptive else None,
                started_at=event_started.isoformat(),
                runtime_returned_at=runtime_returned.isoformat(),
            )
            receipt = {"event_id": key, "timing": elapsed}
            if not manifest.native_model_sha256:
                receipt["protection"] = runtime.protection_coverage()
            tail.append(
                (
                    "deployment_complete",
                    receipt,
                    "complete:" + key,
                )
            )
            store.timings = None
            commit_start = perf_counter_ns()
            store.append_many(tail)
            previous_commit = dict(
                event_id=key,
                elapsed_ns=perf_counter_ns() - commit_start,
                returned_at=session.clock.now().isoformat(),
            )
            cursor += 1
        finish_observation()

    def finish_observation():
        """停单或事件处理异常时先收完同一只读请求，避免原生收尾重入整户查询。"""
        if observations:
            import time

            # 收尾沿用原查询本身的硬期限。新成交继续投递，普通决策已经停止。
            runtime.stopping = True
            last_urgent = -1
            collect = observations.pop()
            while not collect():
                inbox = getattr(inputs, "inbox", None)
                urgent = inbox.account_state()["urgent"] if inbox else None
                if urgent is None or urgent != last_urgent:
                    runtime.drain_protection()
                    last_urgent = urgent
                time.sleep(0.01)
            runtime.stopping = False

    store = runtime = None
    observations = []
    failed = False
    acquired = False
    recovering_owner = False
    try:
        session.connect()
        if preview:
            session.start_preview(confirm=confirm, recover=recover)
        else:
            session.arm(
                confirm=confirm,
                switch_from=switch_from,
                recover=recover,
                shutdown_pending=shutdown_pending,
            )
        acquired = True
        if getattr(runtime, "stopping", False):
            runtime.close()
            if (
                scoped
                and manifest.execution_policy.cycle_sessions
                and session.shutdown_only
            ):
                _finish_consumed(session, store)
            if repair_shutdown:
                receipt = {
                    "state": "verified",
                    "release": manifest.release_id,
                    "authorization": "halted",
                }
                store.append("shutdown_repair", receipt)
                return receipt
            raise PermissionError("上次停机已核对，请检查中断事件后重新授权")
        if repair_shutdown:
            raise PermissionError("停机修复禁止进入正常策略运行")
        while True:
            run_day()
            days = manifest.execution_policy.cycle_sessions
            if (
                not days
                or not continuous
                or stop
                and stop.is_set()
                or session.kill_switch.status().state == "halted"
            ):
                break
            day = session.session_grant["terms"]["session"]
            index = days.index(day)
            if index + 1 == len(days) or not registry.permits_submission(
                manifest.deployment_id, session.clock.now()
            ):
                break
            if session.clock.now() < datetime.fromisoformat(
                session.session_grant["terms"]["closed"]
            ):
                raise PermissionError("当前时段尚未收盘，不能跨日")
            runtime.end_session(retain=True)
            close_stream = getattr(session.broker, "close_market_stream", None)
            if callable(close_stream):
                close_stream()
            grant = _wait_session(session, runtime, store, days[index + 1], stop)
            if grant is None:
                break
            runtime.release_resources()
            store.append("vnpy_shutdown", {"state": "verified"})
            session.session_grant = grant
            runtime = None
            recover(manifest.release_id, False)
            if runtime.stopping:
                raise PermissionError("隔夜接续存在未核实的停机")
    except BaseException as error:
        failed = True
        if session.armed or runtime is not None or recovering_owner:
            session.kill_switch.halt(f"strategy_runtime_failed:{type(error).__name__}")
            registry.transition(
                manifest.deployment_id,
                "paused",
                "策略运行失败，保留原始事件与待核对动作",
            )
        raise
    finally:
        try:
            try:
                if runtime is not None:
                    if not acquired and hasattr(runtime, "release_resources"):
                        runtime.release_resources(interrupted=True)
                    elif (
                        scoped
                        and not failed
                        and not runtime.stopping
                        and not (stop and stop.is_set())
                        and session.kill_switch.status().state != "halted"
                        and session.registry.permits_submission(
                            manifest.deployment_id, session.clock.now()
                        )
                    ):
                        runtime.end_session()
                    elif (
                        not continuous
                        and not failed
                        and not (stop and stop.is_set())
                        and (expires is None or session.clock.now() < expires)
                        and hasattr(runtime, "release_resources")
                        and session.registry.permits_submission(
                            manifest.deployment_id, session.clock.now()
                        )
                        and session.kill_switch.status().state != "halted"
                    ):
                        runtime.release_resources()
                    else:
                        try:
                            if (
                                failed
                                and observations
                                and account_read_pending(session)
                            ):
                                finish_observation()
                        finally:
                            runtime.close()
            finally:
                if continuous and not scoped and (session.armed or runtime is not None):
                    session.kill_switch.halt(
                        "strategy_session_finished_requires_review"
                    )
                    if registry.control(manifest.deployment_id)["state"] == "active":
                        registry.transition(
                            manifest.deployment_id,
                            "paused",
                            "本次持续会话已结束，等待核对及新授权",
                        )
        finally:
            try:
                if (
                    staged
                    and getattr(session.broker, "market_reader", None) is not staged[0]
                ):
                    staged[0].disconnect()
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
    parser.add_argument("--repair-shutdown", action="store_true")
    parser.add_argument("--via-account", action="store_true")
    args = parser.parse_args()
    release = args.directory.resolve()
    if not args.repair_shutdown and not Path(__file__).resolve().is_relative_to(
        release / "backend/src"
    ):
        raise ValueError("策略必须从冻结发布启动")
    verify_release(release, args.sha256)
    if args.repair_shutdown:
        snapshots = list(
            (release / "backend/src/qrs/_frozen_plugins").glob("*/manifest.json")
        )
        frozen = os.environ.get("QRS_FROZEN_PLUGIN_SNAPSHOT", "")
        if (
            len(snapshots) != 1
            or not frozen
            or Path(frozen).resolve() != snapshots[0].resolve()
            or Path(os.environ.get("QRS_RELEASE_ROOT", "")).resolve() != release
        ):
            raise ValueError("停机修复必须装配已核验原发布的唯一插件快照")
    manifest = load_deployment_manifest(release / "deployment.yaml")
    if not manifest.native_model_sha256:
        state = (
            get_settings().runtime_root
            / "vnpy"
            / manifest.account_digest
            / manifest.deployment_id
            / manifest.release_id
        )
        (state / ".vntrader").mkdir(parents=True, exist_ok=True)
        os.chdir(state)
    stop = threading.Event()

    def request_stop(signum, frame):
        """等当前金融动作完成后，由事件线程外的部署循环执行正式停机。"""
        stop.set()

    previous = (
        {
            sig: signal.signal(sig, request_stop)
            for sig in (signal.SIGTERM, signal.SIGINT)
        }
        if args.continuous
        else {}
    )
    try:
        result = run_events(
            get_settings(),
            manifest,
            None if args.continuous else sys.stdin,
            confirm=args.confirm,
            switch_from=args.switch_from,
            stop=stop,
            repair_shutdown=args.repair_shutdown,
            account_release=(release, args.sha256) if args.via_account else None,
            prepared=os.environ.pop("QRS_PREPARE_MARKET", None) == args.sha256,
        )
        if args.repair_shutdown:
            print(json.dumps(result, ensure_ascii=False))
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    main()
