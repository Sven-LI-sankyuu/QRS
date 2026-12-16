"""以独立本地账户回放已冻结的通道输入，停单和暂停后分别核对两份账本。"""

import getpass
import json
import subprocess
import sys
from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd

from qrs.config import get_settings
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import DataIndex
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.observation.observation_duty import duties
from qrs.deployment.query.trading_status import TradingStatusQuery
from qrs.deployment.releases.releases import prepare_release
from qrs.deployment.releases.replay import check_journal
from qrs.io import read_json, read_yaml, write_json, write_yaml
from qrs.storage.event_journal import EventJournal

# 前 72 个交易日包含预热与完整的一次突破、退出，逐条核验该前缀。
REPLAY_SESSIONS = 72
MANIFEST = "deployments/channel_paper/deployment.yaml"


def cli(*args, stream=None):
    """由当前解释器启动正式命令，原样保留错误。"""
    return subprocess.run(
        [sys.executable, "-m", "qrs.cli.app", "deployment", *map(str, args)],
        input=stream,
        text=True,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout


def close_paper(root, manifest):
    """每次操作独立核对身份，停单、暂停及各自读回互不阻塞。"""
    name = manifest.deployment_id
    report = dict(deployment=name, errors=[])
    for step in ("halt", "pause", "switch", "lifecycle", "account"):
        try:
            settings = get_settings()
            registry = Deployments(settings)
            instance = registry.get(name)
            if (
                settings.workspace_root != root
                or settings.storage_root != root / "storage"
                or instance.account_digest != manifest.account_digest
                or instance.environment != "paper"
                or instance.metadata["broker_manifest"] != MANIFEST
                or instance.metadata["broker_kind"] != "paper_sim"
            ):
                raise ValueError("模拟账户归属不符")
            if step == "halt":
                deployment_kill_switch(settings, name).halt(
                    "首秀结束", operator=getpass.getuser()
                )
            elif step == "pause":
                registry.transition(name, "paused", "首秀结束")
            elif step == "switch":
                report[step] = deployment_kill_switch(settings, name).status().state
            elif step == "lifecycle":
                report[step] = registry.control(name)["state"]
            else:
                state = TradingStatusQuery(settings).status(name)
                report.update(
                    issues=state["health"]["active_issues"],
                    gate=state["execution_gate"]["state"],
                    observers=list(duties(settings, name)),
                )
                broker = manifest.create_broker(settings)
                broker.connect()
                try:
                    snapshot = broker.account_snapshot()
                    report.update(
                        orders=len(broker.open_orders()),
                        positions=len(broker.positions()),
                        equity=str(snapshot.equity),
                        cash=str(snapshot.cash),
                        observed_at=snapshot.observed_at.isoformat(),
                    )
                finally:
                    broker.disconnect()
        except BaseException as exc:
            report["errors"].append(f"{step} {exc!r}")
    write_json(root / "cleanup.json", report)
    if (
        report["errors"]
        or report["switch"] != "halted"
        or report["lifecycle"] != "paused"
        or report["gate"] == "armed"
        or report["issues"]
        or report["observers"]
        or report["orders"]
        or report["positions"]
    ):
        raise RuntimeError(f"模拟退出需核查 {report}")
    return report


def simulate(root, base, data, parameters):
    """复用基准回测参数和数据池版本，行情可知时间与模拟券商报价时钟分开记录。"""
    settings = get_settings()
    path = root / MANIFEST
    raw = read_yaml(path)
    name = raw["deployment_id"]
    raw.update(
        symbols=data["symbols"],
        strategy_parameters=parameters,
        fixed_replay_run_id=base["run"],
    )
    raw["risk_limits"]["max_order_notional"] = parameters["capital"]
    broker_params = raw["broker"]["parameters"]
    spec = broker_params["symbols"]["TEST"]
    broker_params.update(
        initial_cash=str(parameters["capital"]),
        symbols={s: {**spec, "symbol": s} for s in data["symbols"]},
    )
    write_yaml(path, raw)
    manifest = load_deployment_manifest(path)
    if (
        manifest.broker.kind != "paper_sim"
        or manifest.environment != "paper"
        or manifest.broker.parameters["database"]
        != str(root / "storage/classic-channel/paper.db")
    ):
        raise ValueError("仅允许本批隔离模拟账户")
    cli(
        "register-manifest",
        path,
        "--name",
        "首秀模拟 · 通道突破观测账户",
        "--source-experiment-id",
        base["experiment"],
        "--cash-flow-coverage",
        "verified_no_external_flows",
    )
    registry = Deployments(settings)
    if (
        registry.control(name)["state"] != "paused"
        or registry.get(name).account_digest != manifest.account_digest
    ):
        raise ValueError("新账户身份或启用状态不符")
    release = root / "storage/release"
    receipt = prepare_release(settings, path, release)
    cli("account-owner", path, "claim", "--confirm")
    frame = read_feed_frame(
        DataIndex(settings),
        data["feed_id"],
        data["revision"],
        symbols=data["symbols"],
        start=data["start"],
        end_exclusive=data["end_exclusive"],
    ).sort_values("timestamp")
    frame = frame.head(REPLAY_SESSIONS)
    started = datetime.now(UTC)
    events = []
    for index, row in enumerate(frame.itertuples()):
        events.append(
            json.dumps(
                dict(
                    event_id=str(index),
                    quotes=[
                        dict(
                            symbol=row.symbol,
                            bid=row.close,
                            ask=row.close,
                            observed_at=datetime.now(UTC).isoformat(),
                        )
                    ],
                    decision=dict(
                        signal_at=(
                            row.available_at + pd.Timedelta(seconds=1)
                        ).isoformat(),
                        available_at=row.available_at.isoformat(),
                        input_version=data["feed_id"] + "@" + data["revision"],
                        features=dict(
                            bars={
                                row.symbol: {
                                    k: getattr(row, k)
                                    for k in ("open", "high", "low", "close", "volume")
                                }
                            }
                        ),
                    ),
                )
            )
        )
    original = None
    try:
        registry.transition(name, "active", "有限合成行情模拟")
        cli(
            "run-release",
            release,
            receipt["sha256"],
            "--confirm",
            stream="\n".join(events) + "\n",
        )
    except BaseException as exc:
        original = exc
        raise
    finally:
        try:
            report = close_paper(root, manifest)
        except BaseException as exc:
            if original is None:
                raise
            original.add_note(str(exc))
    journal = root / "storage/deployments" / name / "journals" / manifest.release_id
    log = EventJournal(
        JournalIdentity.model_validate(read_json(journal / "run.json")),
        journal,
        readonly=True,
    )
    records = log.load_events()
    shutdown = [e.payload["state"] for e in records if e.kind == "vnpy_shutdown"]
    if not shutdown or shutdown[-1] not in {"detached", "verified"}:
        raise ValueError(f"模拟停机尚未核实 {shutdown}")
    count = check_journal(
        read_json(release / "replay-inputs.json")["inputs"][:REPLAY_SESSIONS],
        records,
        complete=True,
    )
    broker = manifest.create_broker(settings)
    broker.connect()
    try:
        fills = [
            r
            for r in broker.fetch_statement_entries(started, datetime.now(UTC))
            if r.kind == "fill"
        ]
    finally:
        broker.disconnect()
    balance = Decimal(parameters["capital"]) + sum(r.cash_amount for r in fills)
    if (
        len(fills) < 2
        or count != REPLAY_SESSIONS
        or count != len(events)
        or balance != Decimal(report["cash"])
        or balance != Decimal(report["equity"])
    ):
        raise ValueError(f"模拟流水与权益不符 {balance} {len(fills)} {report}")
    return dict(
        **report,
        release=receipt["sha256"],
        fills=len(fills),
        inputs=count,
        shutdown=shutdown[-1],
        url="/deployments/" + name,
        started_at=started.isoformat(),
        replay_end=frame.available_at.max().isoformat(),
    )
