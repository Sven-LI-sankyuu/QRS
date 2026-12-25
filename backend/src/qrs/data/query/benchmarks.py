"""查询已审核基准的共同区间，从统一的分区缓存读取选中行情。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.data.query.benchmark_models import BenchmarkOverlay, BenchmarkPoint
from qrs.data.sources.benchmark import BenchmarkDefinition, load_benchmark_catalog
from qrs.io import read_json


def benchmark_points(frame: pd.DataFrame, start: str, end: str) -> list[BenchmarkPoint]:
    """按交易日而非分区发布顺序计算收益与回撤，同日冲突不得静默选价。"""
    rows = frame.loc[frame["date"].between(start, end)]
    if rows.empty:
        return []
    prices = pd.to_numeric(rows["adjclose"], errors="raise")
    if (
        prices.isna().any()
        or (prices <= 0).any()
        or not prices.map(math.isfinite).all()
    ):
        raise ValueError("基准复权价格须为有限正数")
    return [
        BenchmarkPoint(
            date=day,
            cumulative_return_percent=total,
            drawdown_percent=drawdown,
        )
        for day, total, drawdown in zip(
            rows["date"],
            (prices / prices.iloc[0] - 1) * 100,
            (prices / prices.cummax() - 1) * 100,
            strict=True,
        )
    ]


class BenchmarkQuery:
    """把市场基准与研究或账户所选区间对齐。"""

    def __init__(self, settings: Settings, registry: DataIndex) -> None:
        """保存只读查询所需依赖。"""
        self.settings = settings
        self.registry = registry

    def benchmark_overlays(
        self, start: str, end: str, benchmark_ids: tuple[str, ...] | None = None
    ) -> list[dict[str, Any]]:
        """空选择只查已审计目录，指定标识才读取曲线。离线诊断可请求全库。"""
        from qrs.data.pipelines.display_feeds import (
            display_frames,
            display_source,
            ordered_daily_frame,
        )

        catalog = load_benchmark_catalog(self.settings)
        definitions = {item.benchmark_id: item for item in catalog.benchmarks}
        if benchmark_ids and set(benchmark_ids) - definitions.keys():
            raise ValueError("未知基准标识")
        current = display_source(self.settings, catalog.dataset_id)
        if current is not None:
            root, manifest = current
            source = "data_feed"
        else:
            source = "benchmark_library"
            selected = next(
                (
                    row
                    for row in self.registry.list_datasets()
                    if row["source_id"] == source
                    and row["dataset_id"] == catalog.dataset_id
                    and row["status"] == "passed"
                ),
                None,
            )
            manifest = {}
            if selected:
                root = Path(selected["path"])
                manifest = read_json(root / "manifest.json")
                if read_json(root / "quality_report.json").get("status") != "passed":
                    raise RuntimeError("基准版本未通过质量审计")
                if any(
                    manifest.get(key) != selected[key]
                    for key in ("source_id", "dataset_id", "revision")
                ):
                    raise RuntimeError("基准登记与清单身份不一致")
        entries = {item["benchmark_id"]: item for item in manifest.get("files", [])}
        overlays = []
        for symbol in benchmark_ids or definitions:
            entry = entries.get(symbol)
            definition = (
                BenchmarkDefinition.from_manifest(entry)
                if entry
                else definitions[symbol]
            )
            reason = None
            points = []
            if not manifest:
                reason = "平台基准库尚无已通过审计的版本"
            elif not entry:
                reason = "最新已审计版本尚未包含该基准"
            elif benchmark_ids != ():
                if current is not None:
                    frame = display_frames(
                        root,
                        manifest,
                        self.settings,
                        symbols=(symbol,),
                        period=(start, end),
                    ).get(symbol)
                else:
                    frame = ordered_daily_frame(
                        pd.read_csv(root / entry["file"], usecols=["date", "adjclose"])
                    )
                if frame is not None:
                    points = benchmark_points(frame, start, end)
                if not points:
                    reason = "该实验区间没有基准行情"
            overlays.append(
                BenchmarkOverlay(
                    **definition.model_dump(
                        mode="json", include=set(BenchmarkOverlay.model_fields)
                    ),
                    source_id=source,
                    dataset_id=catalog.dataset_id,
                    revision=manifest.get("revision"),
                    available=reason is None,
                    unavailable_reason=reason,
                    points=points,
                ).model_dump(mode="json")
            )
        return overlays
