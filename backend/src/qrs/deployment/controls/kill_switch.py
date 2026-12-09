"""按正式部署登记定位持久化账户停单状态。"""

from qrs.brokers.risk.stop import KillSwitchStore


def deployment_kill_switch(settings, deployment_id: str) -> KillSwitchStore:
    """由正式登记账户定位唯一状态库，禁止猜测账户或新建部署。"""
    from qrs.deployment.definition.deployment_registry import Deployments

    deployment = Deployments(settings).get(deployment_id)
    return KillSwitchStore(
        settings.storage_root
        / "broker_trading"
        / deployment.environment
        / deployment.account_digest
        / "state.sqlite3"
    )
