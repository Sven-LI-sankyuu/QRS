"""读取工作区通知开关和部署覆盖项；关闭时不读取渠道或任何凭据。"""

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from qrs.io import read_yaml_cached


class Subscription(BaseModel):
    """所有新部署继承的订阅；部署仅填写需要覆盖的字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    enabled: bool = True
    fills: bool = True
    risk: bool = True
    runtime: bool = True
    premarket: bool = True
    close: bool = True
    report_extension: str | None = None


class NotificationSettings(BaseModel):
    """配置展示和默认订阅，渠道及秘密引用沿用独立路由文件。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    enabled: bool = False
    delivery_since: AwareDatetime | None = Field(default=None, strict=False)
    site_url: str | None = None
    display_timezone: str = "Asia/Shanghai"
    market_watch: bool = True
    markets: set[str] | None = None
    data_alerts: bool = True
    service_alerts: bool = True
    defaults: Subscription = Subscription()
    deployments: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("markets", mode="before")
    @classmethod
    def selected_markets(cls, value):
        """未列名单沿用全市场，显式名单仅接收已支持的市场。"""
        if value is None:
            return None
        if (
            not isinstance(value, list)
            or not value
            or set(value) - {"cn", "us", "commodities"}
            or len(set(value)) != len(value)
        ):
            raise ValueError("看盘市场名单无效")
        return set(value)

    @field_validator("site_url")
    @classmethod
    def valid_site(cls, value: str | None) -> str | None:
        """只接受公开 HTTP 地址，拒绝内嵌凭据。"""
        if value is not None:
            parts = urlsplit(value)
            if (
                parts.scheme not in {"http", "https"}
                or not parts.hostname
                or parts.username
                or parts.password
                or parts.query
                or parts.fragment
            ):
                raise ValueError("通知站点必须为不含凭据、查询或片段的 HTTP 地址")
            value = value.rstrip("/")
        return value

    @field_validator("display_timezone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        """展示时区须能由系统时区数据库解释。"""
        ZoneInfo(value)
        return value

    @model_validator(mode="after")
    def valid_overrides(self):
        """每个部署覆盖项都校验全部有效参数，禁止无效开关静默存留。"""
        import re

        for identity, values in self.deployments.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", identity):
                raise ValueError("通知覆盖项的部署标识无效")
            self.subscription(values)
        return self

    def subscription(
        self,
        overrides: dict[str, Any] | None = None,
        *,
        deployment_id: str | None = None,
    ) -> Subscription:
        """校验稀疏覆盖，未知拼写和字符串布尔值明确失败。"""
        return Subscription.model_validate(
            {
                **self.defaults.model_dump(),
                **(overrides or {}),
                **self.deployments.get(deployment_id, {}),
            }
        )

    def enabled_for(self, event, subscription: Subscription | None = None) -> bool:
        """入箱与发送前复用相同类别开关，工作区覆盖项立即作用于未发送请求。"""
        if not self.enabled:
            return False
        if event.source == "market_watch":
            return self.market_watch and (
                self.markets is None
                or event.payload.metadata.get("market") in self.markets
            )
        if event.source == "data":
            return self.data_alerts
        if event.source == "service":
            return self.service_alerts
        if event.source == "custom":
            return True
        subscribed = subscription or self.subscription(
            event.payload.metadata.get("notification_options"),
            deployment_id=event.deployment_id,
        )
        if not subscribed.enabled:
            return False
        if event.category == "order":
            return subscribed.fills
        if event.category == "health_alert":
            return subscribed.risk if event.alert_tier == "L0" else subscribed.runtime
        if event.category == "periodic_report":
            return (
                subscribed.premarket
                if event.payload.metadata.get("subtype") == "premarket"
                else subscribed.close
            )
        return True

    def link(self, path: str) -> str | None:
        """工作区未配置站点时省略外部跳转。"""
        return self.site_url + "/" + path.lstrip("/") if self.site_url else None


def load_settings(directory: Path) -> NotificationSettings:
    """空工作区默认关闭；已有渠道但缺总开关时要求显式迁移。"""
    path = directory / "settings.yaml"
    if not path.exists():
        if (directory / "channels.yaml").exists() or (
            directory / "routes.yaml"
        ).exists():
            raise ValueError("通知配置缺少 settings.yaml，请明确设置 enabled")
        return NotificationSettings()
    return NotificationSettings.model_validate(read_yaml_cached(path))
