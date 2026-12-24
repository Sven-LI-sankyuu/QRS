"""用固定指数行情核对宽度发布、更正、次日追加与撤权后的看盘热缓存。"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pandas as pd
from integration.data.test_cn_on_demand import Session

from qrs.config import Settings
from qrs.data.assets.feed_merge import merge_feed
from qrs.data.assets.feeds import get_feed
from qrs.data.assets.market_watch import MARKETS, WatchMarket
from qrs.data.pipelines import display_feeds as display
from qrs.data.query import market_watch as watch
from qrs.data.query.market_breadth import market_breadth
from qrs.data.sources.cn.tencent import breadth
from qrs.io import sha256_file, write_json, write_yaml


def test_warm_report_binds_exact_breadth_batch_and_current_permission(
    tmp_path, monkeypatch
):
    """直接读取与看盘始终一致，次日数据不改昨日报告，同批修订和撤权立即生效。"""
    s = Settings(tmp_path, tmp_path / "storage", tmp_path)
    s.ensure_directories()
    observed = datetime(2026, 12, 1, 8, tzinfo=UTC)

    class Clock(datetime):
        """让供应商采集依次处于两天的确定盘后时刻。"""

        @classmethod
        def now(cls, tz=None):
            """返回测试当前时刻。"""
            return observed.astimezone(tz) if tz else observed.replace(tzinfo=None)

    session = Session("ok", s)
    monkeypatch.setattr(breadth, "datetime", Clock)
    monkeypatch.setattr(breadth, "build_http_session", lambda *args: session)
    spec = MARKETS[WatchMarket.CN]
    entry = dict(
        benchmark_id="A",
        name="index",
        upstream_symbol="A",
        instrument_name="A",
        relationship="index",
        market=spec.storage_key,
        currency=spec.currency,
        calendar=spec.calendar,
        quote_unit="点",
        price_precision=2,
    )
    manifest = dict(
        files=[entry],
        revision="synthetic",
        source_id="data_feed",
        upstream_source_id="eastmoney",
        created_at=observed.isoformat(),
    )
    write_json(tmp_path / "manifest.json", manifest)
    manifest["manifest_sha256"] = sha256_file(tmp_path / "manifest.json")
    frames = {
        "A": pd.DataFrame(
            dict(
                date=["2026-11-30", "2026-12-01"],
                close=[1.0, 2.0],
                adjclose=[1.0, 2.0],
                high=3.0,
                low=0.5,
                volume=2.0,
            )
        )
    }
    monkeypatch.setattr(
        display, "display_source", lambda *a, **kw: (tmp_path, manifest)
    )
    monkeypatch.setattr(display, "display_frames", lambda *a, **kw: frames)
    monkeypatch.setattr(
        watch,
        "load_benchmark_catalog",
        lambda *a: SimpleNamespace(benchmarks=[SimpleNamespace(**entry)]),
    )
    query = watch.MarketWatchQuery(s)
    monkeypatch.setattr(
        query, "_source", lambda: (tmp_path, manifest, ("same-prices",))
    )
    monkeypatch.setattr(query, "_available", lambda _: ("2026-12-01",))
    empty = query.snapshot("2026-12-01")
    assert market_breadth(s, "2026-12-01") is None
    assert "尚未覆盖" in empty.coverage[1] or "未覆盖" in empty.coverage[1]

    breadth.collect_snapshot(s, "2026-12-01")
    direct = market_breadth(s, "2026-12-01")
    first = query.snapshot("2026-12-01")
    assert direct["counts"]["up"] == 101 and "上涨 101" in first.coverage[1]
    assert first.report.report_id != empty.report.report_id
    assert first.report.source_refs[-1]["batch_id"] == direct["batch_id"]

    began = observed
    observed = datetime(2026, 12, 2, 8, tzinfo=UTC)
    breadth.collect_snapshot(s, "2026-12-02")
    assert market_breadth(s, "2026-12-01") == direct
    assert query.snapshot("2026-12-01").report.report_id == first.report.report_id

    corrected_records = [dict(item) for item in session.records]
    corrected_records[1]["zd"] = "-1"
    frame = breadth.normalize_snapshot(corrected_records, began, began)
    frame["available_at"] = began + pd.Timedelta(minutes=5)
    witness = dict(
        session_date="2026-12-01",
        collection_started_at=began.isoformat(),
        collection_finished_at=began.isoformat(),
        audit_fields=list(breadth.AUDIT_FIELDS),
        unique_records=len(frame),
        correction="synthetic full-batch correction",
    )
    path = s.storage_root / "corrected-audit.json"
    write_json(path, witness)
    result = merge_feed(
        s,
        breadth.FEED_ID,
        frame,
        get_feed(breadth.FEED_ID, s).contract(),
        source_refs=[
            dict(**witness, evidence_path=path.name, sha256=sha256_file(path))
        ],
        accept_historical_revision=True,
    )
    corrected = market_breadth(s, "2026-12-01")
    updated = query.snapshot("2026-12-01")
    assert result["changed_rows"] == 1
    assert corrected["counts"]["up"] == 100 and "上涨 100" in updated.coverage[1]
    assert corrected["audit_sha256"] == sha256_file(path)
    assert updated.report.report_id != first.report.report_id
    assert updated.report.source_refs[-1]["batch_id"] == corrected["batch_id"]

    write_yaml(
        s.config_root / "data/access.yaml",
        dict(feeds={breadth.FEED_ID: dict(read=False, derive=False)}),
    )
    assert market_breadth(s, "2026-12-01") is None
    revoked = query.snapshot("2026-12-01")
    assert revoked.report.report_id == empty.report.report_id
    assert "上涨 100" not in revoked.coverage[1]
