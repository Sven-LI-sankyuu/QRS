"""对真实正式发布的样本执行未来变异不变性与可知时间屏障验收。"""

import pandas as pd
import pytest
from _data_infra_fixtures import demo_settings as demo_settings
from _data_infra_fixtures import make_panel, panel_request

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
