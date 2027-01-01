"""只读核验本机已审计真实历史小切片，记录可见性与发行人身份的实际限制。

测试只在临时目录发布派生成员表；来源索引以 mode=ro 打开，原行情、财报和
审计清单保持原样。缺少真实来源时明确跳过，存在来源的内容错误继续失败。
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

import exchange_calendars as xcals
import pandas as pd
import pytest
from support.paths import BACKEND_ROOT

from qrs.config import Settings, get_settings
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import ReadonlyDataIndex
from qrs.data.assets.paths import resolve_dataset
from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest
from qrs.data.universe.pit import build_pit_universe_from_table, load_universe
from qrs.io import read_json, sha256_file


def _real_sources(registry):
    """选择三只真实证券及不少于三十交易日的行情与财报共同窗口。"""
    query = (
        "SELECT * FROM feed_revisions WHERE feed_id=? AND audit_state='passed' "
        "AND storage_kind='partitioned' AND eligibility='research' "
        "ORDER BY created_at DESC"
    )
    prices = registry._rows(query, ("yahoo.us_equity.1d.adj",))
    financials = registry._rows(query, ("sec.us_financial_facts",))
    for financial in financials:
        published = read_json(Path(financial["path"]) / "manifest.json")
        sources = [row for row in published["source_refs"] if row["source_id"] == "sec"]
        if len(sources) != 1:
            continue
        original = sources[0]
        original_path = resolve_dataset(
            registry.settings,
            original["source_id"],
            original["dataset_id"],
            original["revision"],
        )
        financial_manifest = read_json(original_path / "manifest.json")
        issuers = financial_manifest["request"]["query"]["issuers"]
        for price in prices:
            manifest = read_json(Path(price["path"]) / "manifest.json")
            symbols = manifest.get("symbols") or manifest.get("request", {}).get(
                "query", manifest.get("request", {})
            ).get("symbols", [])
            chosen = [
                row
                for row in issuers
                if row["instrument_id"].split(":", 1)[1] in symbols
            ][:3]
            if len(chosen) != 3:
                continue
            start = max(
                price["start"],
                financial["start"],
                *(row["valid_from"] for row in chosen),
            )
            end = min(
                price["end_exclusive"],
                financial["end_exclusive"],
                *(row["valid_to"] for row in chosen),
            )
            if start >= end:
                continue
            calendar = xcals.get_calendar(
                "XNYS",
                start=pd.Timestamp(start) - pd.Timedelta(days=7),
                end=pd.Timestamp(end) + pd.Timedelta(days=7),
            )
            dates = calendar.sessions_in_range(
                start, pd.Timestamp(end) - pd.Timedelta(days=1)
            )
            if len(dates) >= 30:
                dates = dates[-60:]
                return price, financial, financial_manifest, chosen, dates
    pytest.skip("缺少三只证券、至少三十交易日且审计通过的真实行情与财报共同切片")


def test_pit_panel_reads_real_slice_without_fabricating_knowledge(
    tmp_path, monkeypatch
):
    """核对真实价格、CIK、冻结血缘与可知过滤，当前映射不会被提升为历史已核验。"""
    real_storage = os.environ.get("QRS_TEST_REAL_STORAGE_ROOT")
    source_settings = (
        Settings(BACKEND_ROOT, Path(real_storage).expanduser().resolve())
        if real_storage
        else get_settings()
    )
    if not source_settings.registry_path.is_file():
        pytest.skip("干净环境未提供本机真实数据索引")
    source = ReadonlyDataIndex(source_settings)
    if not source._rows(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='feed_revisions'"
    ):
        pytest.skip("本机索引尚未登记真实标准源")
    price, financial, financial_manifest, issuers, dates = _real_sources(source)
    seals = {
        str(Path(row["path"]) / "manifest.json"): sha256_file(
            Path(row["path"]) / "manifest.json"
        )
        for row in (price, financial)
    }
    symbols = [row["instrument_id"].split(":", 1)[1] for row in issuers]
    start = dates[0].date().isoformat()
    end = (dates[-1] + pd.Timedelta(days=1)).date().isoformat()
    captured = financial_manifest.get("completed_at", financial_manifest["created_at"])
    members = pd.DataFrame(
        [
            dict(
                symbol=row["instrument_id"].split(":", 1)[1],
                entity_id=row["cik"],
                effective_from=row["valid_from"],
                effective_to=row["valid_to"],
                status="active",
                delisted_at=None,
                delisting_return=None,
                source_revision=financial["revision"],
                available_at=captured,
            )
            for row in issuers
        ]
    )
    # 来源索引、版本原件及授权必须来自同一工作区。只把本次生成的成员表隔离到测试目录。
    settings = source_settings
    monkeypatch.setattr(Settings, "universes_root", tmp_path / "universes")
    refs = [
        dict(
            feed_id=row["feed_id"],
            revision=row["revision"],
            manifest_sha256=row["manifest_sha256"],
        )
        for row in (price, financial)
    ]
    _, manifest = build_pit_universe_from_table(
        settings,
        "real-history-slice",
        members,
        source_refs=refs,
        revision_provenance={
            "identity_mapping_status": sorted(
                {row["mapping_status"] for row in issuers}
            ),
            "availability_basis": "actual_mapping_capture_time",
        },
    )
    request = PITPanelRequest(
        price_feed=f"{price['feed_id']}@{price['revision']}",
        financial_feed=f"{financial['feed_id']}@{financial['revision']}",
        universe=f"real-history-slice@{manifest['revision']}",
        start=start,
        end_exclusive=end,
    )
    with patch(
        "socket.socket.connect", side_effect=AssertionError("真实切片核验禁止网络")
    ):
        universe = load_universe(settings, "real-history-slice", manifest["revision"])
        # 固定三只股票核对价格。历史成员资格另用采集时刻检验，不把现有名单倒填到过去。
        panel = PITDataPanel(
            settings,
            PITPanelRequest(
                **request.model_dump(exclude={"universe", "symbols"}), symbols=symbols
            ),
        )
        if pd.Timestamp(captured) > max(panel.decisions.values()):
            with pytest.raises(ValueError, match="没有决策时可知的有效成员"):
                PITDataPanel(settings, request)
            visible = 0
        else:
            history = PITDataPanel(settings, request)
            assert history.lineage()["universe"] == request.universe
            visible = int(history.universe_mask.to_numpy().sum())
            assert visible > 0
        raw = read_feed_frame(
            source,
            price["feed_id"],
            price["revision"],
            symbols=symbols,
            start=start,
            end_exclusive=end,
        )
        assert len(raw) == len(dates) * 3
        local_dates = (
            pd.to_datetime(raw.timestamp, utc=True)
            .dt.tz_convert("America/New_York")
            .dt.strftime("%Y-%m-%d")
        )
        assert set(raw.symbol) == set(symbols)
        assert set(local_dates) == set(panel.decisions)
        assert not raw.assign(date=local_dates).duplicated(["symbol", "date"]).any()
        assert raw.close.gt(0).all() and raw.close.notna().all()
        available = pd.to_datetime(raw.available_at, utc=True)
        assert available.notna().all()
        expected = raw.loc[available.le(local_dates.map(panel.decisions))]
        assert len(panel.prices) == len(expected)
        if not expected.empty:
            actual = panel.prices.reset_index().sort_values(["symbol", "date"])
            pd.testing.assert_series_equal(
                actual.close.reset_index(drop=True),
                expected.assign(date=local_dates.loc[expected.index])
                .sort_values(["symbol", "date"])
                .close.reset_index(drop=True),
                check_names=False,
            )
        assert (
            universe.members.entity_id.tolist()
            == members.sort_values("symbol").entity_id.tolist()
        )
        assert universe.members.delisting_return.isna().all()
        assert panel.delisting_returns.empty
        assert panel.lineage()["price_feed"].endswith(price["revision"])
        assert panel.lineage()["financial_feed"].endswith(financial["revision"])
        if any(row["mapping_status"] != "historically_verified" for row in issuers):
            with pytest.raises(ValueError, match="历史已核验|当前样本映射不足"):
                panel.fundamentals()
            financial_mode = "current_sample_mapping_rejected"
        else:
            fundamentals = panel.fundamentals()
            assert not fundamentals.empty
            financial_mode = "historically_verified_mapping_read"
    assert all(sha256_file(Path(path)) == digest for path, digest in seals.items())
    evidence = dict(
        status="passed",
        start=start,
        end_exclusive=end,
        symbols=symbols,
        raw_price_rows=len(raw),
        visible_price_rows=len(panel.prices),
        first_price_available=available.min().isoformat(),
        last_decision=max(panel.decisions.values()).isoformat(),
        issuer_mapping_available=captured,
        checked_universe=request.universe,
        members_visible=visible,
        financial_identity_boundary=financial_mode,
        delisting_events=0,
        unknown_delisting_return_preserved=True,
        lineage=panel.lineage(),
        source_refs=refs,
        assumptions=panel.research_assumptions(),
    )
    (tmp_path / "real-slice-evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2)
    )
    print(json.dumps(evidence, ensure_ascii=False))
