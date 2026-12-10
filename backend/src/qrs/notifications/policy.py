"""统一生命周期静默政策；领域通过冻结事实声明仍有账户责任。"""

from .contracts import NotificationEvent


def retains_responsibility(event: NotificationEvent) -> bool:
    """已确认成交与明确安全事实在暂停和结束后仍可投递。"""
    return bool(event.payload.metadata.get("account_responsibility"))


def lifecycle_suppressed(
    event: NotificationEvent, lifecycle: str | None = None
) -> bool:
    """普通提醒随生命周期停止，已开始请求由其真实回执收尾。"""
    return (lifecycle or event.payload.metadata.get("lifecycle")) in {
        "paused",
        "ended",
    } and not retains_responsibility(event)
