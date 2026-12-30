"""登记派生因子特征的数据源能力，行情接口明确拒绝数值表。

发布由成功 Run 显式完成，审计复用标准数值合同；公式读取使用精确特征引用。
"""

from __future__ import annotations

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
from qrs.io import read_json, sha256_file, write_json

from .base import DataSourceAdapter


def audit_factor_values(directory: Path) -> dict[str, Any]:
    """显式审计数值键、时间、状态及发布时保存的完整性证据。"""
    from qrs.data.assets.factor_frame import validate_factor_frame

    manifest = read_json(directory / "manifest.json")
    path = directory / "values.parquet"
    if sha256_file(path) != manifest["files"][0]["sha256"]:
        raise ValueError("派生因子值内容哈希不一致")
    values = pd.read_parquet(path)
    validate_factor_frame(values)
    if (
        manifest["stage"] not in {"raw", "processed", "combined"}
        or set(values["stage"]) != {manifest["stage"]}
        or set(values.output_key) != {manifest["output_key"]}
        or values.empty
    ):
        raise ValueError("派生数据输出、阶段或数值网格无效")
    if manifest["stage"] == "combined":
        path = directory / "contributions.parquet"
        if sha256_file(path) != manifest["files"][1]["sha256"]:
            raise ValueError("合成贡献损坏")
        import numpy as np

        parts = pd.read_parquet(path)
        keys = ["output_key", "decision_at", "instrument_id"]
        sums = parts.groupby(keys).contribution.sum().sort_index()
        scores = values.set_index(keys).value.sort_index()
        if not sums.index.equals(scores.index) or not np.allclose(
            sums, scores, rtol=0, atol=1e-12
        ):
            raise ValueError("合成贡献与数值不一致")
    report = {
        "schema_version": "1.0",
        "status": "passed",
        "source_id": manifest["source_id"],
        "dataset_id": manifest["dataset_id"],
        "manifest_sha256": sha256_file(directory / "manifest.json"),
        "rows": len(values),
        "revision": manifest["revision"],
        "values_sha256": manifest["files"][0]["sha256"],
    }
    write_json(directory / "quality_report.json", report)
    return report


class FactorValuesAdapter(DataSourceAdapter):
    """公开派生值的审计能力，保留行情与特征各自的引用。"""

    definition = DataSourceDefinition(
        source_id="factor_values",
        name="因子数值",
        description="发布原值、处理值与合成值，行情单独绑定。",
        markets=["us_equity"],
        frequencies=["1d", "10m", "4h", "1h"],
        supports_incremental_update=False,
        data_kinds=["factor_values"],
    )

    def download(
        self, settings: Settings, request: DatasetDownloadRequest
    ) -> tuple[Path, dict[str, Any]]:
        """指引使用真实 Run 发布。"""
        raise ValueError("派生因子值请使用 qrs data publish-factor-values")

    def audit(self, dataset_path: Path) -> dict[str, Any]:
        """执行显式全文件审计。"""
        return audit_factor_values(dataset_path)

    def update(
        self, settings: Settings, request: DatasetUpdateRequest
    ) -> tuple[Path, dict[str, Any]]:
        """拒绝未实现的增量操作。"""
        raise ValueError("派生因子值近期仅支持完整 revision 发布")

    def subset(
        self, settings: Settings, request: DatasetSubsetRequest
    ) -> tuple[Path, dict[str, Any]]:
        """消费筛选在引用读取端完成。"""
        raise ValueError("派生因子值请绑定原 revision 并在实验冻结资产范围")

    def validate_reference(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, Any]:
        """行情引用不可指向数值表。"""
        raise ValueError(
            "factor_values 是特征数据，请使用 factors[].values_ref；data 仍需行情"
        )

    def load_frames(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, pd.DataFrame]:
        """行情读取边界拒绝派生特征。"""
        raise ValueError("factor_values 无 OHLCV 行情，不能作为交易或标签数据")
