"""用独立列出的交易日、价格和目标检查组合时钟与恢复。"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

pytest.importorskip("vnpy_portfoliostrategy")
from qrs.experiment.backtest.engines.vnpy.strategies.dual_moving_average import (
    DualMovingAverageStrategy,
)
from qrs.experiment.backtest.engines.vnpy.strategies.equal_strategy_combination import (
    EqualStrategyCombinationStrategy,
)
from qrs.experiment.backtest.engines.vnpy.strategies.time_series_momentum import (
    TimeSeriesMomentumStrategy,
)
from qrs.strategy.composition.daily import DailyRule


def replay(cls, **settings):
    """首根只初始化。周末与休市均不构造回调。"""

    def start():
        """只截获最终调用，不自行判断调仓。"""
        strategy = cls(None, "test", ["A"], dict(gross_exposure=1, **settings))
        strategy.apply_weights = lambda bars, weights, *_: rows.append(
            (bars["A"].datetime.day, weights["A"])
        )
        return strategy

    rows = []
    strategy = start()
    for i, (day, price) in enumerate(
        zip([16, 17, 21, 22, 23, 24, 27], [1, 2, 3, 4, 2, 1, 3], strict=True)
    ):
        if i == 4:
            state = json.loads(json.dumps(strategy.component_state))
            strategy = start()
            strategy.component_state = state
        strategy.trading = i > 0
        strategy.on_bars(
            {
                "A": SimpleNamespace(
                    datetime=datetime(2025, 1, day, tzinfo=UTC), close_price=price
                )
            }
        )
    return rows


def test_first_complete_window_and_hold():
    """第三根首次有效，两个组件分别每二和三根更新，零预算不能触发。"""
    momentum = [(21, 1), (23, 0), (27, 1)]
    trend = [(21, 1), (24, 0)]
    assert (
        replay(TimeSeriesMomentumStrategy, lookback=2, rebalance_interval=2) == momentum
    )
    assert (
        replay(
            DualMovingAverageStrategy,
            fast_window=2,
            slow_window=3,
            rebalance_interval=3,
        )
        == trend
    )
    params = dict(
        momentum_lookback=2,
        fast_window=2,
        slow_window=3,
        momentum_rebalance_interval=2,
        trend_rebalance_interval=3,
    )
    for share, expected in [
        (1, momentum),
        (0, trend),
        (0.5, [(21, 1), (23, 0.5), (24, 0), (27, 0.5)]),
    ]:
        assert (
            replay(
                EqualStrategyCombinationStrategy,
                **params,
                momentum_budget=share,
                trend_budget=1 - share,
            )
            == expected
        )


def test_replacement_and_feedback():
    """用反方向目标替换趋势，重叠时先抵消，尚未就绪的预算留现金。"""

    class Alternative(EqualStrategyCombinationStrategy):
        """冻结不同的第二条规则。"""

        def component_rules(self):
            """反向目标第四根才有效。"""
            return {
                "up": DailyRule("up", 3, 2, 0.5, lambda x: dict(A=1)),
                "down": DailyRule("down", 4, 3, 0.5, lambda x: dict(A=-1)),
            }

    assert replay(Alternative) == [(21, 0.5), (22, 0), (23, 0), (27, 0)]
    with pytest.raises(ValueError, match="成交"):
        DailyRule("orders", 2, 1, 1, lambda x: dict(A=1), requires_fills=True)
    strategy = Alternative(None, "test", ["A"], {})
    before = strategy.component_state
    with pytest.raises(ValueError, match="行情"):
        strategy.on_bars({})
    with pytest.raises(ValueError, match="行情"):
        strategy.on_bars(
            {"A": SimpleNamespace(datetime=datetime.now(UTC), close_price=float("nan"))}
        )
    assert before == strategy.component_state


def test_rank_first_offset_and_capacity():
    """三日窗口加一根锚点，原值和分数并列时按代码选入，固定名额不足时失败。"""
    from qrs.strategy.composition.factor_rank import FactorRankRule
    from qrs.strategy.implementations.multi_factor_rank import MultiFactorRankParameters

    def run(symbols):
        """按逆代码顺序输入相同收盘，验证顺序独立性。"""
        rule = FactorRankRule(
            MultiFactorRankParameters(
                capital=1000,
                gross_exposure=0.4,
                momentum_window=3,
                volatility_window=3,
                include_trend=False,
                first_offset=1,
                top_n=4,
                rebalance_interval=2,
            )
        )
        for i, price in enumerate([9, 10, 11, 12, 13], 1):
            result = rule.consume(
                dict.fromkeys(symbols, price), datetime(2025, 1, i, tzinfo=UTC)
            )
            if i < 5:
                assert result is None
        return result

    weights, diagnostics = run("EDCBA")
    assert json.loads(diagnostics["selected_json"]) == list("ABCD")
    assert weights == dict(A=0.1, B=0.1, C=0.1, D=0.1, E=0)
    with pytest.raises(ValueError, match="指定选入数量"):
        run("CBA")
