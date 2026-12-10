"""复用账户级停单存储，为观察页读取账户限制与历史记录。"""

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


def outstanding_issues(settings, deployment, registry):
    """从当前账户账本与发送者绑定读取尚待核对的事实，避免扫描旧发布。"""
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.storage.event_journal import EventJournal

    path = account_database(settings, deployment)
    issues = []
    if not path.is_file():
        return issues
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tables = {
            name
            for (name,) in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for table, code, label in (
            ("broker_submissions", "submission_unknown", "订单提交"),
            ("broker_cancellations", "cancellation_unknown", "撤单"),
        ):
            if table in tables:
                count = db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE result IS NULL"
                ).fetchone()[0]
                if count:
                    issues.append(
                        dict(
                            source="account",
                            severity="error",
                            code=code,
                            message=f"{count} 笔{label}结果待核对",
                            scope="account",
                        )
                    )
        sender = (
            db.execute(
                "SELECT journal FROM active_sender WHERE id=1 AND deployment=?",
                (deployment.deployment_id,),
            ).fetchone()
            if "active_sender" in tables
            else None
        )
    if sender and sender[0]:
        directory = (
            registry.directory(deployment.deployment_id) / "journals" / sender[0]
        )
        if directory.name != sender[0] or directory.name in {".", ".."}:
            raise ValueError("活动日志身份无效")
        if (directory / "run.json").exists():
            identity = JournalIdentity.model_validate_json(
                (directory / "run.json").read_bytes()
            )
            if (identity.deployment_id, identity.release_id, identity.strategy_id) != (
                deployment.deployment_id,
                sender[0],
                deployment.strategy_id,
            ):
                raise ValueError("活动日志与部署身份不一致")
            shutdown = (
                EventJournal(identity, directory, readonly=True).latest_payload(
                    "vnpy_shutdown"
                )
                or {}
            )
            if shutdown.get("state") == "pending":
                issues.append(
                    dict(
                        source="runtime",
                        severity="error",
                        code="shutdown_pending",
                        message="停机核对未完成："
                        + (
                            shutdown.get("unresolved") or "挂单、成交与减仓保护仍待确认"
                        ),
                        scope="deployment",
                        evidence=shutdown,
                    )
                )
    return issues
