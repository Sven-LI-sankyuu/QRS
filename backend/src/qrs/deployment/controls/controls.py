"""复用账户级停单存储，为 CLI 和网页提供有审计的控制与只读摘要。"""

import sqlite3
from contextlib import closing

from qrs.brokers.risk.stop import KillSwitchState
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments

from .kill_switch import deployment_kill_switch


def account_control(settings: Settings, deployment_id: str) -> dict:
    """读取账户共享停单状态和受影响部署，读取不创建账户数据库。"""
    registry = Deployments(settings)
    deployment = registry.get(deployment_id)
    state = read_account_state(settings, deployment)
    return {
        "account_digest": deployment.account_digest,
        "environment": deployment.environment,
        "affected_deployments": [
            {"deployment_id": item.deployment_id, "name": item.name}
            for item in registry.all()
            if (item.environment, item.account_digest)
            == (deployment.environment, deployment.account_digest)
        ],
        "kill_switch": state.model_dump(mode="json"),
        "scope": "account",
        "action": "stop_new_orders",
    }


def read_account_state(settings, deployment) -> KillSwitchState:
    """只读取已定位账户的停单事实，目录摘要不枚举其他部署。"""
    path = (
        settings.storage_root
        / "broker_trading"
        / deployment.environment
        / deployment.account_digest
        / "state.sqlite3"
    )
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


def change_account_control(
    settings: Settings,
    deployment_id: str,
    *,
    action: str,
    operator: str,
    reason: str | None = None,
    confirm: bool = False,
    account_digest: str | None = None,
) -> dict:
    """停单仅阻止新增订单，恢复仅清锁；网页恢复还核对用户确认的账户。"""
    deployment = Deployments(settings).get(deployment_id)
    if account_digest is not None and account_digest != deployment.account_digest:
        raise ValueError("确认的账户摘要与部署账户不一致")
    switch = deployment_kill_switch(settings, deployment_id)
    if action == "halt":
        switch.halt(reason or "", operator=operator)
    elif action == "resume":
        switch.resume(confirm=confirm, operator=operator)
    else:
        raise ValueError("未知账户控制动作")
    return account_control(settings, deployment_id)
