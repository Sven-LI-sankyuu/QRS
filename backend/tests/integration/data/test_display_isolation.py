"""回归亚洲基准暂缺不连坐其他标的，严格保留非法价格与超期故障。"""

import json
from pathlib import Path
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
from qrs.io import read_json, sha256_file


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


@pytest.mark.parametrize("with_hourly", [False, True])
def test_display_keeps_separate_daily_and_hourly_originals(
    display_setup, monkeypatch, with_hourly
):
    """单查收盘和混合修复时，每条结论都能找到对应的请求与响应。"""
    from qrs.data.sources.multi.yahoo import daily

    settings, pipeline, _ = display_setup
    fetch = display._fetch_yahoo_display_frame
    start = int(pd.Timestamp("2026-12-07", tz="UTC").timestamp())

    def chart(times, values, closes):
        """构造缺收盘、整日缺失和单独重取的上游原文。"""
        quote = {name: values.copy() for name in ("open", "high", "low", "volume")}
        quote["close"] = closes.copy()
        result = {
            "meta": {"symbol": "SPY", "exchangeTimezoneName": "UTC"},
            "timestamp": times,
            "indicators": {"quote": [quote], "adjclose": [{"adjclose": closes}]},
        }
        return {"chart": {"error": None, "result": [result]}}

    second = None if with_hourly else 4
    broad = chart([start, start + 86400], [3, second], [None, second])
    original = json.loads(json.dumps(broad))
    narrow = chart([start], [3], [3])
    hourly = chart([start + 86400 + 36000], [4], [4])
    responses = iter([broad, narrow, hourly] if with_hourly else [broad, narrow])
    monkeypatch.setattr(daily, "request_json", lambda *a, **k: next(responses))

    def mixed(client, item, first, end, evidence, **kwargs):
        """SPY 按实际解析链读取，其他品种沿用完整样本。"""
        if item.benchmark_id != "SPY":
            return fetch(client, item, first, end, evidence, **kwargs)
        return daily._fetch_frame(
            client,
            item.upstream_symbol,
            start,
            start + 172800,
            max_attempts=1,
            timeout=1,
            evidence_directory=evidence,
            **kwargs,
        )

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", mixed)
    result = display.refresh_display_feed(settings, pipeline, "2026-12-08", "mixed")
    rows = read_json(Path(result["review_path"]))["repairs"]
    assert not list(responses)
    assert [row["date"] for row in rows] == (
        ["2026-12-07", "2026-12-08"] if with_hourly else ["2026-12-07"]
    )
    records = []
    for row in rows:
        path = Path(row["evidence_path"])
        assert row["evidence_sha256"] == sha256_file(path)
        (record,) = json.loads(path.read_text())
        assert (record["symbol"], record["date"], record["method"]) == (
            "SPY",
            row["date"],
            row["method"],
        )
        records.append(record)
    assert records[0]["narrow_request"]["period1"] == start
    assert records[0]["broad_response"] == original
    assert records[0]["narrow_response"] == narrow
    if with_hourly:
        assert records[1]["response"] == hourly


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "different_date",
        "different_symbol",
        "duplicate",
        "wrong_method",
        "no_response",
        "duplicate_day",
    ],
)
def test_bad_repair_evidence_blocks_publication(display_setup, monkeypatch, fault):
    """缺失、错配或重复的原件均不能支持这一日发布。"""
    settings, pipeline, _ = display_setup
    fetch = display._fetch_yahoo_display_frame
    parent = latest_feed(Registry(settings), "benchmark.global_core.1d")

    def broken(client, item, *args, **kwargs):
        """在获取后破坏修复结论与原件的一一对应关系。"""
        frame = fetch(client, item, *args, **kwargs)
        row = {"date": "2026-12-08", "method": "yahoo_1h_regular_session_aggregation"}
        record = {
            **row,
            "symbol": item.upstream_symbol,
            "request": {"interval": "1h"},
            "response": {"chart": {}},
        }
        if fault == "different_date":
            record["date"] = "2026-12-07"
        if fault == "different_symbol":
            record["symbol"] = "ABC"
        if fault == "wrong_method":
            record["method"] = "yahoo_1h_full_day_aggregation"
        if fault == "no_response":
            record.pop("response")
        frame.attrs["repaired_daily_rows"] = (
            [row, row] if fault == "duplicate_day" else [row]
        )
        frame.attrs["hourly_repair_evidence"] = (
            [] if fault == "missing" else [record] * (2 if fault == "duplicate" else 1)
        )
        return frame

    monkeypatch.setattr(display, "_fetch_yahoo_display_frame", broken)
    with pytest.raises(ValueError, match="修复原文"):
        display.refresh_display_feed(settings, pipeline, "2026-12-08", "broken")
    assert (
        latest_feed(Registry(settings), parent["feed_id"])["revision"]
        == parent["revision"]
    )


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


def test_benchmark_menu_and_selected_partitions(display_setup, monkeypatch):
    """打开目录不读行情，选中后只读取对应标的，并独立于分区交付顺序。"""
    from qrs.data.query import benchmarks

    settings, pipeline, items = display_setup
    display.refresh_display_feed(settings, pipeline, "2026-12-08", "selected")
    monkeypatch.setattr(
        benchmarks,
        "load_benchmark_catalog",
        lambda *_: SimpleNamespace(
            dataset_id=pipeline["dataset_key"], benchmarks=items
        ),
    )
    query = benchmarks.BenchmarkQuery(settings, Registry(settings))
    reads = []
    read = display.read_partition

    def traced(*args, **kwargs):
        """记录分区读取范围，故意按相反顺序提供交易日。"""
        reads.append(kwargs["symbols"])
        return read(*args, **kwargs).iloc[::-1]

    monkeypatch.setattr(display, "read_partition", traced)
    start, end = "2026-12-07", "2026-12-08"
    menu = query.benchmark_overlays(start, end, ())
    assert [row["benchmark_id"] for row in menu] == [
        item.benchmark_id for item in items
    ]
    assert all(row["available"] and not row["points"] for row in menu)
    with pytest.raises(ValueError, match="未知基准标识"):
        query.benchmark_overlays(start, end, ("missing",))
    assert not reads
    (curve,) = query.benchmark_overlays(start, end, ("SPY",))
    assert curve["benchmark_id"] == "SPY"
    assert [p["date"] for p in curve["points"]] == [start, end]
    assert reads and set(reads) == {("SPY",)}


def test_benchmark_return_follows_session_order():
    """乱序交易日按首日归零并计算回撤，冲突日、缺日期和非法价格在入图前失败。"""
    from qrs.data.query.benchmarks import benchmark_points

    start, middle, end = "2026-12-01", "2026-12-02", "2026-12-03"
    rows = pd.DataFrame({"date": [end, start, middle], "adjclose": [120, 100, 90]})
    ordered = display.ordered_daily_frame(rows)
    points = benchmark_points(ordered, start, end)
    assert [p.date for p in points] == [start, middle, end]
    assert [p.cumulative_return_percent for p in points] == pytest.approx([0, -10, 20])
    assert [p.drawdown_percent for p in points] == pytest.approx([0, -10, 0])
    with pytest.raises(ValueError, match="重复交易日"):
        display.ordered_daily_frame(rows.assign(date=[start, start, end]))
    with pytest.raises(ValueError, match="缺少交易日"):
        display.ordered_daily_frame(rows.assign(date=[start, None, end]))
    with pytest.raises(ValueError, match="有限正数"):
        benchmark_points(ordered.assign(adjclose=[0, 90, 120]), start, end)
