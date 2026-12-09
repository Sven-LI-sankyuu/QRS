"""定义所有市场数据源必须实现的标准适配接口。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.contracts import (
    DatasetDownloadRequest,
    DatasetRef,
    DatasetSubsetRequest,
    DatasetUpdateRequest,
    DataSourceDefinition,
)


class DataSourceAdapter(ABC):
    """隔离供应商下载、格式、审计和读取规则的抽象基类。"""

    definition: DataSourceDefinition

    @abstractmethod
    def download(
        self, settings: Settings, request: DatasetDownloadRequest
    ) -> tuple[Path, dict[str, Any]]:
        """下载并原子发布新的 Dataset revision。"""

    @abstractmethod
    def audit(self, dataset_path: Path) -> dict[str, Any]:
        """审计一个已发布 revision 并返回质量报告。"""

    @abstractmethod
    def update(
        self, settings: Settings, request: DatasetUpdateRequest
    ) -> tuple[Path, dict[str, Any]]:
        """从既有 revision 创建具有 lineage 的增量更新 revision。"""

    @abstractmethod
    def subset(
        self, settings: Settings, request: DatasetSubsetRequest
    ) -> tuple[Path, dict[str, Any]]:
        """从既有 revision 派生保持原始文件不变的标的子集。"""

    @abstractmethod
    def validate_reference(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, Any]:
        """验证精确 Dataset 引用并返回 manifest。"""

    @abstractmethod
    def load_frames(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, pd.DataFrame]:
        """读取合同范围并转换为标准 OHLCV 表。"""
