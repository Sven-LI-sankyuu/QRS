"""读取持续交易的发布与网页受众映射。实例身份及运行绑定由 Trading 登记核验。"""

from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from qrs.config import Settings

from .deployment_registry import Deployments


class DailyRestartWindow(BaseModel):
    """按明确时区声明每日维护窗口，支持跨午夜且使用左闭右开边界。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    timezone: str
    start: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    @model_validator(mode="after")
    def valid_window(self) -> DailyRestartWindow:
        """拒绝未知时区及无法区分维护与交易时段的全天窗口。"""
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("每日重启窗口的时区无效") from exc
        if self.start == self.end:
            raise ValueError("每日重启窗口的起止时刻必须不同")
        return self

    def contains(self, at: datetime) -> bool:
        """依据实际本地时刻判断窗口，时区缺失时明确失败。"""
        if at.utcoffset() is None:
            raise ValueError("维护窗口判断必须使用带时区时刻")
        clock = at.astimezone(ZoneInfo(self.timezone)).time()
        start, end = time.fromisoformat(self.start), time.fromisoformat(self.end)
        return start <= clock < end if start < end else clock >= start or clock < end


def visible_deployments(settings: Settings) -> set[str]:
    """公开读者只取得已显式开放且已登记的实例。"""
    registry = Deployments(settings)
    visible: set[str] = set()
    from .manifest import find_deployment_manifest, load_deployment_manifest

    root = (settings.workspace_root or settings.config_root) / "deployments"
    for deployment in registry.all():
        identity = deployment.deployment_id
        if not deployment.metadata.get("broker_manifest") and not any(
            path.is_file()
            for path in (root / identity / "deployment.yaml", root / f"{identity}.yaml")
        ):
            continue
        manifest = load_deployment_manifest(
            find_deployment_manifest(settings, identity)
        )
        if (
            manifest.deployment_id,
            manifest.strategy_id,
            manifest.account_digest,
            manifest.environment,
        ) != (
            identity,
            deployment.strategy_id,
            deployment.account_digest,
            deployment.environment,
        ):
            raise ValueError("公开部署清单与登记身份不符")
        if manifest.observation.public:
            visible.add(identity)
        else:
            visible.discard(identity)
    return visible


class JournalIdentity(BaseModel):
    """以发布身份和部署期初绑定可恢复日志。"""

    deployment_id: str
    release_id: str
    strategy_id: str | None
    created_at: AwareDatetime
