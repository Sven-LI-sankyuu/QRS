"""从正式中证分区验证既有看盘报告、零下载准备与按目录收窄的缓存读取。"""

import sys

import pandas as pd
import pytest
from support.feed_fixtures import settings_at

from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.pipelines import display_feeds
from qrs.data.pipelines.ops_store import DataOpsStore
from qrs.data.query.market_watch import MarketWatchQuery
from qrs.io import write_yaml

FEED = "csi.cn_index.1d.price"


@pytest.mark.parametrize(
    ("at", "expected", "following"),
    [
        ("2026-12-31T16:00:00Z", "2026-12-31", "2027-01-04"),
        ("2027-01-04T07:29:59Z", "2026-12-31", "2027-01-04"),
        ("2027-01-04T07:30:00Z", "2027-01-04", "2027-01-05"),
    ],
)
def test_csi_watch_and_schedule_agree_across_new_year(at, expected, following):
    """上海跨年后继续显示上场收盘，元旦后首场收盘满三十分钟才切换。"""
    from datetime import datetime

    from qrs.data.pipelines.feed_schedule import schedule_window
    from qrs.data.pipelines.market_watch import previous_session

    now = datetime.fromisoformat(at)
    window = schedule_window("daily_post_close:XSHG:30", "Asia/Shanghai", now)
    assert window["target_date"] == previous_session(now) == expected
    assert window["next_run_at"] == f"{following}T07:30:00+00:00"


def catalog(settings, symbols):
    """声明真实价格指数和点位口径，不把基金代理改名为指数。"""
    write_yaml(
        settings.config_root / "data/benchmark-library.yaml",
        dict(
            schema_version="1.0",
            dataset_id="core-global-benchmarks-1d-5y",
            price_field="adjclose",
            benchmarks=[],
        ),
    )
    value = dict(
        schema_version="1.0",
        dataset_id="cn-market-watch-1d",
        price_field="close",
        benchmarks=[
            dict(
                benchmark_id=symbol,
                name=symbol,
                upstream_symbol=symbol,
                instrument_name=symbol,
                relationship="index",
                asset_class="equity",
                market="cn_equity",
                currency="CNY",
                calendar="XSHG",
                timezone="Asia/Shanghai",
                quote_unit="点",
                price_precision=2,
            )
            for symbol in symbols
        ],
    )
    write_yaml(
        settings.config_root / "data/benchmark-library/cn-market-watch-1d.yaml", value
    )
    return value


def setup(settings):
    """发布两指数两日实际合同样本，任务保持手动维护。"""
    symbols = ["000300.SSE", "000905.SSE"]
    catalog(settings, symbols)
    frame = pd.DataFrame(
        [
            dict(
                symbol=symbol,
                timestamp=pd.Timestamp(day + "T07:00Z"),
                available_at=pd.Timestamp(day + "T08:00Z"),
                currency="CNY",
                open=10.0,
                high=12.0,
                low=9.0,
                close=10.0 if day.endswith("01") else 11.0,
                volume=100.0,
                source_trading_value=1000.0,
                source_peg=1.0,
            )
            for symbol in symbols
            for day in ["2026-12-01", "2026-12-02"]
        ]
    )
    result = merge_feed(settings, FEED, frame, get_feed(FEED, settings).contract())
    pipeline = dict(
        pipeline_id="cn",
        label="中证价格指数",
        kind="market_watch",
        dataset_key="benchmark_library:cn-market-watch-1d",
        source_id="csi",
        calendar="XSHG",
        schedule_rule="daily_post_close:XSHG:30",
        enabled=False,
    )
    DataOpsStore(settings).configure(pipeline)
    return result, pipeline


def test_csi_prices_use_existing_report_without_adjusted_price_alias(
    tmp_path, monkeypatch
):
    """无复权字段也能按真实指数收盘计算变化，未知成交单位留空，重复准备零请求。"""
    from qrs.data.sources.cn.csi import history

    settings = settings_at(tmp_path)
    publication, pipeline = setup(settings)
    calls = []

    def forbidden(*args, **kwargs):
        """已有两日事实时禁止创建上游会话。"""
        calls.append(True)
        raise AssertionError("must not fetch")

    monkeypatch.setattr(history, "build_http_session", forbidden)
    result = display_feeds.refresh_display_feed(
        settings, pipeline, "2026-12-02", "read-only-fixture"
    )
    assert result["feed_revision"] == publication["revision"] and calls == []
    snapshot = MarketWatchQuery(settings).snapshot("2026-12-02")
    assert snapshot.source["upstream_source_id"] == "csi"
    assert len(snapshot.items) == 2
    assert "复权收益" not in snapshot.report.tables[0]["columns"]
    for item in snapshot.items:
        assert item["close"] == 11 and item["previous_close"] == 10
        assert item["change_percent"] == pytest.approx(10)
        assert item["return_basis"] == "price_return" and item["quote_unit"] == "点"
        assert item["volume"] is None
    monkeypatch.setitem(sys.modules, "qrs.data.sources.cn.csi.history", None)
    assert (
        MarketWatchQuery(settings).snapshot("2026-12-02").report.report_id
        == snapshot.report.report_id
    )


def test_catalog_scope_changes_invalidate_cached_report(tmp_path):
    """预热两指数后改成只许一只，目录与缓存报告均只返回该只。"""
    settings = settings_at(tmp_path)
    setup(settings)
    query = MarketWatchQuery(settings)
    full = query.snapshot("2026-12-02")
    assert len(full.items) == 2
    catalog(settings, ["000300.SSE"])
    write_yaml(
        settings.config_root / "data/access.yaml",
        dict(feeds={FEED: dict(symbols=["000300.SSE"])}),
    )
    subset = query.snapshot("2026-12-02")
    assert [item["benchmark_id"] for item in subset.items] == ["000300.SSE"]
    assert subset.report.report_id != full.report.report_id
    catalog(settings, ["000300.SSE", "000905.SSE"])
    with pytest.raises(PermissionError):
        query.snapshot("2026-12-02")


def test_cached_session_list_rejects_permission_change_before_return(
    tmp_path, monkeypatch
):
    """日期列表命中缓存后若许可在本次读取内改变，返回前仍拒绝。"""
    settings = settings_at(tmp_path)
    setup(settings)
    query = MarketWatchQuery(settings)
    assert query.sessions()["sessions"]
    available = query._available

    def withdraw(source):
        """复用已核验日期后模拟当前工作区撤权。"""
        result = available(source)
        write_yaml(
            settings.config_root / "data/access.yaml",
            dict(feeds={FEED: dict(read=False)}),
        )
        return result

    monkeypatch.setattr(query, "_available", withdraw)
    with pytest.raises(PermissionError, match="读取期间数据许可变化"):
        query.sessions()


def test_readonly_custom_view_uses_explicit_source_without_changing_default(
    tmp_path, monkeypatch
):
    """明确选择单独目录的只读接口使用中证，原看盘来源与维护状态保持原值。"""
    import socket

    from fastapi.testclient import TestClient

    from qrs.api.app import create_app

    settings = settings_at(tmp_path)
    publication, pipeline = setup(settings)
    selected = catalog(settings, ["000300.SSE", "000905.SSE"])
    selected["dataset_id"] = "cn-csi-price-1d"
    write_yaml(
        settings.config_root / "data/benchmark-library/cn-csi-price-1d.yaml", selected
    )
    original = {**pipeline, "source_id": "eastmoney"}
    store = DataOpsStore(settings)
    store.configure(original)

    def forbidden(*args, **kwargs):
        """只读接口验证禁止建立上游连接。"""
        raise AssertionError("must remain offline")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    client = TestClient(create_app(settings), base_url="http://127.0.0.1")
    response = client.get(
        "/api/market-watch/cn",
        params=dict(session="2026-12-02", dataset="cn-csi-price-1d", source="csi"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (
        len(body["items"]) == 2
        and body["source"]["revision"] == publication["revision"]
    )
    assert body["source"]["upstream_source_id"] == "csi"
    assert (
        next(p for p in store.pipelines() if p["pipeline_id"] == "cn")["source_id"]
        == "eastmoney"
    )
    sessions = client.get(
        "/api/market-watch/sessions",
        params=dict(market="cn", dataset="cn-csi-price-1d", source="csi"),
    )
    assert sessions.status_code == 200 and sessions.json()["pipeline"] is None
    invalid = client.get(
        "/api/market-watch/sessions", params=dict(market="cn", source="unknown")
    )
    assert invalid.status_code == 409 and "尚未实现" in invalid.json()["detail"]
    from qrs.data.pipelines.market_watch import build_market_watch

    built = build_market_watch(
        "2026-12-02", "cn-csi-price-1d", settings=settings, source_id="csi"
    )
    reports = settings.storage_root / "market_watch/cn_equity"
    assert (reports / "cn-csi-price-1d/2026-12-02/latest.json").is_file()
    assert not (reports / "2026-12-02/latest.json").exists()
    assert built.report.report_id == body["report"]["report_id"]


def test_next_day_prices_keep_yesterday_identity_and_corrections_change_it(tmp_path):
    """新增次日行情保持昨日报告，真实更正更新原日报告及准确父引用。"""
    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.index import DataIndex

    settings = settings_at(tmp_path)
    first, _ = setup(settings)
    query = MarketWatchQuery(settings)
    original = query.snapshot("2026-12-02")
    index = DataIndex(settings)
    frame = read_feed_frame(
        index,
        FEED,
        first["revision"],
        symbols=["000300.SSE", "000905.SSE"],
        start="2026-12-02",
        end_exclusive="2026-12-03",
    )
    following = frame.copy()
    following["timestamp"] += pd.Timedelta(days=1)
    following["available_at"] += pd.Timedelta(days=1)
    merge_feed(settings, FEED, following, get_feed(FEED, settings).contract())
    assert query.snapshot("2026-12-02").report.report_id == original.report.report_id
    revised = frame.copy()
    revised["close"] = 10.5
    revised["available_at"] += pd.Timedelta(hours=1)
    publication = merge_feed(
        settings,
        FEED,
        revised,
        get_feed(FEED, settings).contract(),
        accept_historical_revision=True,
    )
    corrected = query.snapshot("2026-12-02")
    assert corrected.report.report_id != original.report.report_id
    assert corrected.source["revision"] == publication["revision"]
    assert all(item["change_percent"] == pytest.approx(5) for item in corrected.items)


def test_scheduled_close_is_unique(tmp_path, monkeypatch):
    """使用正式样本发布和真实日历，重复成功与进度丢失后仍只有一份快报。"""
    import os
    from datetime import UTC, datetime

    from qrs.data.pipelines import market_watch
    from qrs.data.pipelines.notifications import check_data
    from qrs.io import write_json
    from qrs.notifications.adapters.feishu import render_pages
    from qrs.notifications.store import NotificationStore, event_from_row

    settings = settings_at(tmp_path)
    publication, pipeline = setup(settings)
    store = DataOpsStore(settings)
    store.configure({**pipeline, "enabled": True})
    now = datetime(2026, 12, 2, 9, tzinfo=UTC)
    monkeypatch.setattr(market_watch, "utc_now", lambda: now.isoformat())
    store.heartbeat(os.getpid(), now.isoformat())
    with store.connect() as db:
        db.execute("UPDATE scheduler_heartbeats SET heartbeat_at=?", (now.isoformat(),))
    root = settings.storage_root / "health_probes"
    write_json(
        root / "activation.json", dict(activation_at="2026-12-01T00:00:00+00:00")
    )
    directory = settings.config_root / "notifications"
    write_yaml(directory / "settings.yaml", dict(enabled=True))
    write_yaml(
        directory / "channels.yaml",
        dict(
            channels=[dict(channel_id="demo", adapter="webhook", webhook_env="SAMPLE")]
        ),
    )
    write_yaml(
        directory / "routes.yaml",
        dict(routes=[dict(source="market_watch", channel_ids=["demo"])]),
    )
    assert (
        check_data(settings, now)["pipelines"]["cn"]["report"]["state"]
        == "waiting_data"
    )
    for n in ("one", "two"):
        store.record_run_start(
            n,
            pipeline["dataset_key"],
            pipeline_id="cn",
            source_id="csi",
            target_date="2026-12-02",
            trigger="scheduled",
        )
        store.record_run_success(
            n, publication["revision"], finished_at=now.isoformat()
        )
        result = check_data(settings, now)
        assert result["state"] == "healthy", result["pipelines"]
        report = result["pipelines"]["cn"]["report"]
        assert report["revision"] == publication["revision"]
        assert report["published_at"] == now.isoformat() and report["generated_at"]
        (root / "data.json").unlink()
    with NotificationStore(settings.storage_root / "notifications.db").connect(
        readonly=True
    ) as db:
        (row,) = db.execute("SELECT * FROM events")
        event = event_from_row(dict(row))
        assert event.dedupe_key == "market:cn_equity:2026-12-02:close"
        assert event.payload.metadata["session_date"] == "2026-12-02"
        assert render_pages(event)[0]["msg_type"] == "interactive"
