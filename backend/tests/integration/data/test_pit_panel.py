"""对真实正式发布的样本执行未来变异不变性与可知时间屏障验收。"""

import pandas as pd
import pytest
from support.data_fixtures import make_panel, panel_request

from qrs.config import Settings
from qrs.data.assets.demo import demo_fixture
from qrs.data.research.pit_panel import PITDataPanel


def test_panel_views_are_aligned_and_lineage_complete(demo_settings):
    """各表使用同一日期主体键，财报披露之前没有未来指标值。"""
    panel = make_panel(demo_settings, end_exclusive="2023-02-10")
    assert panel.prices.index.names == ["date", "symbol"]
    assert len(panel.lineage()) == 5
    financial = panel.fundamentals()
    assert not financial.empty
    assert (
        financial.dropna(subset=["net_income"]).index.get_level_values("date").min()
        >= "2023-01-30"
    )
    assert set(financial) == {"revenue", "net_income", "assets", "equity", "shares"}
    assert not panel.industry.empty and not panel.benchmark.empty
    assert panel.universe_mask.shape[1] == 16
    early = make_panel(
        demo_settings,
        start="2024-01-04",
        end_exclusive="2024-01-05",
        decision_at=pd.Timestamp("2024-01-04T20:59:00Z").to_pydatetime(),
    )
    assert early.prices.empty


def test_future_mutation_does_not_change_any_past_output(
    demo_settings, tmp_path, monkeypatch
):
    """改变未来价格、延后未来披露并修改未来行业，t0 以前全部视图逐元素不变。"""
    t0 = "2024-01-10"
    cutoff = pd.Timestamp("2024-01-10T23:59:59Z")
    before = make_panel(demo_settings, start="2024-01-02", end_exclusive="2024-02-01")
    tables, members, metadata = demo_fixture.synthetic_tables()
    for frame in tables.values():
        if "close" in frame:
            future = frame.date.gt(t0)
            for name in ["open", "high", "low", "close", "adjclose"]:
                frame.loc[future, name] *= 7
        elif "metric" in frame:
            future = frame.available_at.gt(cutoff)
            frame.loc[future, "value"] *= 100
            for name in ["timestamp", "available_at", "reported_at"]:
                frame.loc[future, name] += pd.Timedelta(days=10)
        else:
            future = frame.available_at.gt(cutoff)
            frame.loc[future, "sic"] = "9999"
    monkeypatch.setattr(
        demo_fixture, "synthetic_tables", lambda: (tables, members, metadata)
    )
    settings = Settings(tmp_path, tmp_path / "storage")
    changed = demo_fixture.seed_demo(settings)
    after = PITDataPanel(
        settings, panel_request(changed, start="2024-01-02", end_exclusive="2024-02-01")
    )
    for name in ["prices", "industry", "benchmark", "universe_mask"]:
        left, right = getattr(before, name), getattr(after, name)
        if name == "universe_mask":
            left, right = left.loc[:t0], right.loc[:t0]
        else:
            left, right = (
                left.loc[pd.IndexSlice[:t0, :], :],
                right.loc[pd.IndexSlice[:t0, :], :],
            )
        pd.testing.assert_frame_equal(left, right, check_exact=True)
    pd.testing.assert_frame_equal(
        before.fundamentals().loc[pd.IndexSlice[:t0, :], :],
        after.fundamentals().loc[pd.IndexSlice[:t0, :], :],
        check_exact=True,
    )
    pd.testing.assert_frame_equal(
        before.delisting_returns, after.delisting_returns, check_exact=True
    )
    assert not before.prices.loc[pd.IndexSlice["2024-01-11":, :], "close"].equals(
        after.prices.loc[pd.IndexSlice["2024-01-11":, :], "close"]
    )


def test_floating_revision_or_naive_clock_is_rejected(demo_settings):
    """禁止 latest 和无时区时间进入冻结请求。"""
    _, metadata = demo_settings
    with pytest.raises(ValueError):
        panel_request(metadata, price_feed="demo.us_equity.1d.raw@latest")
    with pytest.raises(ValueError):
        panel_request(metadata, decision_at=pd.Timestamp("2024-01-04").to_pydatetime())


def test_panel_membership_cannot_see_late_discovered_intervals(demo_settings):
    """面板把每个交易日的实际决策时刻传给成员屏障，三月盘后公告当日仍不可见。"""
    from qrs.data.universe.pit import (
        build_pit_universe_from_table,
        load_universe,
    )

    settings, metadata = demo_settings
    universe = load_universe(settings, *metadata["universe"].split("@"))
    members = universe.members.copy()
    members["available_at"] = "2024-03-01T22:00:00Z"
    _, manifest = build_pit_universe_from_table(settings, "late-panel", members)
    request = panel_request(
        metadata,
        universe=f"late-panel@{manifest['revision']}",
        start="2024-02-28",
        end_exclusive="2024-03-05",
    )
    panel = PITDataPanel(settings, request)
    assert not panel.universe_mask.loc[:"2024-03-01"].to_numpy().any()
    assert panel.universe_mask.loc["2024-03-04"].to_numpy().all()
    assert panel.research_assumptions()["universe_availability_mode"] == "recorded"


def test_china_margin_has_no_stale_carry_or_future_revisions():
    """周一披露上周五数据，空值、移出、未纳入和事后更正各自保留语义。"""
    from qrs.data.research.margin import financing_history

    def row(symbol, day, value, available):
        """生成可按决策时刻追溯的单次余额发布。"""
        return dict(
            symbol=symbol,
            timestamp=pd.Timestamp(day, tz="Asia/Shanghai"),
            source_business_date=day,
            financing_balance=value,
            available_at=pd.Timestamp(available),
        )

    table = pd.DataFrame(
        [
            row("A", "2026-12-17", 80, "2026-12-18T00:00Z"),
            row("A", "2026-12-18", 0, "2026-12-21T00:00Z"),
            row("A", "2026-12-18", 15, "2026-12-21T08:00Z"),
            row("B", "2026-12-18", 10, "2026-12-21T00:00Z"),
            row("C", "2026-12-17", 23, "2026-12-18T00:00Z"),
            row("E", "2026-12-18", 99, "2026-12-22T00:00Z"),
        ]
    )

    def read(hour):
        """从同一历史表在更正前后各独立选取一对报告。"""
        return financing_history(
            table, {"2026-12-21": pd.Timestamp(f"2026-12-21T{hour}:00Z")}, list("ABCDE")
        ).droplevel("date")

    before = read("07")
    assert (
        before.loc["A", "financing_balance"] == 0
        and before.loc["A", "financing_change"] == -80
    )
    assert before.loc["B", "financing_balance"] == 10 and pd.isna(
        before.loc["B", "financing_change"]
    )
    assert before.loc[["C", "D", "E"], "financing_balance"].isna().all()
    assert read("08").loc["A", "financing_change"] == -65
    pd.testing.assert_frame_equal(before, read("07"))
    with pytest.raises(ValueError, match="业务日"):
        financing_history(
            table.assign(source_business_date="2026-12-16"),
            {"2026-12-21": pd.Timestamp("2026-12-21T07:00Z")},
            ["A"],
        )


def test_china_research_year_end_uses_bounded_buffer():
    """请求日期在证据内时，额外缓冲不应强制跨入未知年份。"""
    from qrs.data.research.input import research_calendar

    assert research_calendar("XSHG", "2026-12-18", "2026-12-26").is_session(
        "2026-12-25"
    )


def test_china_opening_labels_exclude_suspended_marks_and_unknown_gaps():
    """停牌估值可查，成交价为空，复牌缺日与停牌仍有成交均阻断。"""
    from types import SimpleNamespace

    from qrs.data.research.frames import _china_session_prices, _session_membership

    index = pd.Index(["2026-12-21", "2026-12-22", "2026-12-23"], name="date")
    panel = SimpleNamespace(
        universe_mask=pd.DataFrame({"A": [True, False, True]}, index=index),
        comparison_mask=pd.DataFrame({"A": [True, True, True]}, index=index),
    )
    frame = pd.DataFrame(
        10.0,
        index=panel.universe_mask.stack().index,
        columns=["open", "high", "low", "close", "raw_close"],
    )
    frame["raw_volume"] = [100, 0, 200]
    _session_membership(panel, frame)
    _china_session_prices(frame)
    assert frame.open.isna().tolist() == [False, True, False]
    assert frame.suspended.tolist() == [False, True, False]
    assert frame.raw_close.tolist() == [10, 10, 10]
    with pytest.raises(ValueError, match="停牌状态"):
        _china_session_prices(frame.assign(raw_volume=100))
    with pytest.raises(ValueError, match="有效行情"):
        _china_session_prices(frame.assign(open=[10, None, None]))


def test_suspended_member_same_day_and_full_window(tmp_path):
    """从正式发布读回同日切片、全程停牌与无停牌证据的零量日。"""
    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feeds import get_feed
    from qrs.data.instruments.calendar import calendar_for_range
    from qrs.data.research.frames import panel_frames
    from qrs.data.research.pit_panel import PITPanelRequest
    from qrs.data.universe.pit import build_pit_universe_from_table
    from qrs.io import write_json

    settings = Settings(tmp_path, tmp_path / "storage", tmp_path)
    settings.ensure_directories()
    feed = get_feed("demo.us_equity.1d.raw", settings).model_copy(
        update=dict(
            feed_id="synthetic.cn_equity.1d.raw",
            provider="synthetic",
            topic="cn_equity",
            calendar="XSHG",
            currency="CNY",
            timezone="Asia/Shanghai",
        )
    )
    write_json(
        settings.config_root / f"data/feeds/{feed.feed_id}.json",
        feed.model_dump(mode="json"),
    )
    start, day, after, end = "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"
    cal = calendar_for_range("XSHG", start, end)
    records = []
    for code in ("A.SSE", "B.SSE", "C.SSE"):
        for session in (start, day, after):
            halted = code == "C.SSE" or (code == "B.SSE" and session == day)
            records.append(
                dict(
                    symbol=code,
                    date=session,
                    timestamp=cal.session_open(session),
                    available_at=cal.session_close(session),
                    open=20.24,
                    high=20.24,
                    low=20.24,
                    close=20.24,
                    adjclose=20.24,
                    volume=0.0 if halted else 100.0,
                )
            )
    result = merge_feed(
        settings,
        feed.feed_id,
        pd.DataFrame(records),
        feed.contract(),
        eligibility="research",
        source_refs=[dict(synthetic=True)],
    )
    rows = [
        dict(
            symbol=symbol,
            entity_id=symbol,
            effective_from=first,
            effective_to=last,
            status=status,
            source_revision="sample",
            delisted_at=None,
            delisting_return=None,
            available_at="2026-12-18T07:00Z",
        )
        for symbol, first, last, status in [
            ("A.SSE", start, None, "active"),
            ("B.SSE", start, day, "active"),
            ("B.SSE", day, after, "suspended"),
            ("B.SSE", after, None, "active"),
            ("C.SSE", start, None, "suspended"),
        ]
    ]

    def read(first, last, states):
        """只替换读取窗口或登记的状态，行情始终使用同一冻结版本。"""
        _, meta = build_pit_universe_from_table(
            settings, "suspension", pd.DataFrame(states)
        )
        request = PITPanelRequest(
            price_feed=feed.feed_id + "@" + result["revision"],
            universe="suspension@" + meta["revision"],
            start=first,
            end_exclusive=last,
        )
        return panel_frames(PITDataPanel(settings, request))

    full = read(start, end, rows)
    one = read(day, after, rows)
    assert set(full) == set(one) == {"A.SSE", "B.SSE", "C.SSE"}
    for code in one:
        pd.testing.assert_frame_equal(
            one[code], full[code].iloc[[1]].reset_index(drop=True)
        )
        assert one[code].in_comparison.all() and one[code].raw_close.iloc[0] == 20.24
        assert bool(one[code].suspended.iloc[0]) == (code != "A.SSE")
        assert bool(one[code].open.isna().iloc[0]) == (code != "A.SSE")
    assert full["C.SSE"].suspended.all() and full["C.SSE"].close.isna().all()
    with pytest.raises(ValueError, match="有效行情"):
        read(day, after, [dict(r, status="active") for r in rows])
