"""保存工作区涨跌配色偏好；网页与通知逐次读取同一原子文件。"""

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

from qrs.config import Settings
from qrs.storage.atomic import atomic_json

MarketColorConvention = Literal["green_up", "red_up"]


class PreferencesUpdate(BaseModel):
    """严格接收允许修改的工作区外观字段。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    market_color_convention: MarketColorConvention


class WorkspacePreferences(PreferencesUpdate):
    """只读工作区偏好；尚未保存时没有更新时间。"""

    market_color_convention: MarketColorConvention = "green_up"
    updated_at: datetime | None = None


def load_preferences(settings: Settings) -> WorkspacePreferences:
    """仅文件不存在时返回默认值；损坏、权限和字段错误直接暴露。"""
    try:
        value = (settings.storage_root / "preferences.json").read_text()
    except FileNotFoundError:
        return WorkspacePreferences()
    return WorkspacePreferences.model_validate_json(value)


def save_preferences(
    settings: Settings, convention: MarketColorConvention
) -> WorkspacePreferences:
    """先校验偏好，再原子替换文件，读者始终取得完整内容。"""
    preferences = WorkspacePreferences(
        market_color_convention=convention, updated_at=datetime.now(UTC)
    )
    atomic_json(
        settings.storage_root / "preferences.json", preferences.model_dump(mode="json")
    )
    return preferences
