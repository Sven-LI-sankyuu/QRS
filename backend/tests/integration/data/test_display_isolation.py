"""回归亚洲基准暂缺不连坐其他标的，严格保留非法价格与超期故障。"""

from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feed_references import latest_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.pipelines import display_feeds as display
from qrs.data.sources.benchmark import BenchmarkDefinition
from qrs.data.sources.feed_sources import normalize_source_frame
from qrs.experiment.definition.index import Registry
from qrs.io import read_json


@pytest.fixture
def display_setup(tmp_path, monkeypatch):
    """使用真实合同、合并、分区和清单，仅替换上游 HTTP 与目录。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    settings.ensure_directories()
    items = [
        BenchmarkDefinition(
            benchmark_id=symbol,
            name=symbol,
            upstream_symbol=symbol,
            instrument_name=symbol,
            relationship="investable_proxy",
            asset_class="equity",
            market="us",
            calendar="24/7",
            currency="USD",
            timezone="UTC",
            freshness_lag_sessions=1 if symbol == "3088.HK" else 0,
        )
        for symbol in ["SPY", "QQQ", "BTC-USD", "3088.HK"]
    ]
    monkeypatch.setattr(
        display,
        "load_benchmark_catalog",
        lambda *args: SimpleNamespace(benchmarks=items),
    )
    from qrs.data.transport import transport_policy

    monkeypatch.setattr(
        transport_policy, "build_http_session", lambda *args: requests.Session()
    )
    definition = get_feed("benchmark.global_core.1d")

    def frame(symbol, last):
        """生成无关旧 OHLC 反常但收盘字段完整的展示事实。"""
        dates = pd.date_range("2026-12-07", last)
        return pd.DataFrame(
            {
                "symbol": symbol,
                "date": dates,
                "open": 1.0,
                "high": 0.5,
                "low": 2.0,
                "close": 3.0,
                "adjclose": 3.0,
                "volume": 0.0,
                "dividends": 0.0,
                "split_numerator": 1.0,
                "split_denominator": 1.0,
            }
        )

    tables = []
    for item in items:
        part = frame(item.benchmark_id, "2026-12-07")
        part["currency"] = "USD"
        part["calendar"] = "24/7"
        part["timezone"] = "UTC"
        part["calendar_exclusions"] = "[]"
        tables.append(part)
    batch = normalize_source_frame(
        pd.concat(tables, ignore_index=True),
        definition,
        {"created_at": "2026-12-08T01:00:00Z"},
    )
    merge_feed(settings, definition.feed_id, batch, definition.contract())

    def fetch(client, item, start, end, evidence, **kwargs):
        """香港收盘未到，美股与比特币返回完整目标数据。"""
        if item.benchmark_id == "3088.HK":
            raise RuntimeError("3088.HK 含空值: close")
        assert not kwargs["enforce_ohlc"]
        return frame(item.benchmark_id, "2026-12-08")

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", fetch)
    pipeline = {
        "pipeline_id": "benchmark",
        "source_id": "yahoo_finance",
        "dataset_key": "benchmark_library:test",
    }
    return settings, pipeline, items


def test_partial_publication_has_exact_per_symbol_freshness(display_setup):
    """美股与比特币推进一天，香港保留原已审计行且标明延迟。"""
    settings, pipeline, items = display_setup
    result = display.refresh_display_feed(settings, pipeline, "2026-12-08", "isolation")
    row = latest_feed(Registry(settings), result["feed_id"])
    manifest = read_json(__import__("pathlib").Path(row["path"]) / "manifest.json")
    statuses = manifest["symbol_freshness"]
    assert statuses["3088.HK"] == {
        "target_date": "2026-12-08",
        "actual_date": "2026-12-07",
        "lag_sessions": 1,
        "status": "deferred",
        "provider_used": "yahoo_finance",
    }
    assert all(
        statuses[symbol]["actual_date"] == "2026-12-08"
        and statuses[symbol]["status"] == "current"
        for symbol in ["SPY", "QQQ", "BTC-USD"]
    )
    assert manifest["row_count"] == 7


def test_lag_clears_after_same_source_catches_up(display_setup, monkeypatch):
    """延迟标的补齐前保留警告，补齐后读取最新版本，历史暂缺不再触发警告。"""
    from qrs.data.query.data_status import data_status

    settings, pipeline, _ = display_setup
    display.refresh_display_feed(settings, pipeline, "2026-12-08", "deferred")
    assert [i.code for i in data_status(settings).issues] == ["FEED_LAGGING"]
    fetch = display._fetch_yahoo_display_frame

    def complete(client, item, *args, **kwargs):
        """按相同价格补齐上一批暂缺的当日行情。"""
        if item.benchmark_id == "3088.HK":
            frame = fetch(
                client, item.model_copy(update={"benchmark_id": "SPY"}), *args, **kwargs
            )
            return frame.assign(symbol=item.benchmark_id)
        return fetch(client, item, *args, **kwargs)

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", complete)
    display.refresh_display_feed(settings, pipeline, "2026-12-08", "complete")
    assert not data_status(settings, "3088.HK").issues


def test_overdue_or_bad_price_remains_blocking(display_setup, monkeypatch):
    """超预算暂缺和非法真实收盘价均不能借部分发布隐藏。"""
    settings, pipeline, items = display_setup
    with pytest.raises(RuntimeError, match="空值"):
        display.refresh_display_feed(settings, pipeline, "2026-12-09", "overdue")

    def invalid(*args, **kwargs):
        """非正价格属于数据错误，不能沿用旧版本掩盖。"""
        raise RuntimeError("SPY 含非正价格")

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", invalid)
    with pytest.raises(RuntimeError, match="非正价格"):
        display.refresh_display_feed(settings, pipeline, "2026-12-08", "bad-price")


def test_declared_backup_replaces_whole_series_and_records_boundary(
    display_setup, monkeypatch
):
    """备用源须覆盖旧序列全部主键；元数据与每条记录均保留来源。"""
    from qrs.data.sources.multi.stooq import stooq

    settings, pipeline, items = display_setup
    for index, item in enumerate(items):
        if item.benchmark_id == "SPY":
            items[index] = item.model_copy(update={"fallback_providers": ("stooq",)})

    primary = display._fetch_yahoo_display_frame

    def fetch(*args, **kwargs):
        """模拟受支持的美国证券主源暂缺，其他标的沿原测试场景。"""
        if args[1].benchmark_id == "SPY":
            raise RuntimeError("SPY 含空值: close")
        return primary(*args, **kwargs)

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", fetch)

    def backup(settings, symbol, start, end, evidence):
        """返回完整审阅范围，测试过程中无实际下载。"""
        return pd.DataFrame(
            {
                "symbol": symbol,
                "date": pd.date_range("2026-12-07", "2026-12-08"),
                "open": 4.0,
                "high": 4.0,
                "low": 4.0,
                "close": 4.0,
                "adjclose": 4.0,
                "volume": 0.0,
                "dividends": 0.0,
                "split_numerator": 1.0,
                "split_denominator": 1.0,
            }
        )

    monkeypatch.setattr(stooq, "fetch_daily", backup)
    result = display.refresh_display_feed(settings, pipeline, "2026-12-08", "backup")
    from pathlib import Path

    row = latest_feed(Registry(settings), result["feed_id"])
    manifest = read_json(Path(row["path"]) / "manifest.json")
    assert manifest["symbol_freshness"]["SPY"]["provider_used"] == "stooq"
    assert manifest["provider_boundaries"][0]["scope"] == "whole_series_replacement"
    frame = display.read_feed_frame(
        Registry(settings),
        result["feed_id"],
        result["feed_revision"],
        symbols=["SPY"],
        start="2026-12-07",
        end_exclusive="2026-12-09",
    )
    assert frame.provider_used.tolist() == ["stooq", "stooq"]


def test_display_republish_after_price_revision(display_setup, monkeypatch):
    """一次历史修订后再补齐暂缺标的，修订可知时间不能混入供应商字段。"""
    settings, pipeline, _ = display_setup
    fetch = display._fetch_yahoo_display_frame

    def revised(client, item, *args, **kwargs):
        """首日美股价格修订，香港仍暂缺。"""
        frame = fetch(client, item, *args, **kwargs)
        if item.benchmark_id == "SPY":
            frame.loc[0, "adjclose"] = 2.95
        return frame

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", revised)
    first = display.refresh_display_feed(settings, pipeline, "2026-12-08", "revision")
    assert first["historical_changes"] == 1

    def complete(client, item, *args, **kwargs):
        """香港收盘价随后到齐，其他行情与修订一致。"""
        if item.benchmark_id == "3088.HK":
            item = item.model_copy(update={"benchmark_id": "QQQ"})
        return revised(client, item, *args, **kwargs)

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", complete)
    last = display.refresh_display_feed(settings, pipeline, "2026-12-08", "catch-up")
    assert last["historical_changes"] == 0
    frame = display.read_feed_frame(
        Registry(settings),
        last["feed_id"],
        last["feed_revision"],
        symbols=["SPY", "3088.HK"],
        start="2026-12-07",
        end_exclusive="2026-12-09",
        fixed_membership=False,
    )
    assert len(frame) == 4
    assert frame.loc[frame.revision_available_at.notna(), "adjclose"].tolist() == [2.95]


@pytest.mark.parametrize("history", [False, True])
def test_per_record_dates_are_local(tmp_path, history):
    """亚洲首日落在前一个 UTC 日期，半开区间右端的亚洲次日不能提前读出。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    settings.ensure_directories()
    definition = get_feed("benchmark.global_core.1d")
    frame = pd.DataFrame(
        [
            dict(
                symbol=symbol,
                date=day,
                timezone=zone,
                calendar="24/7",
                currency="USD",
                calendar_exclusions="[]",
                open=3.0,
                high=3.0,
                low=3.0,
                close=3.0,
                adjclose=3.0,
                volume=1.0,
                dividends=0.0,
                split_numerator=1.0,
                split_denominator=1.0,
            )
            for symbol, zone in (("HK", "Asia/Hong_Kong"), ("US", "America/New_York"))
            for day in pd.date_range("2026-12-07", "2026-12-08")
        ]
    )
    batch = normalize_source_frame(
        frame, definition, {"created_at": "2026-12-09T12:00:00Z"}
    )
    result = merge_feed(settings, definition.feed_id, batch, definition.contract())
    for day in ("2026-12-07", "2026-12-08"):
        selected = display.read_feed_frame(
            Registry(settings),
            definition.feed_id,
            result["revision"],
            symbols=["HK", "US"],
            start=day,
            end_exclusive=(pd.Timestamp(day) + pd.Timedelta(days=1)).date().isoformat(),
            include_history=history,
        )
        assert selected.symbol.tolist() == ["HK", "US"]
        assert pd.to_datetime(selected.date).dt.strftime("%Y-%m-%d").tolist() == [
            day,
            day,
        ]


def test_incomplete_display_parent_stops_before_fetch(display_setup, monkeypatch):
    """父版缺一条已发布事实，即使标的仍在也必须在下载前阻断。"""
    settings, pipeline, _ = display_setup
    display.refresh_display_feed(settings, pipeline, "2026-12-08", "full-parent")
    read = display.read_feed_frame

    def incomplete(*args, **kwargs):
        """模拟时间边界截掉一行。"""
        frame = read(*args, **kwargs)
        rows = frame.index[frame.symbol == "SPY"]
        assert len(rows) == 2
        return frame.drop(index=rows[0])

    def unexpected(*args, **kwargs):
        """前置检查失败不能发起外部请求。"""
        pytest.fail("父版不完整仍触发下载")

    monkeypatch.setattr(display, "read_feed_frame", incomplete)
    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", unexpected)
    with pytest.raises(ValueError, match="父版回读行数"):
        display.refresh_display_feed(settings, pipeline, "2026-12-08", "incomplete")
