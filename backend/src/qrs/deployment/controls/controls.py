"""复用账户级停单存储，为观察页读取账户限制与历史记录。"""

import hashlib
import sqlite3
from contextlib import closing

from qrs.brokers.risk.stop import KillSwitchState
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.observation.broker_observation import account_database


def account_control(settings: Settings, deployment_id: str) -> dict:
    """读取账户共享停单状态和受影响部署，读取不创建账户数据库。"""
    registry = Deployments(settings)
    deployment = registry.get(deployment_id)
    state = read_account_state(settings, deployment)
    path = account_database(settings, deployment)
    history = []
    limits = None
    release = None
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {
                name
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if {"active_sender", "broker_manifest_releases"} <= tables:
                row = db.execute(
                    "SELECT s.release, m.manifest_sha256 FROM active_sender s "
                    "JOIN broker_manifest_releases m ON m.release_id=s.release "
                    "WHERE s.id=1 AND s.deployment=?",
                    (deployment_id,),
                ).fetchone()
                if row:
                    release = row[0]
                    limits = _verified_limits(settings, deployment, *row)
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='deployment_kill_switch_events'"
            ).fetchone():
                history = [
                    KillSwitchState.model_validate_json(body)
                    for (body,) in db.execute(
                        "SELECT body FROM deployment_kill_switch_events "
                        "ORDER BY sequence DESC"
                    )
                ]
    return {
        "account_digest": deployment.account_digest,
        "environment": deployment.environment,
        "affected_deployments": [
            {"deployment_id": item.deployment_id, "name": item.name}
            for item in registry.all()
            if (item.environment, item.account_digest)
            == (deployment.environment, deployment.account_digest)
        ],
        "history": history,
        "limits_release": release,
        "risk_limits": limits,
        "kill_switch": state.model_dump(mode="json"),
        "scope": "account",
        "action": "stop_new_orders",
    }


def _verified_limits(settings, deployment, release, digest):
    """仅采用能够与活动发送端已冻结摘要对平的风险参数。"""
    import hashlib
    import json

    from qrs.deployment.definition.manifest import (
        find_deployment_manifest,
        frozen_manifest,
        load_deployment_manifest,
    )

    root = (settings.workspace_root or settings.config_root) / "deployments"
    identity = deployment.deployment_id
    if not deployment.metadata.get("broker_manifest") and not any(
        p.is_file()
        for p in (root / identity / "deployment.yaml", root / f"{identity}.yaml")
    ):
        return None
    manifest = load_deployment_manifest(find_deployment_manifest(settings, identity))
    if (
        manifest.release_id,
        manifest.account_digest,
        manifest.deployment_id,
        manifest.environment,
    ) != (release, deployment.account_digest, identity, deployment.environment):
        return None
    if any(
        hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest() == digest
        for body in (
            manifest.model_dump(mode="json"),
            frozen_manifest(manifest, settings),
        )
    ):
        return manifest.risk_limits
    return None


def read_account_state(settings, deployment) -> KillSwitchState:
    """只读取已定位账户的停单事实，目录摘要不枚举其他部署。"""
    path = account_database(settings, deployment)
    state = KillSwitchState()
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='deployment_kill_switches'"
            ).fetchone()
            if table:
                row = db.execute(
                    "SELECT body FROM deployment_kill_switches WHERE scope='account'"
                ).fetchone()
                if row:
                    state = KillSwitchState.model_validate_json(row[0])
    return state


READ_ERRORS = (OSError, sqlite3.DatabaseError, ValueError)
ORDER_TABLES = (
    ("broker_submissions", "client_id", "submission_unknown", "提交"),
    ("broker_cancellations", "order_id", "cancellation_unknown", "撤单"),
)


def _verified_result(db, code, identity, result):
    """对照原请求确认提交回执，未知撤单必须取得原票权威终态。"""
    from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus

    status = BrokerOrderStatus.model_validate_json(result)
    if code == "submission_unknown":
        original = db.execute(
            "SELECT request FROM broker_submissions WHERE client_id=?", (identity,)
        ).fetchone()
        return bool(
            status.order_id
            and original
            and status.request.client_order_id == identity
            and status.request == BrokerOrderRequest.model_validate_json(original[0])
        )
    from qrs.brokers.orders.identity import OrderBook

    book = OrderBook(db)
    root = book.resolve(status.order_id, status.request)
    return (
        book.cancellation(db, root)[0] == identity
        and status.state in {"filled", "canceled"}
        and status.filled_quantity <= status.request.quantity
        and (
            status.state != "filled"
            or status.filled_quantity == status.request.quantity
        )
    )


def account_evidence(settings, deployment, registry, previous, *, market=None):
    """独立读取各表与活动日志。仅成功读取的事实可以解除对应事故。"""
    path = account_database(settings, deployment)
    issues, checked, errors = [], set(), {}
    control = None
    expected = deployment.metadata.get(
        "observation_source"
    ) == "broker" or deployment.metadata.get("broker_manifest")
    if not path.is_file():
        if expected:
            errors["ledger"] = "账户账本缺失"
        return control, issues, checked, errors
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {
                name
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table, key, code, label in ORDER_TABLES:
                if table not in tables and not expected:
                    continue
                try:
                    refs = sorted(
                        hashlib.sha256((code + ":" + identity).encode()).hexdigest()
                        for (identity,) in db.execute(
                            f"SELECT {key} FROM {table} WHERE result IS NULL"
                        )
                    )
                    prior = previous.get(f"account:{code}:L0", {})
                    old = {
                        ref
                        for row in prior.get("issues", [])
                        for ref in row.get("references", [])
                    }
                    missing = (
                        old.difference(refs)
                        if prior.get("state") != "healthy"
                        else set()
                    )
                    if missing:
                        # 只在未知项减少时回查原件，缺行或损坏的结果不能证明解除。
                        for identity, result in db.execute(
                            f"SELECT {key},result FROM {table} WHERE result IS NOT NULL"
                        ):
                            ref = hashlib.sha256(
                                (code + ":" + identity).encode()
                            ).hexdigest()
                            if ref in missing and _verified_result(
                                db, code, identity, result
                            ):
                                missing.remove(ref)
                        if missing:
                            errors[code] = "原请求缺少核对结果"
                            refs = sorted([*refs, *missing])
                    if refs:
                        issues.append(
                            dict(
                                source="account",
                                severity="error",
                                code=code,
                                message=f"{len(refs)} 笔{label}待核对",
                                scope="account",
                                references=refs,
                            )
                        )
                    if not missing:
                        checked.add(code)
                except READ_ERRORS as exc:
                    errors[code] = "订单账本不可读（" + type(exc).__name__ + "）"
            try:
                if expected or "deployment_kill_switches" in tables:
                    row = db.execute(
                        "SELECT body FROM deployment_kill_switches "
                        "WHERE scope='account'"
                    ).fetchone()
                    if row:
                        control = KillSwitchState.model_validate_json(row[0])
                        checked.add("risk_halt")
                    elif previous.get("risk:risk_halt:L0", {}).get("state") in {
                        "open",
                        "flapping",
                        "recovering",
                    }:
                        errors["risk_halt"] = "停单记录缺失"
            except READ_ERRORS as exc:
                errors["risk_halt"] = "停单记录不可读（" + type(exc).__name__ + "）"
            sender = (
                db.execute(
                    "SELECT journal FROM active_sender WHERE id=1 AND deployment=?",
                    (deployment.deployment_id,),
                ).fetchone()
                if "active_sender" in tables
                else None
            )
    except READ_ERRORS as exc:
        errors["ledger"] = "账户账本不可读（" + type(exc).__name__ + "）"
        return control, issues, checked, errors
    if sender and sender[0]:
        try:
            journal = _active_journal(registry, deployment, sender[0])
            event = journal.latest_event("vnpy_shutdown") if journal else None
            if market is not None and journal:
                fact = journal.latest_payload("market_health")
                if fact:
                    market.update(fact, release=sender[0])
            if event:
                shutdown = event.payload
                if shutdown.get("state") == "verified":
                    checked.update(
                        {"shutdown_pending", "protection_gap", "protection_missing"}
                    )
                elif shutdown.get("state") == "running":
                    complete = journal.latest_event("deployment_complete")
                    if (
                        complete
                        and complete.sequence > event.sequence
                        and "protection" in complete.payload
                    ):
                        gaps = [
                            r
                            for r in complete.payload["protection"]
                            if r["confirmed"] is not True
                        ]
                        checked.update({"protection_gap", "protection_missing"})
                        if gaps:
                            issues.append(
                                dict(
                                    source="runtime",
                                    severity="error",
                                    code="protection_gap",
                                    message="成交与有效保护尚未对平",
                                    scope="deployment",
                                    observed_at=complete.recorded_at.isoformat(),
                                    evidence=dict(affected=len(gaps)),
                                )
                            )
                elif shutdown.get("state") == "pending":
                    issues.append(
                        dict(
                            source="runtime",
                            severity="error",
                            code="shutdown_pending",
                            message="停机核对未完成："
                            + (
                                shutdown.get("unresolved")
                                or "挂单、成交与减仓保护仍待确认"
                            ),
                            scope="deployment",
                            observed_at=event.recorded_at.isoformat(),
                            evidence=shutdown,
                        )
                    )
        except (*READ_ERRORS, RuntimeError) as exc:
            errors["journal"] = "停机日志不可读（" + type(exc).__name__ + "）"
    return control, issues, checked, errors


def _active_journal(registry, deployment, journal):
    """核对已绑定的原生日志身份及末次停机事件摘要。"""
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.storage.event_journal import EventJournal

    directory = registry.directory(deployment.deployment_id) / "journals" / journal
    if directory.name != journal or journal in {".", ".."}:
        raise ValueError("活动日志身份无效")
    if not directory.exists():
        return None
    identity = JournalIdentity.model_validate_json(
        (directory / "run.json").read_bytes()
    )
    if (identity.deployment_id, identity.release_id, identity.strategy_id) != (
        deployment.deployment_id,
        journal,
        deployment.strategy_id,
    ):
        raise ValueError("活动日志与部署身份不一致")
    return EventJournal(identity, directory, readonly=True)
