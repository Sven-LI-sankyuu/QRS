"""从已审计 Dataset 查询行情，仅显示已发布的数据版本。"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.index import DataIndex
from qrs.data.assets.market_watch import MARKETS, MarketWatchSnapshot, WatchMarket
from qrs.data.pipelines.market_watch import (
    WatchCalendar,
    build_market_watch,
    previous_session,
)
from qrs.data.sources.benchmark import load_benchmark_catalog
from qrs.io import FileIdentity, file_identity, read_json


@lru_cache(maxsize=24)
def _source_sessions(
    root: Path,
    identity: tuple[FileIdentity, ...],
    provider: str,
    settings: Settings,
    market: WatchMarket,
) -> tuple[str, ...]:
    """每个不可变版本核验一次内容，真实共同日期决定可展示范围。"""
    from qrs.data.pipelines.display_feeds import covered_sessions, display_frames

    manifest = read_json(root / "manifest.json")
    frames = display_frames(root, manifest)
    dates = covered_sessions(frames, manifest["symbols"], provider)
    if not dates:
        return ()
    calendar = WatchCalendar(market, settings, first=min(dates))
    expected = [
        day.date().isoformat()
        for day in calendar.calendar.sessions_in_range(min(dates), max(dates))
        if day.date().isoformat() not in calendar.excluded
    ]
    return tuple(
        day for prior, day in pairwise(expected) if prior in dates and day in dates
    )


@lru_cache(maxsize=96)
def _dataset_snapshot(
    settings: Settings,
    market: WatchMarket,
    session: str,
    revision: str,
    identity: tuple[FileIdentity, ...],
) -> MarketWatchSnapshot:
    """复用按版本和日期生成的只读视图，同一工件不随轮询重复哈希。"""
    return build_market_watch(
        session,
        MARKETS[market].dataset,
        revision,
        settings,
        market=market,
        persist=False,
    )


class MarketWatchQuery:
    """按目标日、真实来源覆盖和历史档案选择观察资料。"""

    def __init__(
        self,
        settings: Settings,
        market: WatchMarket = WatchMarket.CN,
        *,
        registry: DataIndex | None = None,
    ) -> None:
        """固定市场定义与只读观察目录。"""
        self.registry = registry
        self.market = market
        self.settings = settings

    def _source(self) -> tuple[Path, dict[str, Any], tuple[FileIdentity, ...]] | None:
        """定位最新审计来源，缺版本时返回空结果。"""
        from qrs.data.pipelines.display_feeds import display_source

        current = display_source(
            self.settings, MARKETS[self.market].dataset, registry=self.registry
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
            return root, manifest, identity
        return None

    def _available(self, source) -> tuple[str, ...]:
        """列表与详情使用同一版本及前收核验。"""
        root, manifest, identity = source
        return _source_sessions(
            root, identity, manifest["upstream_source_id"], self.settings, self.market
        )

    def sessions(self, *, include_pipeline: bool = True) -> dict[str, Any]:
        """目标未发布时默认选择最近真实日期，明确提供滞后事实。"""
        catalog = (
            self.settings.config_root
            / "data/benchmark-library"
            / (MARKETS[self.market].dataset + ".yaml")
        )
        source = self._source()
        target = (
            previous_session(market=self.market, settings=self.settings)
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
        if include_pipeline:
            from .data_operations import DataOperationsQuery, service_summary

            registry = (
                self.registry if self.registry is not None else DataIndex(self.settings)
            )
            operations = DataOperationsQuery(self.settings, registry).pipelines(
                sessions={self.market.value: result}, pipeline_id=self.market.value
            )
            if operations["pipelines"]:
                result["pipeline"] = operations["pipelines"][0]
                result["service"] = service_summary(
                    result["pipeline"], operations["scheduler"]
                )
            for field in ("source_id", "dataset_id", "covered_dates"):
                result.pop(field, None)
        return result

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
        value = _dataset_snapshot(
            self.settings, self.market, session, source[1]["revision"], source[2]
        )
        if (
            value.session_date != session
            or value.market != MARKETS[self.market].storage_key
        ):
            raise ValueError("收盘观察市场或日期与索引不一致")
        result = value.model_copy(deep=True)
        metadata = {
            entry.benchmark_id: entry
            for entry in load_benchmark_catalog(
                self.settings, MARKETS[self.market].dataset
            ).benchmarks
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
                if definition.relationship == "futures_series"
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
