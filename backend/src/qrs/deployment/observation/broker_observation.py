"""把标准券商原始事实投影到既有部署历史，复用净值、持仓及网页查询。

只读账户状态库，在原观察锁内幂等追加历史并原子发布观察代。基线必须来自实际
账户查询，不补造期初；账户标识在公开视图中仅保留摘要。
"""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from qrs.brokers.accounts.evidence import watermark
from qrs.data.instruments.calendar import session_clock, session_date
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.observation.account_summary import observe_account_summary
from qrs.deployment.observation.observation_contracts import (
    ObservationView,
    generation_access,
    read_generation,
)
from qrs.io import read_json, sha256_file
from qrs.storage.atomic import atomic_json

from .observation_history import append_history
from .statement_sources import observe_statement_sources


def account_database(settings, instance):
    """定位独立于发布版本的账户状态库。"""
    return (
        settings.storage_root
        / "broker_trading"
        / instance.environment
        / instance.account_digest
        / "state.sqlite3"
    )


def _pending_fees(database, state, statements):
    """只跟踪未配对流水。旧代首次接管时分批短读，退出数据库事务后再核销。"""
    pending = set(state.get("pending_fees", []))
    prepaid = set(state.get("unmatched_fees", []))

    def apply(entries):
        """兼容费用先于对应成交写入的顺序。"""
        for _, body, *_ in entries:
            row = json.loads(body)
            if row["kind"] in ("fill", "conversion"):
                key = row["entry_id"]
                if row["commission"] is None and key not in prepaid:
                    pending.add(key)
                prepaid.discard(key)
            elif (
                row["kind"] == "fee"
                and row.get("linked_entry_id")
                and row["commission"] is not None
            ):
                key = row["linked_entry_id"]
                if key not in pending:
                    prepaid.add(key)
                pending.discard(key)

    if "pending_fees" not in state and state["statements"]:
        mark = 0
        with closing(
            sqlite3.connect(
                database.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2
            )
        ) as db:
            while mark < state["statements"]:
                rows = db.execute(
                    "SELECT rowid,body FROM broker_statement_entries "
                    "WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT 1000",
                    (mark, state["statements"]),
                ).fetchall()
                if not rows:
                    raise ValueError("旧观察水位对应的券商流水缺失")
                apply(rows)
                mark = rows[-1][0]
    apply(statements)
    state["pending_fees"] = sorted(pending)
    state["unmatched_fees"] = sorted(prepaid)
    return len(pending)


def publish_broker_observation(
    settings, deployment_id, *, reset_from: Path | None = None
):
    """重置时只从停写的旧视图继承两个版本号，快照、分区和账户摘要从新账重建。"""
    from qrs.storage.locking import exclusive_lock

    registry = Deployments(settings)
    instance = registry.get(deployment_id)
    if instance.metadata.get("observation_source") == "statement":
        raise ValueError("独立报表观察部署不能发布券商会话事实")
    database = account_database(settings, instance)
    directory = settings.storage_root / "deployment_views" / deployment_id
    with exclusive_lock(directory / "observer.lock", wait=True):
        previous = (
            read_generation(directory) if (directory / "latest.json").exists() else None
        )
        versions = previous
        if reset_from is not None:
            if (
                previous
                or (directory / "history").exists()
                or (directory / "generations").exists()
                or registry.control(deployment_id)["state"] != "paused"
            ):
                raise ValueError("重置仅允许在已暂停部署的全新观察目录首发")
            versions = read_generation(reset_from)
            old = type(instance).model_validate(versions["instance"])
            if (
                versions["deployment_id"] != deployment_id
                or versions["execution_view"]["observation_source"] != "broker"
                or old.model_copy(
                    update={
                        "started_at": instance.started_at,
                        "baseline_at": instance.baseline_at,
                    }
                )
                != instance
                or old.started_at > instance.started_at
                or old.baseline_at > instance.baseline_at
            ):
                raise ValueError("旧观察代与当前账户、部署或起点不符")
        state = (
            read_generation(directory, private=True)
            if previous
            else {"snapshots": 0, "statements": 0}
        )
        with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            snapshots = db.execute(
                "SELECT rowid,body FROM broker_observations "
                "WHERE rowid>? ORDER BY rowid LIMIT 2000",
                (state["snapshots"],),
            ).fetchall()
            previous_proof = state.get("execution_evidence", [0, 0])
            state["execution_evidence"] = watermark(db)
            statements = db.execute(
                "SELECT rowid,body,recorded_at FROM broker_statement_entries "
                "WHERE rowid>? ORDER BY rowid LIMIT 5000",
                (state["statements"],),
            ).fetchall()
            runtime = json.loads(
                db.execute(
                    "SELECT body FROM broker_runtime_status WHERE id=1"
                ).fetchone()[0]
            )
        # 费用与流水采用同一水位，不能用尚未发布的后续费用提前核销。
        missing_fees = _pending_fees(database, state, statements)
        state["runtime_updated_at"] = runtime.get("updated_at")
        incoming = {}

        def collect(row, source, sequence):
            """复用原历史分区与水位，不为其他券商生成虚构 ConId。"""
            moment = datetime.fromisoformat(row["at"])
            if moment < instance.baseline_at or (
                instance.end_exclusive and moment >= instance.end_exclusive
            ):
                return
            digest = (
                row["source_digest"]
                if source == "account-snapshot"
                else hashlib.sha256(
                    json.dumps(row, sort_keys=True).encode()
                ).hexdigest()
            )
            row = {
                **row,
                "source_sequence": sequence,
                "source_digest": digest,
                "source_run_id": source,
                "recorded_at": row.get("recorded_at", row["at"]),
                "observed_at": row.get(
                    "observed_at", row.get("recorded_at", row["at"])
                ),
                "deployment_id": deployment_id,
                "row_key": f"{source}:{sequence}:{row['kind']}:{digest}",
            }
            family = "snapshots" if row["kind"] == "snapshot" else "events"
            day = session_date(row["at"], instance.calendar, instance.timezone)
            incoming.setdefault(f"{day}/{family}", []).append(row)

        latest = previous["execution_view"] if previous else None
        for sequence, body in snapshots:
            raw = json.loads(body)
            fact = raw["account"]
            account = dict(
                equity=float(fact["equity"]),
                cash=float(fact["cash"]),
                available_funds=float(fact["available_funds"]),
                cash_by_currency={
                    currency: float(amount)
                    for currency, amount in (fact.get("cash_by_currency") or {}).items()
                },
                currency=fact["currency"],
                as_of=fact["observed_at"],
                positions_complete=raw["positions_complete"],
                allocation_basis="notional_exposure",
                observation_source="broker",
            )
            if account["currency"] != instance.currency:
                raise ValueError("券商观察与登记账户币种不同")
            positions = raw["position_view"]
            collect(
                dict(
                    kind="snapshot",
                    at=account["as_of"],
                    account=account,
                    positions=positions,
                ),
                "broker-observations",
                sequence,
            )
            if latest is None or datetime.fromisoformat(
                account["as_of"]
            ) >= datetime.fromisoformat(latest["as_of"]):
                latest = dict(
                    account=account,
                    positions=positions,
                    as_of=account["as_of"],
                    orders=raw["open_orders"],
                    release_id=raw["release_id"],
                    symbols=raw.get("symbols"),
                )
            state["snapshots"] = sequence
        for sequence, body, recorded_at in statements:
            row = json.loads(body)
            common = dict(
                at=row["occurred_at"],
                currency=row["currency"],
                symbol=row["symbol"],
                source="broker_statement",
                reason="券商权威流水",
                severity="info",
                recorded_at=recorded_at,
                observed_at=recorded_at,
            )
            if row["kind"] == "fill":
                quantity = float(row["quantity"])
                collect(
                    dict(
                        **common,
                        kind="execution",
                        instrument_id=row["symbol"],
                        client_order_id=row.get("client_order_id"),
                        order_id=row.get("order_id"),
                        broker_at=row["occurred_at"],
                        notional=float(row["notional"])
                        if row["notional"] is not None
                        else None,
                        notional_currency=row["currency"],
                        exec_id=row["entry_id"],
                        side="buy" if quantity > 0 else "sell",
                        quantity=abs(quantity),
                        price=float(row["price"]),
                        commission=float(row["commission"])
                        if row["commission"] is not None
                        else None,
                        realized_pnl=float(row["realized_pnl"])
                        if row["realized_pnl"] is not None
                        else None,
                    ),
                    "broker-statements",
                    sequence,
                )
                if row["commission"] is not None:
                    collect(
                        dict(
                            **common,
                            kind="fee",
                            exec_id=row["entry_id"],
                            commission=float(row["commission"]),
                        ),
                        "broker-statements",
                        sequence,
                    )
            elif row["kind"] == "conversion":
                for currency, amount in (
                    (row["symbol"][:3], row["quantity"]),
                    (row["currency"], row["cash_amount"]),
                ):
                    collect(
                        dict(
                            common,
                            kind="cash_activity",
                            currency=currency,
                            event_id=row["entry_id"] + ":" + currency,
                            amount=float(amount),
                            activity_kind="conversion",
                        ),
                        "broker-statements",
                        sequence,
                    )
            elif row["kind"] == "fee" and row.get("linked_entry_id"):
                if row["commission"] is None:
                    raise ValueError("关联成交的费用缺少实际数额")
                collect(
                    dict(
                        **common,
                        kind="fee",
                        exec_id=row["linked_entry_id"],
                        commission=float(row["commission"]),
                    ),
                    "broker-statements",
                    sequence,
                )
            else:
                collect(
                    dict(
                        **common,
                        kind="cash_activity",
                        event_id=row["entry_id"],
                        amount=float(row["cash_amount"]),
                        activity_kind=row["kind"],
                    ),
                    "broker-statements",
                    sequence,
                )
            state["statements"] = sequence
        if latest is None:
            raise ValueError("标准券商尚无账户观察")
        official = observe_statement_sources(settings, instance, state)
        for row in official["rows"]:
            collect(row, "account-snapshot", 0)
        from .decision_journals import observe_decision_journals

        journal_watermarks = observe_decision_journals(
            settings, instance, state, collect
        )
        for partition, rows in incoming.items():
            append_history(directory / "history" / f"{partition}.parquet", rows)
        generated = datetime.now(UTC).isoformat()
        revision = (versions["revision"] if versions else 0) + 1
        # 保留历史发布的交易范围，只有旧快照缺少范围时也能从已验合同恢复。
        symbols = sorted(
            set(state["journal_symbols"])
            | set(latest.get("symbols") or (previous or {}).get("review_symbols", []))
        )
        view = ObservationView(
            view_id=str(revision),
            run_id=None,
            observation_source="broker",
            deployment_id=deployment_id,
            strategy_id=instance.strategy_id,
            environment=instance.environment,
            account_key=f"{instance.environment}:{instance.account_digest}",
            account_digest=instance.account_digest,
            created_at=instance.started_at.isoformat(),
            generated_at=generated,
            as_of=latest["as_of"],
            source_sequence=state["snapshots"],
            source_digest=None,
            health=runtime,
            account=latest["account"],
            positions=latest["positions"],
            strategy=dict(
                currency=instance.currency,
                fee_pending_count=missing_fees,
                valuation_complete=all(
                    p["weight_percent"] is not None for p in latest["positions"]
                ),
            ),
            candidates=[],
            decisions=[],
            orders=[],
            executions=[],
            calendar=instance.calendar,
            timezone=instance.timezone,
        )
        published = dict(
            deployment_id=deployment_id,
            instance=instance.model_dump(mode="json"),
            revision=revision,
            history_revision=(
                versions.get("history_revision", versions["revision"])
                if versions
                else 0
            )
            + int(
                bool(incoming)
                or reset_from is not None
                or previous_proof != state["execution_evidence"]
            ),
            generated_at=generated,
            control=registry.control(deployment_id),
            bindings=[],
            source_watermarks={
                "broker-observations": {"sequence": state["snapshots"], "digest": None},
                "broker-statements": {"sequence": state["statements"], "digest": None},
                **journal_watermarks,
            },
            review_symbols=symbols,
            activity_scope=("single" if len(symbols) == 1 else "portfolio")
            if symbols
            else "unknown",
            snapshot_digests=official["digests"],
            execution_view=view.model_dump(mode="json"),
            orders=[],
            manual_estimate_source=None,
            execution_handoff=None,
            statement_sources=official["sources"],
            content_clock=session_clock(
                datetime.now(UTC), instance.calendar, instance.timezone
            ),
        )
        from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

        history = DeploymentHistoryQuery(settings)
        published["account_summary"] = observe_account_summary(
            registry.bounded(deployment_id),
            state,
            [
                row
                for rows in incoming.values()
                for row in rows
                if row["kind"] == "snapshot"
            ],
            dict(
                instance=instance.model_dump(mode="json"),
                statement_sources=official["sources"],
            ),
            datetime.fromisoformat(generated),
            lambda: history._unique_snapshots(deployment_id, published),
        )
        generation = uuid4().hex
        target = directory / "generations" / generation
        atomic_json(target / "view.json", published)
        atomic_json(target / "state.json", state)
        manifest = dict(
            generation=generation,
            files={
                name: sha256_file(target / name) for name in ("view.json", "state.json")
            },
        )
        atomic_json(target / "manifest.json", manifest)
        with generation_access(directory, write=True):
            atomic_json(directory / "latest.json", manifest)
            old = sorted(
                (directory / "generations").iterdir(),
                key=lambda path: path.stat().st_mtime_ns,
                reverse=True,
            )
            try:
                preserved = set()
                for name in ("latest.json", "building.json"):
                    pointer = directory / "review" / name
                    if pointer.exists():
                        generation = read_json(pointer)["generation"]
                        if not isinstance(generation, str) or not generation.isalnum():
                            raise ValueError("复盘观察定位无效")
                        preserved.add(generation)
            except (OSError, ValueError, KeyError, TypeError):
                # 索引定位异常时保留历史，账户观察不等待可选的目录回收。
                old = []
                preserved = set()
            for path in old[12:]:
                if path.name not in preserved:
                    shutil.rmtree(path)
        return published


def broker_status(settings, published):
    """按实时会话、观察年龄、人工停单与生命周期投影公开状态。"""
    from qrs.strategy.definition.registry import strategy_read_descriptor

    registry = Deployments(settings)
    instance = registry.get(published["deployment_id"])
    control = registry.control(instance.deployment_id)
    runtime = published["execution_view"]["health"]
    age = (
        datetime.now(UTC) - datetime.fromisoformat(runtime["updated_at"])
    ).total_seconds()
    fact_age = (
        datetime.now(UTC) - datetime.fromisoformat(published["execution_view"]["as_of"])
    ).total_seconds()
    healthy = (
        runtime["broker_health"]["healthy"] and 0 <= age < 45 and 0 <= fact_age < 45
    )
    reasons = []
    for blocked, code, message in (
        (not healthy, "broker_or_observer_unavailable", "券商或账户观察已失联"),
        (not runtime["armed"], "session_disarmed", "当前会话未启用下单"),
        (control["state"] != "active", "deployment_inactive", "部署未运行"),
    ):
        if blocked:
            reasons.append(dict(code=code, message=message))
    return dict(
        deployment_id=instance.deployment_id,
        name=instance.name,
        strategy_id=instance.strategy_id,
        strategy_name=strategy_read_descriptor(settings, instance.strategy_id)[0].name
        if instance.strategy_id
        else "账户观察",
        environment=instance.environment,
        lifecycle=control["state"],
        observation_source="broker",
        execution_gate=dict(
            state="disarmed" if reasons else "armed", block_reasons=reasons
        ),
        health=dict(
            status="ok" if healthy else "stale",
            active_issues=[]
            if healthy
            else [
                dict(
                    source="broker",
                    code="broker_or_observer_unavailable",
                    message="券商或观察数据已过期",
                )
            ],
            warnings=[],
            observer_updated_at=runtime["updated_at"],
        ),
        revision=published["revision"],
        data_revision=f"{published['history_revision']}:{control['revision']}:{healthy}",
        view_revision=str(published["revision"]),
        as_of=published["execution_view"]["as_of"],
        generated_at=published["generated_at"],
        extensions=[],
        capabilities=dict(candidates=False),
    )
