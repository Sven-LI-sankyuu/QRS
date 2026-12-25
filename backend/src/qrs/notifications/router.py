"""按事件事实选择渠道，配置加载不探测账户、网络或运行目录。"""

from pathlib import Path

from qrs.io import read_yaml

from .contracts import ChannelConfig, NotificationEvent, RouteRule
from .policy import lifecycle_suppressed


def load_routes(directory: Path) -> tuple[list[ChannelConfig], list[RouteRule]]:
    """读取两份严格配置，重复渠道和未知引用在启动时拒绝。"""
    targets, rules = (
        read_yaml(directory / "channels.yaml"),
        read_yaml(directory / "routes.yaml"),
    )
    if (
        set(targets) != {"channels"}
        or set(rules) != {"routes"}
        or not targets["channels"]
        or not rules["routes"]
    ):
        raise ValueError("渠道和路由必须非空且只有声明的字段")
    channels = [ChannelConfig.model_validate(row) for row in targets["channels"]]
    routes = [RouteRule.model_validate(row) for row in rules["routes"]]
    names = {channel.channel_id for channel in channels}
    if len(names) != len(channels) or any(
        set(rule.channel_ids) - names for rule in routes
    ):
        raise ValueError("通知渠道重复或路由引用未知渠道")
    return channels, routes


def route_event(event: NotificationEvent, rules: list[RouteRule]) -> list[str]:
    """按事实字段选取最具体规则，暂停、结束与 L3 事件保持静默。"""
    if event.alert_tier == "L3":
        return []
    matched = []
    for rule in rules:
        selectors = {
            name: getattr(rule, name)
            for name in (
                "source",
                "environment",
                "deployment_id",
                "category",
                "severity",
                "alert_tier",
            )
        }
        if all(
            value is None
            or getattr(event, name) in (value if isinstance(value, list) else [value])
            for name, value in selectors.items()
        ):
            priority = (
                rule.deployment_id is not None,
                sum(value is not None for value in selectors.values()),
            )
            matched.append((priority, rule))
    if not matched:
        return []
    priority = max(item[0] for item in matched)
    channels = []
    for weight, rule in matched:
        if weight != priority:
            continue
        if rule.silent_when_paused and lifecycle_suppressed(event):
            continue
        channels.extend(rule.channel_ids)
    return list(dict.fromkeys(channels))
