"""提供统一通知发射入口；写入持久发件箱与物理发送分别进行。"""

import os
from pathlib import Path

from dotenv import dotenv_values

from qrs.config import Settings, get_settings
from qrs.preferences import load_preferences

from .contracts import NotificationEvent as NotificationEvent
from .policy import lifecycle_suppressed
from .router import load_routes, route_event
from .settings import Subscription, load_settings
from .store import NotificationStore


def emit_notification(
    event: NotificationEvent,
    *,
    settings: Settings | None = None,
    config_directory: Path | None = None,
    subscription: Subscription | None = None,
) -> list[str]:
    """只原子入库，不渲染卡片、不连接渠道、不接触任何交易控制。"""
    settings = settings or get_settings()
    directory = config_directory or settings.config_root / "notifications"
    config = load_settings(directory)
    enabled = config.enabled_for(event, subscription)
    reason = "disabled"
    targets = []
    if enabled:
        _, routes = load_routes(directory)
        targets = route_event(event, routes)
        reason = (
            "routed"
            if targets
            else "lifecycle_suppressed"
            if lifecycle_suppressed(event)
            else "quiet_tier"
            if event.alert_tier == "L3"
            else "unmatched"
        )
    store = NotificationStore(settings.storage_root / "notifications.db")
    return store.emit_event(event, targets, reason=reason)


def channel_environment(settings: Settings) -> dict[str, str | None]:
    """通知渠道按原文读取变量，进程环境优先。"""
    return {**dotenv_values(settings.env_path, interpolate=False), **os.environ}


def feishu_configuration(settings: Settings) -> str:
    """只校验总开关、渠道引用与必填地址，保留工作区自定义变量名的私密性。"""
    from .adapters.feishu import validate_webhook

    directory = settings.config_root / "notifications"
    if not load_settings(directory).enabled:
        return "disabled"
    channels, _ = load_routes(directory)
    env = channel_environment(settings)
    targets = [
        env.get(c.webhook_env) for c in channels if c.adapter == "feishu_webhook"
    ]
    for target in targets:
        if target:
            validate_webhook(target)
    if not any(targets):
        return "missing"
    return "configured" if all(targets) else "partial"


def build_worker(settings: Settings, config_directory: Path | None = None):
    """从宿主环境及既有私有.env装配渠道，预留适配类型明确拒绝启动。"""
    from .adapters.feishu import FeishuWebhookAdapter
    from .adapters.webhook import WebhookAdapter
    from .worker import NotificationWorker

    directory = config_directory or settings.config_root / "notifications"
    config = load_settings(directory)
    store = NotificationStore(settings.storage_root / "notifications.db")
    if not config.enabled:
        return NotificationWorker(store, [], {})
    channels, _ = load_routes(directory)
    private = channel_environment(settings)
    adapters = {}
    errors = {}
    for channel in channels:
        target = private.get(channel.webhook_env) or ""
        try:
            if channel.adapter == "feishu_webhook":
                adapters[channel.channel_id] = FeishuWebhookAdapter(
                    target,
                    private.get(channel.secret_env) if channel.secret_env else None,
                    market_color_convention=lambda: (
                        load_preferences(settings).market_color_convention
                    ),
                )
            else:
                adapters[channel.channel_id] = WebhookAdapter(target)
        except ValueError as exc:
            errors[channel.channel_id] = (
                "channel_configuration_invalid:" + type(exc).__name__
            )
            adapters[channel.channel_id] = InvalidChannel(errors[channel.channel_id])
    store = NotificationStore(settings.storage_root / "notifications.db")
    worker = NotificationWorker(store, channels, adapters)
    worker.configuration_errors = errors
    worker.permit_event = lambda event: load_settings(directory).enabled_for(event)
    return worker


class InvalidChannel:
    """将渠道配置缺失保存为确定失败，其他渠道继续独立工作。"""

    def __init__(self, reason: str):
        """只保存不含凭据的错误类型。"""
        self.reason = reason

    def send(self, event):
        """错误渠道不发起网络请求，不伪造成功或未知响应。"""
        from .contracts import SendResult

        return SendResult(state="permanent_error", error=self.reason)
