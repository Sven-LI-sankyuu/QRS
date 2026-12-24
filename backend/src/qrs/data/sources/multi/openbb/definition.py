"""读取通过日线研究审计的 OpenBB 快照，复用统一获取与发布流程。"""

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
from qrs.data.pipelines.ingestion import _validated_snapshot, audit_snapshot
from qrs.data.quality.audit import expected_sessions
from qrs.data.sources.base import DataSourceAdapter
from qrs.data.sources.multi.openbb.openbb_daily import research_frame
from qrs.data.sources.provider_contracts import IngestRequest, OpenBBEquityQuery


class OpenBBEquityAdapter(DataSourceAdapter):
    """将已审计覆盖范围内的 Yahoo 日线接入 DatasetRef 与标准 Bar。"""

    definition = DataSourceDefinition(
        source_id="openbb_yfinance",
        name="Yahoo Finance · OpenBB",
        description="双口径日线；审计后支持收盘可用假设研究，与旧 Yahoo 同一上游。",
        markets=["us_equity"],
        frequencies=["1d"],
        supports_incremental_update=False,
        supports_ingestion=True,
    )

    def download(
        self, settings: Settings, request: DatasetDownloadRequest
    ) -> tuple[Path, dict[str, Any]]:
        """统一通过类型化获取配置创建来源快照。"""
        raise ValueError("请使用 data ingest 与 openbb_equity 配置下载")

    def audit(self, dataset_path: Path) -> dict[str, Any]:
        """同时审计来源完整性、完整交易日历及标准行情。"""
        return audit_snapshot(dataset_path)

    def update(
        self, settings: Settings, request: DatasetUpdateRequest
    ) -> tuple[Path, dict[str, Any]]:
        """尚未实现复权历史的增量合并，明确拒绝该操作。"""
        raise ValueError("OpenBB 日线暂不支持增量合并；重新 ingest 创建完整新版本")

    def subset(
        self, settings: Settings, request: DatasetSubsetRequest
    ) -> tuple[Path, dict[str, Any]]:
        """实验直接冻结标的子集，当前不另行物化派生快照。"""
        raise ValueError("请在实验 data.symbols 中选择已审计标的")

    def validate_reference(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, Any]:
        """只放行已通过专用审计且显式接受收盘假设的历史研究。"""
        path = resolve_dataset(
            settings, reference.source_id, reference.dataset_id, reference.revision
        )
        manifest, report = _validated_snapshot(path)
        request = IngestRequest.model_validate(manifest["request"])
        if (
            manifest["source_id"] != self.definition.source_id
            or manifest["dataset_id"] != reference.dataset_id
            or manifest["revision"] != reference.revision
            or not isinstance(request.query, OpenBBEquityQuery)
        ):
            raise ValueError("OpenBB 日线身份或查询类型不一致")
        if report.get("scope") != "daily_equity_research" or not report.get(
            "research_ready"
        ):
            raise ValueError("OpenBB 快照尚未通过日线研究审计")
        if reference.availability_policy != "session_close":
            raise ValueError(
                "OpenBB 历史日线要求显式 availability_policy=session_close"
            )
        if reference.survivorship_bias != "current_constituents":
            raise ValueError(
                "OpenBB 当前快照未提供历史证券身份，不能声明 point_in_time"
            )
        if not set(reference.symbols).issubset(request.query.symbols):
            raise ValueError("OpenBB 快照缺少实验要求的标的")
        if (
            reference.start < request.query.start
            or reference.end_exclusive > request.query.end_exclusive
        ):
            raise ValueError("实验日期超出 OpenBB 快照覆盖")
        if request.query.coverage_policy == "per_symbol":
            coverage = {item["symbol"]: item for item in report["symbol_coverage"]}
            days = expected_sessions(str(reference.start), str(reference.end_exclusive))
            if not days:
                raise ValueError("实验区间没有交易日")
            for symbol in reference.symbols:
                item = coverage[symbol]
                if min(days) < item["first_date"] or max(days) > item["last_date"]:
                    raise ValueError(
                        f"{symbol} 实际覆盖 {item['first_date']} 至 "
                        f"{item['last_date']}，"
                        "不能请求缺失交易日"
                    )
        entries = {entry["chunk"]["subject"]: entry for entry in manifest["entries"]}
        for symbol in reference.symbols:
            entry = entries[symbol]
            normalized = f"chunks/{entry['chunk']['key']}.parquet"
            files = {file["path"]: file["sha256"] for file in entry["files"]}
            verified_dataset_file(path, normalized, files[normalized])
        return manifest

    def load_frames(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, pd.DataFrame]:
        """按冻结标的和日期读取已审计分块，确定性生成标准行情。"""
        manifest = self.validate_reference(settings, reference)
        path = resolve_dataset(
            settings, reference.source_id, reference.dataset_id, reference.revision
        )
        entries = {entry["chunk"]["subject"]: entry for entry in manifest["entries"]}
        result = {}
        for symbol in reference.symbols:
            key = entries[symbol]["chunk"]["key"]
            frame = pd.read_parquet(path / "chunks" / f"{key}.parquet")
            frame = frame.loc[
                (frame["date"] >= reference.start)
                & (frame["date"] < reference.end_exclusive)
            ].reset_index(drop=True)
            result[symbol] = research_frame(
                frame, symbol, reference.dataset_id, reference.revision
            )
        return result
