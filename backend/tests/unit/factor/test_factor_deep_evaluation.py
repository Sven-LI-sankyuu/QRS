"""以独立手算核对退市标签、HAC推断、双边换手与费用盈亏平衡。"""

import numpy as np
import pandas as pd
import pytest

from qrs.factor.evaluation.diagnostics import (
    cost_diagnostics,
    newey_west_tstat,
    quantile_portfolio,
)
from qrs.factor.evaluation.statistics import FactorEvaluationConfig, _forward_returns


def test_delisting_compounds_last_close_and_preserves_missing_grid():
    """跨退市持有期收益等于最后收盘相对入场收益乘退市补偿。"""
    dates = pd.bdate_range("2025-01-02", periods=7)
    frames = {
        "SYN15": pd.DataFrame(
            {
                "date": dates[:4],
                "open": [90.0, 100.0, 110.0, 121.0],
                "close": [90.0, 100.0, 110.0, 121.0],
            }
        ),
        "SURVIVE": pd.DataFrame({"date": dates, "close": np.arange(7) + 100.0}),
    }
    config = FactorEvaluationConfig(horizons=[3], entry_lag=1)
    event = pd.DataFrame(
        {"symbol": ["SYN15"], "delisted_at": [dates[4]], "delisting_return": [-0.35]}
    )
    ordinary = _forward_returns(frames, config)
    labels = _forward_returns(frames, config, event)
    row = labels.loc[
        labels.date.eq(dates[0].date()) & labels.instrument_id.eq("SYN15")
    ].iloc[0]
    assert row.forward_return_3 == pytest.approx(121 / 100 * 0.65 - 1)
    assert row.delisting_injected_3
    compensated = _forward_returns(frames, config, event.assign(delisting_return=0.0))
    zero = compensated.loc[
        compensated.date.eq(dates[0].date()) & compensated.instrument_id.eq("SYN15")
    ].iloc[0]
    assert row.forward_return_3 - zero.forward_return_3 == pytest.approx(1.21 * -0.35)
    injected_panel = labels.pivot(
        index="date", columns="instrument_id", values="forward_return_3"
    )
    zero_panel = compensated.pivot(
        index="date", columns="instrument_id", values="forward_return_3"
    )
    scores = pd.DataFrame({"SURVIVE": -1.0, "SYN15": 1.0}, index=injected_panel.index)
    injected_port = quantile_portfolio(scores, injected_panel, 2)
    zero_port = quantile_portfolio(scores, zero_panel, 2)
    assert injected_port.long_short_return.iloc[0] - zero_port.long_short_return.iloc[
        0
    ] == pytest.approx(0.5 * 1.21 * -0.35)
    assert (
        ordinary.loc[
            ordinary.date.eq(dates[0].date()) & ordinary.instrument_id.eq("SYN15"),
            "forward_return_3",
        ]
        .isna()
        .all()
    )
    event["delisting_return"] = np.nan
    with pytest.raises(ValueError, match="补偿收益未知"):
        _forward_returns(frames, config, event)


def test_newey_west_matches_independent_bartlett_sum_and_ar_limit():
    """核对有限样本核权重，并验证自相关序列标准误接近理论长期方差。"""
    rng = np.random.default_rng(31)
    x = rng.normal(size=100)
    mean = x.mean()
    centered = x - mean
    meat = sum(value**2 for value in centered)
    for lag in range(1, 5):
        meat += (
            2
            * (1 - lag / 5)
            * sum(centered[i] * centered[i - lag] for i in range(lag, len(x)))
        )
    expected = mean / np.sqrt(meat / len(x) ** 2)
    assert newey_west_tstat(pd.Series(x), 4)[0] == pytest.approx(expected, abs=1e-12)
    values = np.zeros(50000)
    for i, noise in enumerate(rng.normal(size=len(values) - 1), 1):
        values[i] = 0.6 * values[i - 1] + noise
    values += 0.2
    tstat, pvalue = newey_west_tstat(pd.Series(values), 60)
    standard_error = values.mean() / tstat
    assert standard_error == pytest.approx(
        np.sqrt(1 / (1 - 0.6) ** 2 / len(values)), rel=0.10
    )
    assert 0 <= pvalue <= 1
    assert newey_west_tstat(pd.Series([1.0, 1.0, 1.0])) == (None, None)


def test_label_maturity_waits_for_late_entry_observation():
    """入场行情晚于退出行情才发布时，标签须等待更晚的真实可用时刻。"""
    dates = pd.bdate_range("2025-01-02", periods=4)
    clocks = pd.Series(pd.to_datetime(dates, utc=True) + pd.Timedelta(hours=21))
    clocks.iloc[1] = clocks.iloc[-1] + pd.Timedelta(days=1)
    frame = pd.DataFrame(
        {"date": dates, "close": [100.0, 101.0, 102.0, 103.0], "available_at": clocks}
    )
    labels = _forward_returns({"A": frame}, FactorEvaluationConfig(horizons=[1]))
    assert labels.iloc[0].label_available_at_1 == clocks.iloc[1]


def test_costs_include_both_legs_initial_and_terminal_and_exact_root():
    """两期完全换组时每条腿累计换手为4，盈亏平衡费率使净收益精确归零。"""
    scores = pd.DataFrame(
        [[1.0, 2.0, 3.0, 4.0], [4.0, 3.0, 2.0, 1.0]], columns=list("ABCD")
    )
    labels = pd.DataFrame(
        [[-0.02, -0.01, 0.01, 0.04], [0.05, 0.02, -0.01, -0.02]], columns=list("ABCD")
    )
    portfolio = quantile_portfolio(scores, labels, 2)
    result = cost_diagnostics(portfolio, 1, (0.0, 10.0))
    assert result["total_turnover"] == pytest.approx(4)
    assert result["long_turnover"] == pytest.approx(2)
    expected_gross = 0.5 * (0.025 + 0.015 + 0.035 + 0.015)
    assert result["cost_scenarios"][0]["total_net_return"] == pytest.approx(
        expected_gross
    )
    bps = result["breakeven_cost_bps"]
    at_root = cost_diagnostics(portfolio, 1, (bps,))
    assert abs(at_root["cost_scenarios"][0]["total_net_return"]) < 1e-9
    assert at_root["cost_scenarios"][0]["curve"][-1][
        "cumulative_net_return"
    ] == pytest.approx(0, abs=1e-9)
    missing = labels.copy()
    missing.iloc[0, 3] = np.nan
    altered = quantile_portfolio(scores, missing, 2)
    assert altered.iloc[0].long_members == portfolio.iloc[0].long_members
    assert np.isnan(altered.iloc[0].long_short_return)
