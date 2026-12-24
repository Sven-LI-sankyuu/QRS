"""自动策略晋级。按已登记执行内容划分证据范围，账户控制和人工操作不读取本文件。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.orders.identity import OrderBook
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock


class Criteria(BaseModel):
    """观察前固定最低样本、最长决策延时和报价年龄。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    sessions: int = Field(default=20, ge=1)
    cycles: int = Field(default=10, ge=1)
    decision_seconds: float = Field(default=10, gt=0)
    quote_seconds: float = Field(default=10, gt=0)


def fingerprint(manifest, files):
    """忽略网页、文案及本次到期时间，策略参数、执行代码、接入和风控改变均需复核。"""
    data = manifest.model_dump(
        mode="json",
        exclude={
            "release_id",
            "reference_differences",
            "reference_run_id",
            "fixed_replay_run_id",
            "execution_policy",
        },
    )
    data["files"] = {
        k: v
        for k, v in files.items()
        if k != "deployment.yaml"
        and not k.startswith(
            ("backend/src/qrs/web/", "backend/src/qrs/frontend/", "docs/")
        )
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def require_admitted(settings, manifest):
    """只约束成熟部署的自动启用，不参与普通行情循环、人工指令和收尾。"""
    folder = Deployments(settings).directory(manifest.deployment_id)
    path = folder / "maturity.json"
    if not path.exists():
        return
    state = read_json(path)
    if state["phase"] == "development":
        return
    binding = read_json(folder / "releases" / (manifest.release_id + ".json"))
    if (
        state["phase"] != "mature"
        or not binding.get("behavior")
        or binding["behavior"] != state["behavior"]
        or state.get("withdrawn")
    ):
        raise PermissionError(
            "成熟部署的自动执行内容未经验证，需保留原版本或显式退回开发期"
        )


def completed_cycles(rows, clients):
    """同一策略标的从零到持有再归零计一次，排除手工、底仓、跨界或无法归属的成交。"""
    volume = {}
    cycles = 0
    days = set()
    for row in sorted(rows, key=lambda x: (x.occurred_at, x.entry_id)):
        if row.kind != "fill" or row.client_order_id not in clients:
            continue
        status, day = clients[row.client_order_id]
        req = status.request
        if (
            row.order_id != status.order_id
            or not row.quantity
            or row.symbol != req.symbol
            or (row.quantity > 0) != (req.side == "buy")
        ):
            raise ValueError("原始逐笔与自动委托不符")
        old = volume.get(row.symbol, Decimal(0))
        current = old + row.quantity
        if old * current < 0 or req.reduce_only and abs(current) >= abs(old):
            raise ValueError("退出与策略持仓冲突")
        volume[row.symbol] = current
        cycles += int(not current)
        days.add(day)
    return dict(
        cycles=cycles,
        sessions=len(days),
        open_symbols=sum(bool(v) for v in volume.values()),
    )


def samples(settings, instance, folder, state):
    """从已验证停机的发布日志与券商原件取交集。未结单与未完成交接不计入。"""
    database = (
        settings.storage_root
        / "broker_trading"
        / instance.environment
        / instance.account_digest
        / "state.sqlite3"
    )
    since = datetime.fromisoformat(state["since"])
    clients = {}
    failures = []
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        book = OrderBook(db)
        for table in ("broker_submissions", "broker_cancellations"):
            if db.execute(
                f"SELECT 1 FROM {table} WHERE result IS NULL LIMIT 1"
            ).fetchone():
                failures.append(table)
        manual = set()
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='broker_manual_actions'"
        ).fetchone():
            manual = {
                r[0] for r in db.execute("SELECT client_id FROM broker_manual_actions")
            }
        entries = [
            BrokerStatementEntry.model_validate_json(raw)
            for (raw,) in db.execute("SELECT body FROM broker_statement_entries")
        ]
        stops = [
            json.loads(raw)
            for (raw,) in db.execute("SELECT body FROM deployment_kill_switch_events")
        ]
    if any(
        e["state"] == "halted"
        and e.get("trigger_source") != "manual"
        and datetime.fromisoformat(e["triggered_at"]) >= since
        for e in stops
    ):
        failures.append("risk_stop")
    for path in (folder / "journals").glob("*/run.json"):
        identity = JournalIdentity.model_validate(read_json(path))
        if (
            identity.deployment_id != instance.deployment_id
            or identity.release_id != path.parent.name
        ):
            raise ValueError("日志身份不符")
        binding = read_json(folder / "releases" / (identity.release_id + ".json"))
        if binding.get("behavior") != state["behavior"]:
            continue
        journal = EventJournal(identity, path.parent, readonly=True)
        submissions = []
        shutdown = None
        for event in journal.iter_events():
            if event.recorded_at < since:
                continue
            if event.kind == "vnpy_shutdown":
                shutdown = event.payload["state"]
            elif event.kind == "vnpy_submission":
                submissions.append(event.payload)
        if not submissions:
            continue
        if shutdown != "verified":
            failures.append("shutdown_not_verified")
            continue
        for item in submissions:
            client = item["client_id"]
            if not item.get("decision_id") or client in manual:
                continue
            status = book.actions.get(client)
            if (
                not status
                or status.request.model_dump(mode="json") != item["request"]
                or item["release_id"] != identity.release_id
            ):
                failures.append("order_not_verified")
                continue
            if status.request.replaces_order_id or status.state == "rejected":
                continue
            day = (
                datetime.fromisoformat(item["at"])
                .astimezone(ZoneInfo(instance.timezone))
                .date()
            )
            if client in clients:
                raise ValueError("跨发布重复认领原单")
            clients[client] = (status, day)
    return {
        **completed_cycles([x for x in entries if x.occurred_at >= since], clients),
        "failures": failures,
    }


def maturity(
    settings,
    key,
    action="status",
    *,
    release=None,
    criteria=None,
    operator=None,
    proof=None,
):
    """读取可重算证据。只有显式操作可晋级、撤销证据或退回，所有转变均保留历史。"""
    registry = Deployments(settings)
    instance = registry.get(key)
    if not instance.strategy_id:
        raise ValueError("纯账户没有自动策略成熟度")
    folder = registry.directory(key)
    path = folder / "maturity.json"
    with exclusive_lock(folder / "maturity.lock"):
        state = (
            read_json(path) if path.exists() else dict(phase="development", history=[])
        )
        if action != "status" and not (operator and operator.strip()):
            raise ValueError("变更须记录授权操作者")
        at = datetime.now(UTC).isoformat()
        if action == "observe":
            if state["phase"] == "mature" or state.get("since"):
                raise PermissionError("不得追溯修改观察标准")
            if not release or Path(release).name != release:
                raise ValueError("指定已登记候选")
            binding = read_json(folder / "releases" / (release + ".json"))
            if not binding.get("behavior") or binding["deployment_id"] != key:
                raise ValueError("发布没有可核验执行摘要")
            state.update(
                behavior=binding["behavior"],
                since=at,
                criteria=Criteria.model_validate(criteria or {}).model_dump(),
            )
        elif action == "development":
            state = dict(phase="development", history=state["history"])
        elif action == "withdraw":
            state["withdrawn"] = True
        elif action not in {"status", "promote"}:
            raise ValueError("未知成熟度操作")
        result = dict(eligible=False, environment=instance.environment)
        if state.get("since") and action in {"status", "promote"}:
            facts = samples(settings, instance, folder, state)
            limits = state["criteria"]
            ready = not (
                state.get("withdrawn") or facts["failures"] or facts["open_symbols"]
            )
            result.update(
                facts,
                eligible=bool(
                    ready and all(facts[k] >= limits[k] for k in ("sessions", "cycles"))
                ),
            )
        if action == "promote":
            if not result["eligible"] or state["phase"] != "development" or not proof:
                raise PermissionError("自动交易周期或故障验证不完整")
            evidence = read_json(proof)
            if (
                evidence.get("behavior") != state["behavior"]
                or evidence.get("environment") != instance.environment
            ):
                raise ValueError("验收证据不属于本执行版本")
            for k in ("decision_seconds", "quote_seconds"):
                if not 0 <= evidence[k] <= state["criteria"][k]:
                    raise ValueError("响应或行情时效验收未通过")
            for k in (
                "parity",
                "funding",
                "protection",
                "partial",
                "disconnect",
                "intervention",
                "restart",
                "reconciliation",
            ):
                item = evidence[k]
                artifact = (proof.parent / item["file"]).resolve(strict=True)
                if (
                    item["passed"] is not True
                    or not artifact.stat().st_size
                    or hashlib.file_digest(artifact.open("rb"), "sha256").hexdigest()
                    != item["sha256"]
                ):
                    raise ValueError("验收附件不完整或被修改")
            state.update(phase="mature", proof=evidence)
        if action != "status":
            state["history"].append(
                dict(
                    action=action,
                    at=at,
                    operator=operator,
                    assessment=result,
                    basis={k: v for k, v in state.items() if k != "history"},
                )
            )
            atomic_json(path, state)
        return dict(
            phase=state["phase"],
            criteria=state.get("criteria"),
            since=state.get("since"),
            withdrawn=state.get("withdrawn", False),
            **result,
        )
