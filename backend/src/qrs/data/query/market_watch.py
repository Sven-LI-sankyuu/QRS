"""从已审计 Dataset 查询行情，仅显示已发布的数据版本。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feed_evidence import evidence_json, read_operation
from qrs.data.assets.index import DataIndex
from qrs.data.assets.market_watch import MARKETS, MarketWatchSnapshot, WatchMarket
from qrs.data.pipelines.market_watch import (
    WatchCalendar,
    build_market_watch,
    previous_session,
)
from qrs.data.sources.benchmark import load_benchmark_catalog
from qrs.io import FileIdentity, file_identity


def indexed_sessions(settings, pipeline, row, manifest, clock):
    """读取同源同版本的发布回执。旧版本只有水位时保留未核验标记。"""
    import json

    from qrs.storage.sqlite_index import readonly_rows

    ops = settings.storage_root / "data_ops.db"
    key = pipeline["pipeline_id"]
    target = previous_session(clock, WatchMarket(key), settings)
    receipts = readonly_rows(
        ops,
        """
        SELECT json_extract(metadata_json,'$.covered_dates') dates
        FROM data_runs WHERE pipeline_id=? AND source_id=?
        AND dataset_key=?
        AND state='succeeded' AND published_revision=? AND
        json_type(metadata_json,'$.covered_dates')='array'
        ORDER BY finished_at DESC LIMIT 1""",
        (
            key,
            pipeline["source_id"],
            pipeline["dataset_key"],
            row["revision"],
        ),
    )
    dates = json.loads(receipts[0]["dates"]) if receipts else []

    marks = manifest.get("symbol_freshness", {})
    latest = max((d for d in dates if d <= target), default=None)
    if not receipts and marks and set(marks) == set(manifest["symbols"]):
        latest = min(v["actual_date"] for v in marks.values())
    return dict(
        coverage="verified" if receipts else "unverified",
        target_session=target,
        last_published_session=latest,
        covered_dates=dates,
        **coverage_gaps(WatchMarket(key), settings, dates, target),
        source_id=pipeline["source_id"],
        dataset_id=pipeline["dataset_key"].split(":", 1)[1],
    )


def coverage_gaps(market, settings, dates, target):
    """按本市场有效时段核对从首个完整日期到目标日的全部缺口。"""
    available = {day for day in dates if target and day <= target}
    if not available:
        return {}
    first = min(available)
    calendar = WatchCalendar(market, settings, first=first)
    expected = [
        day.date().isoformat()
        for day in calendar.calendar.sessions_in_range(first, target)
        if day.date().isoformat() not in calendar.excluded
    ]
    missing = [day for day in expected if day not in available]
    return dict(
        previous_dates=dict(zip(expected[1:], expected, strict=False)),
        missing_dates=missing,
        lagging=bool(missing),
    )


@lru_cache(maxsize=24)
def _source_sessions(
    root: Path,
    identity: tuple[FileIdentity, ...],
    provider: str,
    settings: Settings,
    market: WatchMarket,
    symbols: tuple[str, ...],
) -> tuple[str, ...]:
    """每个不可变版本核验一次内容，真实共同日期决定可展示范围。"""
    from qrs.data.pipelines.display_feeds import (
        covered_sessions,
        display_frames,
        watch_sessions,
    )

    original = evidence_json(root / "manifest.json")
    manifest = {
        **original,
        "symbols": list(symbols),
        "partitions": [
            entry
            for entry in original["partitions"]
            if set(symbols).intersection(entry["symbols"])
        ],
    }
    frames = display_frames(root, manifest, settings)
    dates = covered_sessions(frames, manifest["symbols"], provider)
    return watch_sessions(dates, market, settings)


@lru_cache(maxsize=96)
def _dataset_snapshot(
    settings: Settings,
    market: WatchMarket,
    session: str,
    revision: str,
    identity: tuple[FileIdentity, ...],
    breadth_json: str,
    provider: str,
    dataset: str,
) -> MarketWatchSnapshot:
    """复用按版本和日期生成的只读视图，同一工件不随轮询重复哈希。"""
    return build_market_watch(
        session,
        dataset,
        revision,
        settings,
        market=market,
        persist=False,
        breadth_selection=json.loads(breadth_json),
        source_id=provider,
    )


class MarketWatchQuery:
    """按目标日、真实来源覆盖和历史档案选择观察资料。"""

    def __init__(
        self,
        settings: Settings,
        market: WatchMarket = WatchMarket.CN,
        *,
        registry: DataIndex | None = None,
        dataset_id: str | None = None,
        source_id: str | None = None,
    ) -> None:
        """固定市场定义与只读观察目录。"""
        self.registry = registry
        self.market = market
        self.settings = settings
        self.dataset = dataset_id or MARKETS[market].dataset
        self.provider = source_id
        if source_id is not None:
            from qrs.data.pipelines.pipeline_catalog import validate_source

            validate_source(market.value, source_id)

    def _source(self) -> tuple[Path, dict[str, Any], tuple[FileIdentity, ...]] | None:
        """定位最新审计来源，缺版本时返回空结果。"""
        from qrs.data.pipelines.display_feeds import display_source

        current = display_source(
            self.settings,
            self.dataset,
            registry=self.registry,
            source_id=self.provider,
            pipeline_id=self.market.value,
        )
        if current is not None:
            root, manifest = current
            identity = tuple(
                file_identity(path)
                for path in [
                    root / "manifest.json",
                    *[
                        root.parents[1] / entry["file"]
                        for entry in manifest["partitions"]
                    ],
                ]
            )
            catalog = (
                self.settings.config_root
                / "data/benchmark-library"
                / (self.dataset + ".yaml")
            )
            identity += (file_identity(catalog),)
            return root, manifest, identity
        return None

    def _available(self, source) -> tuple[str, ...]:
        """列表与详情使用同一版本及前收核验。"""
        root, manifest, identity = source
        return _source_sessions(
            root,
            identity,
            manifest["upstream_source_id"],
            self.settings,
            self.market,
            tuple(manifest["symbols"]),
        )

    @read_operation
    def sessions(
        self, *, include_pipeline: bool = True, now: datetime | None = None
    ) -> dict[str, Any]:
        """目标未发布时默认选择最近真实日期，明确提供滞后事实。"""
        now = now or datetime.now(UTC)
        catalog = (
            self.settings.config_root
            / "data/benchmark-library"
            / (self.dataset + ".yaml")
        )
        source = self._source()
        target = (
            previous_session(now, market=self.market, settings=self.settings)
            if source or catalog.is_file()
            else None
        )
        available: set[str] = set()
        if source and target is not None:
            available.update(day for day in self._available(source) if day <= target)
        values = sorted(available, reverse=True)
        last = values[0] if values else None
        result = {
            "default_session": target if target in available else last,
            "target_session": target,
            "last_published_session": last,
            "lagging": target is not None and target not in available,
            "sessions": values,
            "service": None,
            "pipeline": None,
        }
        if source:
            manifest = source[1]
            result["source_id"] = manifest["upstream_source_id"]
            result["dataset_id"] = manifest["dataset_id"]
            result["covered_dates"] = values
        result.update(coverage_gaps(self.market, self.settings, values, target))
        if include_pipeline and self.dataset == MARKETS[self.market].dataset:
            from .data_operations import DataOperationsQuery, service_summary

            registry = (
                self.registry if self.registry is not None else DataIndex(self.settings)
            )
            operations = DataOperationsQuery(self.settings, registry).pipelines(
                sessions={self.market.value: result},
                pipeline_id=self.market.value,
                now=now,
            )
            if operations["pipelines"]:
                result["pipeline"] = operations["pipelines"][0]
                result["service"] = service_summary(
                    result["pipeline"], operations["scheduler"]
                )
            for field in (
                "source_id",
                "dataset_id",
                "covered_dates",
                "missing_dates",
                "previous_dates",
            ):
                result.pop(field, None)
        return result

    @read_operation
    def snapshot(self, session: str | None = None) -> MarketWatchSnapshot:
        """指定日期严格读取，默认日期由真实已发布资料决定。"""
        session = session or self.sessions()["default_session"]
        if session is None:
            raise FileNotFoundError("该市场暂无已发布行情")
        if date.fromisoformat(session).isoformat() != session:
            raise ValueError("收盘日期格式无效")
        source = self._source()
        if source is None or session not in self._available(source):
            raise FileNotFoundError(f"该市场没有已发布的行情日期 {session}")
        breadth = None
        if self.market == WatchMarket.CN:
            from .market_breadth import market_breadth

            breadth = market_breadth(self.settings, session)
        value = _dataset_snapshot(
            self.settings,
            self.market,
            session,
            source[1]["revision"],
            source[2],
            json.dumps(breadth, ensure_ascii=False, sort_keys=True),
            source[1]["upstream_source_id"],
            self.dataset,
        )
        if (
            value.session_date != session
            or value.market != MARKETS[self.market].storage_key
        ):
            raise ValueError("收盘观察市场或日期与索引不一致")
        result = value.model_copy(deep=True)
        metadata = {
            entry.benchmark_id: entry
            for entry in load_benchmark_catalog(self.settings, self.dataset).benchmarks
        }
        for item in result.items:
            definition = metadata[item["benchmark_id"]]
            item["price_precision"] = (
                definition.price_precision
                if definition.relationship != "investable_proxy"
                else 3
            )
            item["quote_unit"] = definition.quote_unit or (
                "点" if definition.relationship == "index" else definition.currency
            )
            item["return_basis"] = (
                "price_return"
                if definition.relationship in {"futures_series", "index"}
                else "adjusted_return"
            )
        result.presentation = {
            "quote_label": "品种",
            "trend_label": "累计涨跌幅",
            "show_adjusted_return": any(
                item["relationship"] == "investable_proxy" for item in result.items
            ),
        }
        return result
