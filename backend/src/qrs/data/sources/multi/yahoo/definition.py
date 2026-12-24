"""实现 Yahoo Finance 日线数据源到标准 Dataset 合同的适配。"""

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
from qrs.data.assets.paths import resolve_dataset, verified_dataset_file
from qrs.data.instruments import standardize_us_equity_daily, us_equity_mapping
from qrs.data.quality.audit import audit_dataset
from qrs.data.sources.base import DataSourceAdapter
from qrs.data.sources.multi.yahoo.daily import (
    audited_yahoo_manifest,
    derive_yahoo_subset,
    download_yahoo_dataset,
    read_yahoo_csv,
    update_yahoo_dataset,
)


class YahooFinanceAdapter(DataSourceAdapter):
    """读取并验证 Yahoo Chart v8 产生的美股日线快照。"""

    definition = DataSourceDefinition(
        source_id="yahoo_finance",
        name="Yahoo Finance",
        description="研究探索用美股日线，保留原始 OHLCV、复权收盘和公司行动。",
        markets=["us_equity"],
        frequencies=["1d"],
        supports_incremental_update=True,
        update_description="从已审计父版本与重叠窗口创建新版本；历史修订要求完整重建。",
    )

    def download(
        self, settings: Settings, request: DatasetDownloadRequest
    ) -> tuple[Path, dict[str, Any]]:
        """调用 Yahoo 下载器创建初始完整快照。"""
        return download_yahoo_dataset(
            settings,
            dataset_id=request.dataset_id,
            symbols_path=Path(request.symbols_path),
            start=request.start.isoformat(),
            end_exclusive=request.end_exclusive.isoformat(),
            request_interval=request.request_interval,
            max_attempts=request.max_attempts,
            timeout=request.timeout,
        )

    def audit(self, dataset_path: Path) -> dict[str, Any]:
        """执行 Yahoo 文件与交易日质量审计。"""
        return audit_dataset(dataset_path)

    def update(
        self, settings: Settings, request: DatasetUpdateRequest
    ) -> tuple[Path, dict[str, Any]]:
        """以重叠窗口校验和复权因子衔接创建增量 revision。"""
        return update_yahoo_dataset(
            settings,
            dataset_id=request.dataset_id,
            base_revision=request.base_revision,
            end_exclusive=request.end_exclusive.isoformat(),
            overlap_days=request.overlap_days,
            request_interval=request.request_interval,
            max_attempts=request.max_attempts,
            timeout=request.timeout,
        )

    def subset(
        self, settings: Settings, request: DatasetSubsetRequest
    ) -> tuple[Path, dict[str, Any]]:
        """从 Yahoo revision 派生标的子集并保留父版本。"""
        return derive_yahoo_subset(
            settings,
            dataset_id=request.dataset_id,
            base_dataset_id=request.base_dataset_id,
            base_revision=request.base_revision,
            symbols_path=(
                Path(request.symbols_path) if request.symbols_path is not None else None
            ),
            exclude_symbols=request.exclude_symbols,
            reason=request.reason,
        )

    def validate_reference(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, Any]:
        """核对冻结引用、审计摘要及实验实际使用的文件。"""
        path, manifest, entries = self._reference(settings, reference)
        for entry in entries.values():
            verified_dataset_file(path, entry["file"], entry["sha256"])
        return manifest

    def _reference(
        self, settings: Settings, reference: DatasetRef
    ) -> tuple[Path, dict[str, Any], dict[str, dict[str, Any]]]:
        """读取元数据并返回实验所选标的的唯一文件项。"""
        path = resolve_dataset(
            settings, reference.source_id, reference.dataset_id, reference.revision
        )
        manifest = audited_yahoo_manifest(
            path, reference.dataset_id, reference.revision
        )
        entries = {entry["symbol"]: entry for entry in manifest["files"]}
        symbols = manifest["symbols"]
        if (
            len(entries) != len(manifest["files"])
            or len(entries) != len(symbols)
            or set(entries) != set(symbols)
        ):
            raise ValueError(f"Yahoo 标的清单与文件项不一致: {path}")
        missing = sorted(set(reference.symbols) - entries.keys())
        if missing:
            raise ValueError(f"Dataset 缺少合同标的: {missing}")
        request = manifest["request"]
        if reference.start.isoformat() < request["start_inclusive"]:
            raise ValueError("实验开始日期早于 Dataset 覆盖范围")
        if reference.end_exclusive.isoformat() > request["end_exclusive"]:
            raise ValueError("实验结束日期晚于 Dataset 覆盖范围")
        return path, manifest, {symbol: entries[symbol] for symbol in reference.symbols}

    def load_frames(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, pd.DataFrame]:
        """读取 Yahoo 压缩 CSV，并输出标准日线 DataFrame。"""
        path, _, entries = self._reference(settings, reference)
        frames: dict[str, pd.DataFrame] = {}
        for symbol, entry in entries.items():
            frame = read_yahoo_csv(path, entry)
            mask = (frame["date"].dt.date >= reference.start) & (
                frame["date"].dt.date < reference.end_exclusive
            )
            selected = frame.loc[mask].reset_index(drop=True)
            if selected.empty:
                raise RuntimeError(f"{symbol} 在实验区间内没有数据")
            mapping = us_equity_mapping(
                self.definition.source_id,
                symbol,
                reference.instrument_mapping_revision,
            )
            frames[symbol] = standardize_us_equity_daily(
                selected,
                mapping,
                reference.dataset_id,
                reference.revision,
            )
        return frames
