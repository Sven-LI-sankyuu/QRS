"""查询已审核基准的共同区间，按实际数据版本缓存只读结果。"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path
from threading import RLock
from typing import Any, cast

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.data.query.benchmark_models import BenchmarkOverlay, BenchmarkPoint
from qrs.data.sources.benchmark import BenchmarkDefinition, load_benchmark_catalog
from qrs.io import read_json


class BenchmarkQuery:
    """把市场基准与研究或账户所选区间对齐。"""

    def __init__(self, settings: Settings, registry: DataIndex) -> None:
        """保存只读查询所需依赖。"""
        self.settings = settings
        self.registry = registry
        self._benchmark_cache: OrderedDict[tuple, list[dict[str, Any]]] = OrderedDict()
        self._benchmark_lock = RLock()

    def benchmark_overlays(self, start: str, end: str) -> list[dict[str, Any]]:
        """按完整日期范围与已审计文件身份复用基准，原件变化仍触发重新核验。"""
        from copy import deepcopy

        from qrs.data.pipelines.display_feeds import display_source
        from qrs.io import file_identity

        catalog = load_benchmark_catalog(self.settings)
        current = display_source(self.settings, catalog.dataset_id)
        if current is None:
            revisions = [
                row
                for row in self.registry.list_datasets()
                if row["source_id"] == "benchmark_library"
                and row["dataset_id"] == catalog.dataset_id
                and row["status"] == "passed"
            ]
            identities = tuple(
                file_identity(path)
                for row in revisions[:1]
                for path in sorted(Path(row["path"]).glob("*"))
                if path.is_file()
            )
        else:
            root, manifest = current
            identities = tuple(
                file_identity(path)
                for path in [
                    root / "manifest.json",
                    *[root.parents[1] / row["file"] for row in manifest["partitions"]],
                ]
            )
        key = start, end, identities
        with self._benchmark_lock:
            if key not in self._benchmark_cache:
                self._benchmark_cache[key] = self._read_benchmark_overlays(start, end)
                if len(self._benchmark_cache) > 16:
                    self._benchmark_cache.popitem(last=False)
            self._benchmark_cache.move_to_end(key)
            return deepcopy(self._benchmark_cache[key])

    def _read_benchmark_overlays(self, start: str, end: str) -> list[dict[str, Any]]:
        """从已审计平台基准库读取指定日期范围，供回测与持续交易共用。"""
        overlay_fields = set(BenchmarkOverlay.model_fields)
        catalog = load_benchmark_catalog(self.settings)
        rows = [
            row
            for row in self.registry.list_datasets()
            if row["source_id"] == "benchmark_library"
            and row["dataset_id"] == catalog.dataset_id
            and row["status"] == "passed"
        ]
        from qrs.data.pipelines.display_feeds import display_frames, display_source

        current = display_source(self.settings, catalog.dataset_id)
        if not rows and current is None:
            return [
                BenchmarkOverlay(
                    **item.model_dump(mode="json", include=overlay_fields),
                    source_id="benchmark_library",
                    dataset_id=catalog.dataset_id,
                    available=False,
                    unavailable_reason="平台基准库尚无已通过审计的版本",
                ).model_dump(mode="json")
                for item in catalog.benchmarks
            ]

        feed_frames = None
        if current is not None:
            dataset_path, manifest = current
            feed_frames = display_frames(dataset_path, manifest, self.settings)
            selected = {
                "path": str(dataset_path),
                "source_id": "data_feed",
                "dataset_id": manifest["feed_id"],
                "revision": manifest["revision"],
            }
            rows = [selected]
        selected = rows[0]
        dataset_path = Path(str(selected["path"]))
        manifest = read_json(dataset_path / "manifest.json")
        quality = (
            read_json(dataset_path / "quality_report.json")
            if feed_frames is None
            else {"status": manifest["audit_state"]}
        )
        if quality.get("status") != "passed":
            raise RuntimeError("Registry 指向的基准 revision 未通过质量审计")
        if feed_frames is not None:
            manifest = {
                **manifest,
                "source_id": "data_feed",
                "files": current[1]["files"],
            }
        if (
            manifest.get("source_id") != selected["source_id"]
            or manifest.get("dataset_id") != selected["dataset_id"]
            or manifest.get("revision") != selected["revision"]
        ):
            raise RuntimeError("基准 Registry 记录与 manifest 身份不一致")
        entries = {str(item["benchmark_id"]): item for item in manifest["files"]}
        overlays: list[BenchmarkOverlay] = []
        for definition in catalog.benchmarks:
            if definition.benchmark_id not in entries:
                overlays.append(
                    BenchmarkOverlay(
                        **definition.model_dump(mode="json", include=overlay_fields),
                        source_id=selected["source_id"],
                        dataset_id=selected["dataset_id"],
                        revision=str(manifest["revision"]),
                        available=False,
                        unavailable_reason="最新已审计版本尚未包含该基准",
                    )
                )
                continue
            entry = entries[definition.benchmark_id]
            revision_definition = BenchmarkDefinition.from_manifest(entry)
            frame = (
                feed_frames[definition.benchmark_id].copy()
                if feed_frames is not None
                else pd.read_csv(
                    dataset_path / str(entry["file"]), parse_dates=["date"]
                )
            )
            frame["date"] = pd.to_datetime(frame["date"])
            selected_frame = frame.loc[
                (frame["date"] >= pd.Timestamp(start))
                & (frame["date"] <= pd.Timestamp(end)),
                ["date", "adjclose"],
            ].copy()
            if selected_frame.empty:
                overlays.append(
                    BenchmarkOverlay(
                        **revision_definition.model_dump(
                            mode="json", include=overlay_fields
                        ),
                        source_id=selected["source_id"],
                        dataset_id=selected["dataset_id"],
                        revision=str(manifest["revision"]),
                        available=False,
                        unavailable_reason="该实验区间没有基准行情",
                    )
                )
                continue
            prices = pd.to_numeric(selected_frame["adjclose"], errors="raise")
            if (prices <= 0).any():
                raise RuntimeError(f"基准 {definition.benchmark_id} 含非正复权价格")
            cumulative = (prices / float(prices.iloc[0]) - 1.0) * 100.0
            drawdown = (prices / prices.cummax() - 1.0) * 100.0
            dates = cast(list[pd.Timestamp], selected_frame["date"].tolist())
            points = [
                BenchmarkPoint(
                    date=date_value.date().isoformat(),
                    cumulative_return_percent=float(total_return),
                    drawdown_percent=float(dd),
                )
                for date_value, total_return, dd in zip(
                    dates,
                    cumulative,
                    drawdown,
                    strict=True,
                )
            ]
            overlays.append(
                BenchmarkOverlay(
                    **revision_definition.model_dump(
                        mode="json", include=overlay_fields
                    ),
                    source_id=selected["source_id"],
                    dataset_id=selected["dataset_id"],
                    revision=str(manifest["revision"]),
                    available=True,
                    points=points,
                )
            )
        return [item.model_dump(mode="json") for item in overlays]
