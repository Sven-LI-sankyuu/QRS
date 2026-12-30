"""验证 VN.py 回测的失败边界、成交时序和确定性黄金样本。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest
from vnpy.trader.constant import Direction, Offset

from qrs.analytics.performance import (
    analyze_performance,
    anchor_equity_curve,
    annualized_return_percent,
    annualized_sharpe_ratio,
    turnover_metrics,
)
from qrs.contracts import RunMode
from qrs.data.assets.contracts import DatasetRef
from qrs.data.instruments import standardize_us_equity_daily, us_equity_mapping
from qrs.experiment.backtest.contracts import BudgetError
from qrs.experiment.backtest.engines.vnpy import run_portfolio_backtest
from qrs.experiment.definition.contracts import (
    CostConfig,
    ExecutionConfig,
    PortfolioConfig,
    ResolvedRunConfig,
)


def test_turnover_metrics_use_previous_equity_as_denominator() -> None:
    """换手率必须使用前一日权益，并明确按买卖成交额双边统计。"""
    equity = pd.DataFrame(
        {"balance": [100.0, 110.0, 105.0], "turnover": [20.0, 11.0, 21.0]}
    )
    metrics = turnover_metrics(equity, capital=100.0, annualization_days=240)
    assert metrics["cumulative_turnover_ratio_percent"] == pytest.approx(
        20.0 + 11.0 + 21.0 / 110.0 * 100.0
    )
    assert metrics["average_daily_turnover_ratio_percent"] == pytest.approx(
        (20.0 + 11.0 + 21.0 / 110.0 * 100.0) / 3.0
    )
    assert metrics["annualized_turnover_ratio_percent"] == pytest.approx(
        (20.0 + 11.0 + 21.0 / 110.0 * 100.0) / 3.0 * 240.0
    )
    assert (
        metrics["turnover_ratio_convention"]
        == "gross_traded_notional_over_previous_equity"
    )


def test_equity_curve_uses_initial_capital_as_first_peak() -> None:
    """首日亏损必须进入逐日收益、最大回撤和公共绩效。"""
    equity = pd.DataFrame(
        {
            "date": [date(2026, 3, 3), date(2026, 3, 4)],
            "balance": [99_800.0, 99_900.0],
            "return": [0.0, np.log(99_900.0 / 99_800.0)],
            "highlevel": [99_800.0, 99_900.0],
            "drawdown": [0.0, 0.0],
            "ddpercent": [0.0, 0.0],
            "turnover": [20_000.0, 0.0],
        }
    )
    anchored = anchor_equity_curve(equity, 100_000.0)
    assert anchored["return"].iloc[0] == pytest.approx(np.log(0.998))
    assert anchored["highlevel"].tolist() == [100_000.0, 100_000.0]
    assert anchored["drawdown"].tolist() == [-200.0, -100.0]
    assert anchored["ddpercent"].tolist() == pytest.approx([-0.2, -0.1])

    benchmark_frame = pd.DataFrame(
        {
            "date": [date(2026, 3, 3), date(2026, 3, 4)],
            "source_symbol": ["SPY", "SPY"],
            "close": [500.0, 505.0],
        }
    )
    performance = analyze_performance(
        {
            "capital": 100_000.0,
            "annual_return": 0.0,
            "max_drawdown": 0.0,
            "max_ddpercent": 0.0,
            "sharpe_ratio": 0.0,
            "total_commission": 0.0,
            "total_slippage": 0.0,
        },
        equity,
        pd.DataFrame(
            columns=[
                "trade_id",
                "datetime",
                "vt_symbol",
                "direction",
                "price",
                "volume",
            ]
        ),
        benchmark_frame,
        annualization_days=252,
        annual_risk_free_rate=0.0,
    )
    assert performance.metrics["max_drawdown"] == -200.0
    assert performance.metrics["max_ddpercent"] == pytest.approx(-0.2)
    assert performance.metrics["annual_return"] < 0
    assert equity["return"].iloc[0] == pytest.approx(np.log(0.998))
    assert performance.benchmark["strategy_return"].tolist() == pytest.approx(
        [-0.002, -0.001]
    )


def test_sharpe_uses_annual_risk_free_rate() -> None:
    """年化 2% 无风险收益率必须按交易日转换并降低夏普比率。"""
    returns = pd.Series([0.0, 0.01, -0.004, 0.006, 0.002])
    zero_rate = annualized_sharpe_ratio(returns, 0.0, 240)
    two_percent = annualized_sharpe_ratio(returns, 0.02, 240)
    assert two_percent < zero_rate
    daily_risk_free = float(np.log1p(0.02) / 240)
    expected = (returns.mean() - daily_risk_free) / returns.std(ddof=1) * 240**0.5
    assert two_percent == pytest.approx(expected)


def test_annualized_return_uses_configured_market_calendar() -> None:
    """相同日收益在美股和全年交易市场必须得到不同年化收益率。"""
    returns = pd.Series([0.0, 0.01, -0.004, 0.006, 0.002])
    us_equity = annualized_return_percent(returns, 252)
    crypto = annualized_return_percent(returns, 365)
    assert us_equity == pytest.approx(np.expm1(returns.mean() * 252) * 100)
    assert crypto == pytest.approx(np.expm1(returns.mean() * 365) * 100)
    assert crypto > us_equity


def _frame(symbol: str, closes: list[float]) -> pd.DataFrame:
    """构造含显式开盘跳空的标准日线。"""
    dates = pd.bdate_range("2025-01-02", periods=len(closes) + 1)
    dates = dates[dates != pd.Timestamp("2025-01-09")][: len(closes)]
    raw = pd.DataFrame(
        {
            "date": dates,
            "open": closes,
            "high": [value + 1 for value in closes],
            "low": [value - 1 for value in closes],
            "close": closes,
            "adjclose": closes,
            "volume": [10_000.0] * len(closes),
            "dividends": [0.0] * len(closes),
            "split_numerator": [1.0] * len(closes),
            "split_denominator": [1.0] * len(closes),
        }
    )
    return standardize_us_equity_daily(
        raw, us_equity_mapping("yahoo_finance", symbol), "fixture", "v1"
    )


def _config(
    strategy_id: str,
    parameters: dict[str, int | float | str | bool],
    symbols: list[str],
    capital: float = 100_000,
) -> ResolvedRunConfig:
    """建立不依赖磁盘 Dataset 的完整回测配置。"""
    return ResolvedRunConfig(
        experiment_id="exp-fixture",
        strategy_id=strategy_id,
        mode=RunMode.BACKTEST,
        code_revision="fixture",
        data=DatasetRef(
            source_id="yahoo_finance",
            dataset_id="fixture",
            revision="v1",
            symbols=symbols,
            start=date(2025, 1, 2),
            end_exclusive=date(2025, 2, 1),
        ),
        strategy_parameters=parameters,
        portfolio=PortfolioConfig(capital=capital, gross_exposure=0.8),
        cost=CostConfig(commission_rate=0.0, slippage=0.0),
        execution=ExecutionConfig(),
    )


def test_no_trade_keeps_complete_cash_ledger() -> None:
    """观察窗口未成熟时允许真实无交易，并保存完整现金账户序列。"""
    config = _config(
        "moving_average_trend",
        {
            "capital": 100_000.0,
            "gross_exposure": 0.8,
            "window": 20,
            "rebalance_interval": 1,
            "price_add": 1_000.0,
        },
        ["AAA"],
    )
    result = run_portfolio_backtest(
        config, {"AAA": _frame("AAA", [100, 101, 102, 103])}
    )
    assert result.trades.empty
    assert result.orders.empty
    assert result.metrics["total_trade_count"] == 0
    assert result.equity["balance"].tolist() == pytest.approx([100_000.0] * 3)
    assert result.equity["cash"].tolist() == pytest.approx([100_000.0] * 3)


def test_insufficient_capital_fails_before_order() -> None:
    """单品种预算不足一股时必须明确失败。"""
    config = _config(
        "equal_weight_buy_hold",
        {"capital": 50.0, "gross_exposure": 0.8, "price_add": 1_000.0},
        ["AAA"],
        capital=50,
    )
    with pytest.raises(RuntimeError, match="策略执行失败"):
        run_portfolio_backtest(config, {"AAA": _frame("AAA", [100, 101, 102])})


def test_missing_bar_slice_fails_explicitly() -> None:
    """任一调仓切片缺少组合标的时必须停止回测。"""
    second = _frame("BBB", [100.0] * 4).drop(index=1).reset_index(drop=True)
    first = _frame("AAA", [100.0] * 4)
    config = _config(
        "equal_weight_buy_hold",
        {"capital": 100_000.0, "gross_exposure": 0.8, "price_add": 1_000.0},
        ["AAA", "BBB"],
    )
    with pytest.raises(RuntimeError, match="策略执行失败"):
        run_portfolio_backtest(
            config,
            {"AAA": first, "BBB": second},
        )


def test_extreme_gap_without_financing_is_rejected() -> None:
    """下一开盘跳空超过现金预算时，未授权融资合同必须拒绝完成。"""
    config = _config(
        "equal_weight_buy_hold",
        {"capital": 100_000.0, "gross_exposure": 0.8, "price_add": 1_000.0},
        ["AAA"],
    )
    prices = [100.0, 100.0, 150.0, 160.0]
    frame = _frame("AAA", prices)
    with pytest.raises(BudgetError, match="未授权负现金 -20000.00") as caught:
        run_portfolio_backtest(config, {"AAA": frame})

    assert caught.value.diagnostic["first_negative_date"] == "2025-01-06"
    assert caught.value.diagnostic["minimum_cash"] == -20000
    assert "跳空" not in str(caught.value)


def test_fixed_budget_after_loss_stays_under_limit_price():
    """亏损后按初始本金再入场，买价低于限价仍越过日终现金边界。"""
    from qrs.experiment.backtest.engines.vnpy.strategies.dual_moving_average import (
        DualMovingAverageParameters,
    )

    parameters = DualMovingAverageParameters(
        capital=10000,
        gross_exposure=0.8,
        fast_window=2,
        slow_window=3,
        price_add=1,
        rebalance_mode="signal_change",
    )
    config = _config("dual_moving_average", parameters.model_dump(), ["AAA"], 10000)
    frames = {"AAA": _frame("AAA", [98, 99, 100, 100, 101, 101, 70, 70, 70, 71, 71])}
    with pytest.raises(BudgetError, match="未授权负现金") as caught:
        run_portfolio_backtest(config, frames)
    assert caught.value.diagnostic == dict(
        reason="unauthorized_negative_cash",
        first_negative_date="2025-01-17",
        first_negative_cash=-352,
        minimum_cash=-352,
        minimum_cash_date="2025-01-17",
        sizing_basis="initial_capital",
        initial_capital=10000,
        allow_financing=False,
        financing_limit=0,
        gap_budget_policy="reject",
    )
    assert "跳空" not in str(caught.value)
    funded = config.model_copy(
        update={
            "portfolio": PortfolioConfig(
                capital=10000,
                gross_exposure=0.8,
                allow_financing=True,
                financing_limit=400,
            )
        }
    )
    result = run_portfolio_backtest(funded, frames)
    assert result.equity.cash.iloc[-2:].tolist() == [7600, -352]
    assert result.trades.volume.tolist() == [80, 80, 112]
    assert result.trades.price.iloc[-1] == 71 < result.orders.price.iloc[-1] == 72


def test_explicit_financing_allows_gap_and_preserves_golden_ledger() -> None:
    """显式融资限额覆盖跳空缺口时保存负现金和可核对账户事实。"""
    config = _config(
        "equal_weight_buy_hold",
        {"capital": 100_000.0, "gross_exposure": 0.8, "price_add": 1_000.0},
        ["AAA"],
    ).model_copy(
        update={
            "portfolio": PortfolioConfig(
                capital=100_000,
                gross_exposure=0.8,
                allow_financing=True,
                financing_limit=25_000,
            )
        }
    )
    prices = [100.0, 100.0, 150.0, 160.0]
    frame = _frame("AAA", prices)
    result = run_portfolio_backtest(config, {"AAA": frame})
    economic_columns = [
        "trade_id",
        "order_id",
        "datetime",
        "vt_symbol",
        "direction",
        "offset",
        "price",
        "volume",
    ]
    assert result.trades[economic_columns].to_dict(orient="records") == [
        {
            "trade_id": "BACKTESTING.1",
            "order_id": "BACKTESTING.1",
            "datetime": frame.iloc[2]["datetime"],
            "vt_symbol": "AAA.SMART",
            "direction": Direction.LONG.value,
            "offset": Offset.OPEN.value,
            "price": 150.0,
            "volume": 800.0,
        }
    ]
    decision_id = result.trades.iloc[0]["decision_id"]
    assert decision_id in set(
        result.extra_artifacts["decisions.parquet"]["decision_id"]
    )
    assert result.trades.iloc[0]["processing_reason"] is None
    assert result.signals[["vt_symbol", "signal", "value"]].to_dict(
        orient="records"
    ) == [{"vt_symbol": "AAA.SMART", "signal": "equal_weight_target", "value": 800}]
    assert result.weights[["target_weight", "target_position"]].to_dict(
        orient="records"
    ) == [{"target_weight": 0.8, "target_position": 800}]
    ledger_total = result.equity["cash"] + result.equity["market_value"]
    assert ledger_total.tolist() == pytest.approx(result.equity["balance"].tolist())
    assert result.equity.iloc[2]["cash"] == pytest.approx(-20_000)
    assert result.equity.iloc[-1]["balance"] == pytest.approx(108_000)


def test_mt5_uses_observed_positions_and_liquidation_side_for_account_weights():
    """多票据实际敞口按买卖侧报价累加，空仓日持仓归零。"""
    from qrs.experiment.backtest.engines.mt5.to_bundle import observed_allocations

    header = (
        b"time,symbol,currency,contract_size,balance,equity,"
        b"position_id,signed_lots,bid,ask"
    )
    raw = (
        header
        + b"""
2024.01.02 16:59:59,DEMO,USD,10,1000,1000,1,2,10,11
2024.01.02 16:59:59,DEMO,USD,10,1000,1000,2,-1,10,11
2024.01.03 16:59:59,DEMO,USD,10,1000,1000,0,0,10,11
"""
    )
    facts = observed_allocations(
        raw,
        [
            {"date": day, "balance": 1000, "turnover_ratio_percent": None}
            for day in ("2024-01-02", "2024-01-03")
        ],
    )
    assert [row["actual_weight"] for row in facts["positions"]] == [0.2, -0.11]
    assert [day["weights"][0]["weight"] for day in facts["observed_allocations"]] == [
        0.09,
        0,
    ]
    assert [point["value"] for point in facts["position_series"][0]["points"]] == [1, 0]


def test_dual_average_rebalance_and_zero_trades(monkeypatch):
    """固定窗口和整股限价，区分持续入选、现金、挂单与预算失败。"""
    from qrs.data.instruments import calendar
    from qrs.experiment.backtest.engines.vnpy.strategies.dual_moving_average import (
        DualMovingAverageParameters,
    )
    from qrs.experiment.runs.service import _trade_diagnostic

    def unexpected(*args):
        """原生日线已提供日历，逐日重建应当失败。"""
        pytest.fail(str(args))

    monkeypatch.setattr(calendar, "calendar_from", unexpected)
    strategy = "dual_moving_average"

    def run(closes, capital=10000, **options):
        """通过同一参数模型和原生引擎重放。"""
        params = DualMovingAverageParameters(
            capital=capital,
            gross_exposure=0.8,
            fast_window=2,
            slow_window=3,
            price_add=options.pop("price_add", 10),
            **options,
        )
        return run_portfolio_backtest(
            _config(strategy, params.model_dump(), ["AAA"], capital),
            {"AAA": _frame("AAA", closes)},
        )

    rising = [100, 102, 104, 106, 108, 110, 112, 114]
    daily = run(rising)
    changed = run(rising, rebalance_mode="signal_change")
    assert len(daily.orders) > len(changed.orders) == 1
    assert len(daily.trades) > len(changed.trades) == 1
    assert len(daily.signals) > len(changed.signals) == 1
    assert daily.weights.target_weight.unique().tolist() == [0.8]
    # 权重变化表只记入选，实际重算的整股目标和成交另查。
    assert daily.signals.value.tolist() == [76, 75, 74, 72, 71, 70]
    assert daily.trades.volume.tolist() == [76, 1, 1, 2, 1]
    assert daily.trades.direction.tolist() == [
        Direction.LONG.value,
        Direction.SHORT.value,
        Direction.SHORT.value,
        Direction.SHORT.value,
        Direction.SHORT.value,
    ]
    assert daily.equity.balance.iloc[-1] != changed.equity.balance.iloc[-1]
    assert _trade_diagnostic(run(rising[::-1]), strategy)["reason"] == "no_signal"
    pending = run(rising, price_add=0, rebalance_mode="signal_change")
    assert _trade_diagnostic(pending, strategy) == {
        "reason": "orders_unfilled",
        "order_count": 1,
    }
    assert _trade_diagnostic(run(rising[:3]), strategy)["reason"] == "orders_unfilled"
    assert (
        _trade_diagnostic(run(rising[:3], first_offset=1), strategy)["reason"]
        == "unknown"
    )
    with pytest.raises(BudgetError) as failure:
        run(rising, capital=100)
    diagnostic = failure.value.diagnostic
    assert diagnostic["reason"] == "insufficient_budget"
    assert diagnostic["unit"] == 1
    assert diagnostic["targets"][0]["budget"] == 80
    assert diagnostic["targets"][0]["reference_price"] > 100
    with pytest.raises(ValueError, match="rebalance_interval"):
        run(rising, rebalance_mode="signal_change", rebalance_interval=2)
