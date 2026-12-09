"""提供统一通知发射入口；写入持久发件箱与物理发送分别进行。"""

import os
from pathlib import Path

from dotenv import dotenv_values

from qrs.config import Settings, get_settings
from qrs.preferences import load_preferences

from .contracts import NotificationEvent as NotificationEvent
from .router import load_routes, route_event
from .store import NotificationStore


def emit_notification(
    event: NotificationEvent,
    *,
    settings: Settings | None = None,
    config_directory: Path | None = None,
) -> list[str]:
    """只原子入库，不渲染卡片、不连接渠道、不接触任何交易控制。"""
    settings = settings or get_settings()
    directory = config_directory or settings.config_root / "notifications"
    _, routes = load_routes(directory)
    store = NotificationStore(settings.storage_root / "notifications.db")
    return store.emit_event(event, route_event(event, routes))


def build_worker(settings: Settings, config_directory: Path | None = None):
    """从宿主环境及既有私有.env装配渠道，预留适配类型明确拒绝启动。"""
    from .adapters.feishu import FeishuWebhookAdapter
    from .adapters.webhook import WebhookAdapter
    from .worker import NotificationWorker

    directory = config_directory or settings.config_root / "notifications"
    channels, _ = load_routes(directory)
    private = {
        **dotenv_values(settings.env_path, interpolate=False),
        **os.environ,
    }
    adapters = {}
    for channel in channels:
        target = private.get(channel.webhook_env) or ""
        if channel.adapter == "feishu_webhook":
            adapters[channel.channel_id] = FeishuWebhookAdapter(
                target,
                private.get(channel.secret_env) if channel.secret_env else None,
                market_color_convention=lambda: (
                    load_preferences(settings).market_color_convention
                ),
            )
        elif channel.adapter == "webhook":
            adapters[channel.channel_id] = WebhookAdapter(target)
        else:
            raise NotImplementedError("尚未实现并验收的通知渠道：" + channel.adapter)
    store = NotificationStore(settings.storage_root / "notifications.db")
    return NotificationWorker(store, channels, adapters)
