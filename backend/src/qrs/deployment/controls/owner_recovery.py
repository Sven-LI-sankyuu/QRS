"""核对模拟账户停机、原账本和连续观察，为失联主机迁移及带仓换版提供同一证据。"""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from qrs.brokers.accounts.evidence import handoff_version
from qrs.brokers.accounts.ownership import recover_paper_owner
from qrs.brokers.adapters.ibkr.execution_history import report_coverage
from qrs.brokers.contracts import BrokerAccountSnapshot
from qrs.brokers.risk.stop import control_chain
from qrs.config import Settings
from qrs.deployment.controls.protected_handoff import (
    check_tickets,
    protected_positions,
    required,
)
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import (
    DeploymentManifest,
    load_deployment_manifest,
)
from qrs.deployment.observation.broker_observation import account_database
from qrs.deployment.observation.observation_duty import observations
from qrs.deployment.releases.releases import verify_release
from qrs.io import read_json
from qrs.ops.configuration import load_config
from qrs.ops.query import service_rows
from qrs.ops.store import OpsStore
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock


@dataclass(frozen=True)
class Ledger:
    """提供账户锁使用的路径和身份，不装配交易端或登录券商。"""

    settings: Settings
    database: Path
    manifest: DeploymentManifest


def _checkpoint(source: EventJournal) -> tuple[dict[str, Any], str]:
    """核对整个日志链、已结束的输入和最后一次原生停机。"""
    pending = set()
    last = None
    for event in source.iter_events():
        last = event
        if event.kind == "deployment_input":
            pending.add(event.event_id.removeprefix("input:"))
        elif event.kind == "deployment_complete":
            pending.remove(event.event_id.removeprefix("complete:"))
    cp = source.latest_event("vnpy_checkpoint")
    context = source.latest_event("strategy_input")
    contract = source.latest_payload("deployment_contract")
    started = source.latest_payload("observation_started")
    completed = source.latest_payload("observation_complete")
    if not (
        not pending
        and last
        and last.kind == "vnpy_shutdown"
        and last.payload["state"] == "verified"
        and cp
        and context
        and contract
        and started
        and completed
        and isinstance(source.config, JournalIdentity)
        and context.sequence < cp.sequence < last.sequence
        and cp.payload["input_reference"]["version"] == context.payload["input_version"]
        and cp.payload["release"] == source.config.release_id
        and cp.payload["runtime_identity"] == contract["runtime_identity"]
        and started["event_id"] == completed["event_id"]
    ):
        raise ValueError("缺少完整停机、检查点或仍有未完成输入")
    work = cp.payload["instructions"]
    required(
        set(work["intents"]) == set(work["done"]) | set(work["retired"])
        and not work["done"].keys() & set(work["retired"])
        and set(work["done"].values()) == set(cp.payload["tickets"]),
        "策略仍有未完成动作",
    )
    return cp.payload, last.digest


def _observer(settings: Settings, instance: Deployment) -> tuple[int, str, datetime]:
    """只认当前管家核实的唯一持续观察进程和本次启动后收到的整户事实。"""
    specs, path, _ = load_config(
        settings.config_root / "ops/services.yaml", settings=settings
    )
    services = {
        s.service_id: s
        for s in specs
        if s.deployment_id == instance.deployment_id and s.observation_release
    }
    rows = service_rows(OpsStore.read(path), services)
    required(
        len(rows) == 1 and rows[0]["actual_state"] == "running", "无法确认唯一观察进程"
    )
    row = rows[0]
    duty = observations(settings, instance)[row["service_id"]]
    required(
        duty["state"] == "verified" and duty["started_at"] == row["started_at"],
        "观察快照或进程已变更",
    )
    return row["pid"], duty["release"], datetime.fromisoformat(row["started_at"])


def _review(
    db: sqlite3.Connection,
    manifest: DeploymentManifest,
    state: dict[str, Any],
    observer: tuple[int, str, datetime],
    now: datetime,
) -> dict[str, Any]:
    """在原账本写锁内逐票校验，所有持仓必须属于策略或原清单明确排除的资产。"""
    chain = control_chain(db)
    required(chain and chain[-1][1].state == "halted", "账户须保持停单")
    sender = db.execute(
        "SELECT deployment,release,journal,ledger FROM active_sender WHERE id=1"
    ).fetchone()
    required(
        sender
        == (manifest.deployment_id, manifest.release_id, manifest.release_id, ""),
        "原发送发布已变化",
    )
    required(
        not db.execute(
            "SELECT 1 FROM broker_submissions WHERE result IS NULL LIMIT 1"
        ).fetchone()
        and not db.execute(
            "SELECT 1 FROM broker_cancellations WHERE result IS NULL LIMIT 1"
        ).fetchone(),
        "存在未知提交或撤单",
    )
    check_tickets(db, state)
    pid, release, started = observer
    rows = db.execute(
        "SELECT at,body FROM broker_observations ORDER BY at DESC LIMIT 2"
    ).fetchall()
    required(len(rows) == 2, "需要连续两份账户观察")
    prior = None
    for at, raw in rows:
        body = json.loads(raw)
        account = BrokerAccountSnapshot.model_validate(body["account"])
        seen = datetime.fromisoformat(at)
        required(
            body["observer_pid"] == pid
            and body["release_id"] == release
            and seen == account.observed_at
            and started <= seen
            and 0 <= (now - seen).total_seconds() < 45
            and account.cash_by_currency
            and account.currency in account.cash_by_currency,
            "需要本次观察进程的新鲜整户快照和原币资金",
        )
        retained = {
            p["symbol"]: Decimal(p["quantity"])
            for p in body["positions"]
            if p["symbol"] in manifest.risk_limits.allocation_excluded_symbols
        }
        positions = protected_positions(state, body, manifest.account_digest, retained)
        summary = dict(
            positions=positions,
            retained={k: str(v) for k, v in retained.items()},
            cash=body["account"]["cash_by_currency"],
            stops={
                o["order_id"]: [
                    o["request"][k]
                    for k in ("symbol", "quantity", "stop_price", "time_in_force")
                ]
                for o in body["open_orders"]
            },
        )
        required(
            prior is None or prior == summary, "两次观察的资金、持仓或保护发生变化"
        )
        prior = summary
    return dict(stop_event=len(chain), observer=release, observer_pid=pid, **summary)


@contextmanager
def reviewed_source(
    settings: Settings, deployment_id: str
) -> Iterator[
    tuple[Ledger, dict[str, Any], Callable[[sqlite3.Connection], dict[str, Any]]]
]:
    """固定源日志和登记，调用方必须在同一账户写事务中复验回执。"""
    registry = Deployments(settings)
    instance = registry.get(deployment_id)
    root = registry.directory(deployment_id)
    database = account_database(settings, instance)
    required(
        instance.environment == "paper"
        and instance.metadata.get("broker_kind") == "ibkr",
        "仅支持盈透模拟部署",
    )
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute(
            "SELECT release FROM active_sender WHERE deployment=? AND id=1",
            (deployment_id,),
        ).fetchone()
    required(row, "找不到原发送发布")
    release = row[0]
    receipt = next(
        (r for r in registry.releases(deployment_id) if r["release_id"] == release),
        None,
    )
    if not receipt:
        raise ValueError("原发布未登记")
    bundle = root / "release_bundles" / release
    verify_release(bundle, receipt["sha256"])
    manifest = load_deployment_manifest(bundle / "deployment.yaml")
    folder = root / "journals" / release
    identity = JournalIdentity.model_validate(read_json(folder / "run.json"))
    required(
        identity.deployment_id == manifest.deployment_id == deployment_id
        and identity.release_id == manifest.release_id == release
        and identity.strategy_id == manifest.strategy_id == instance.strategy_id
        and manifest.account_digest == instance.account_digest
        and manifest.environment == "paper"
        and manifest.broker.kind == "ibkr"
        and manifest.broker.parameters.get("profile") == instance.connection_profile_id
        and not manifest.observation_only,
        "部署、账户、日志与冻结发布不一致",
    )
    source = EventJournal(identity, folder, readonly=True)
    with exclusive_lock(source.lock_path):
        state, tip = _checkpoint(source)
        start = manifest.observation.statement_start or instance.baseline_at
        required(start >= instance.baseline_at, "执行流水起点早于账户期初")
        zone = ZoneInfo(manifest.broker.parameters["report_timezone"])
        now = datetime.now(UTC)
        end = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            before = handoff_version(db, start, end)
        coverage = report_coverage(
            database,
            now,
            paper_account=instance.account_digest,
            required_start=start,
        )
        required(
            coverage
            and coverage["state"] == "verified"
            and datetime.fromisoformat(coverage["at"]) == end,
            "原发布已结日逐笔历史尚未核清",
        )
        with exclusive_lock(registry.root / "registry.lock"):
            control = registry.control(deployment_id)
            required(
                control["state"] == "paused"
                and registry.get(deployment_id) == instance,
                "部署必须保持原登记且暂停",
            )
            observer = _observer(settings, instance)

            def verify(db: sqlite3.Connection) -> dict[str, Any]:
                """在更换登记的事务中再次读取账户和停单链。"""
                required(
                    datetime.now(zone).date() == end.date()
                    and before == handoff_version(db, start, end),
                    "核对期间交易日或账户事实已变更",
                )
                return dict(
                    deployment=deployment_id,
                    revision=control["revision"],
                    release=release,
                    shutdown=tip,
                    history_through=coverage["at"],
                    history_version=before,
                    **_review(db, manifest, state, observer, datetime.now(UTC)),
                )

            yield Ledger(settings, database, manifest), state, verify


def recover_owner(
    settings: Settings,
    deployment_id: str,
    destroyed_host: str,
    confirm_review: str | None = None,
) -> dict[str, Any]:
    """先预检并展示交接范围。确认原机销毁时在原锁内重新核对，保持暂停和停单。"""
    with reviewed_source(settings, deployment_id) as (ledger, _, verify):
        return recover_paper_owner(
            ledger, destroyed_host, verify=verify, confirm_review=confirm_review
        )
