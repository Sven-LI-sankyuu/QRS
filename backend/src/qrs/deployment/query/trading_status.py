"""只读取控制、已发布轻量视图和心跳，统一投影部署的三维状态。"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.observation.observation_contracts import (
    read_generation,
)
from qrs.io import FileIdentity, file_identity, read_json

ACCOUNT_VIEW_VERSION = 5


@lru_cache(maxsize=128)
def _json(path: Path, identity: FileIdentity) -> dict[str, Any]:
    """文件身份未变时复用解析；损坏内容不进入缓存。"""
    return read_json(path)


def read_status_file(path: Path) -> dict[str, Any] | None:
    """缺文件明确保留未知，已有文件格式错误直接暴露。"""
    if not path.is_file():
        return None
    return _json(path, file_identity(path))


@lru_cache(maxsize=32)
def _generation(
    directory: Path, pointer_identity: FileIdentity, view_identity: FileIdentity
) -> dict[str, Any]:
    """按轻量清单身份核验一次发布，不接触历史 Parquet。"""
    return read_generation(directory)


def published_status(settings: Settings, deployment_id: str) -> dict[str, Any]:
    """锁定当前轻量观察代，摘要核验和目录穿越检查沿用原契约。"""
    directory = settings.storage_root / "deployment_views" / deployment_id
    pointer_path = directory / "latest.json"
    pointer = read_status_file(pointer_path)
    if pointer is None:
        raise FileNotFoundError("部署尚无已发布观察")
    generation = pointer["generation"]
    if not generation.isalnum():
        raise ValueError("观察代标识无效")
    return _generation(
        directory,
        file_identity(pointer_path),
        file_identity(directory / "generations" / generation / "view.json"),
    )


def _fields(value: dict[str, Any]) -> list[dict[str, Any]]:
    """将扩展事实转为同构字段，不在前端加入策略名称分支。"""
    return [
        {"label": key, "value": item} for key, item in value.items() if item is not None
    ]


def _cash_warnings(report: dict[str, Any] | None) -> list[str]:
    """把已有人工确认的现金警告保留为独立事实，不进入阻断错误。"""
    messages = []
    for row in (report or {}).get("differences", []):
        if (
            row.get("severity") == "warning"
            and row.get("authorization_sha256")
            and row.get("explanation")
        ):
            amount = Decimal(str(row["actual"])) - Decimal(str(row["expected"]))
            messages.append(
                f"{row['explanation']}（{row['identity']} 差额 {amount:+f}）"
            )
    return messages


class TradingStatusQuery:
    """在一个入口归并生命周期、下单门禁和观察健康，保持事实正交。"""

    def __init__(self, settings: Settings) -> None:
        """绑定只读登记和发布根目录。"""
        self.settings = settings
        self.registry = Deployments(settings)

    def status(
        self, deployment_id: str, *, include_probe: bool = True
    ) -> dict[str, Any]:
        """返回轻量状态与内容版本，所有业务判断只在后端执行。"""
        instance = self.registry.get(deployment_id)
        published = published_status(self.settings, deployment_id)
        if Deployment.model_validate(published["instance"]) != instance:
            raise ValueError("部署登记与已发布观察身份不一致")
        if published["execution_view"].get("observation_source") == "broker":
            from qrs.deployment.observation.broker_observation import broker_status

            return broker_status(self.settings, published)
        if published["execution_view"].get("observation_source") == "statement":
            from qrs.deployment.observation.statement_observation import (
                statement_status,
            )

            result = statement_status(self.settings, published)
            result["observation_source"] = "statement"
            result["data_revision"] += f":{ACCOUNT_VIEW_VERSION}"
            return result
        raise ValueError("未识别的部署观察合同，请离线转换旧工件")
