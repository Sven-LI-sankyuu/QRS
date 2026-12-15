"""统一生命周期静默政策；领域通过冻结事实声明仍有账户责任。"""

from .contracts import NotificationEvent


def retains_responsibility(event: NotificationEvent) -> bool:
    """已确认成交、安全事实和明确在运行的独立观察在暂停后仍可投递。"""
    return bool(
        event.payload.metadata.get("account_responsibility")
        or (
            event.category == "health_alert"
            and event.alert_tier == "L2"
            and event.deployment_id
            and event.payload.metadata.get("observation_service")
            and event.payload.metadata.get("observation_release")
        )
    )


def lifecycle_suppressed(
    event: NotificationEvent, lifecycle: str | None = None
) -> bool:
    """普通提醒随生命周期停止，已开始请求由其真实回执收尾。"""
    return (lifecycle or event.payload.metadata.get("lifecycle")) in {
        "paused",
        "ended",
    } and not retains_responsibility(event)
