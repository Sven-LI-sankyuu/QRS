"""保存工作区通知启用边界；新增部署在首次巡查前发生的首笔成交仍可恢复。"""

from datetime import datetime

from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def activation_boundary(
    settings, now, enabled: bool, *, configured_at=None
) -> datetime:
    """首次启用明确落盘，重启保持边界，重新启用跳过关闭期间的历史提醒。"""
    path = settings.storage_root / "health_probes/activation.json"
    with exclusive_lock(path.with_suffix(".lock"), wait=True):
        state = read_json(path) if path.is_file() else None
        if state is None or bool(state["enabled"]) != enabled:
            at = configured_at or now
            if at > now:
                raise ValueError("通知启用配置时刻晚于当前时钟")
            state = dict(
                enabled=enabled,
                activation_at=at.isoformat(),
                previous=state,
                boundary_source="configuration_modified_at"
                if configured_at
                else "explicit_activation",
            )
            atomic_json(path, state)
        return datetime.fromisoformat(state["activation_at"])


def verify_subscription_routes(directory, instance, subscription, now) -> None:
    """启用的成交与资金风险须有实际投递目标，缺口在首笔交易前可查。"""
    from qrs.notifications.contracts import NotificationEvent, NotificationPayload
    from qrs.notifications.router import load_routes, route_event

    _, routes = load_routes(directory)
    for enabled, category, tier in (
        (subscription.fills, "order", "L1"),
        (subscription.risk, "health_alert", "L0"),
    ):
        if not enabled:
            continue
        probe = NotificationEvent(
            event_id="subscription-validation",
            dedupe_key="subscription-validation",
            deployment_id=instance.deployment_id,
            environment=instance.environment,
            category=category,
            alert_tier=tier,
            severity="error" if tier == "L0" else "info",
            title="订阅覆盖核验",
            created_at=now,
            payload=NotificationPayload(metadata={"account_responsibility": True}),
        )
        if not route_event(probe, routes):
            raise ValueError(f"已订阅的 {category}/{tier} 没有可用通知渠道")
