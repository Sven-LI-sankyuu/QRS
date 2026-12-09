"""实现时间序列动量与双均线组件的等预算研究型组合。

两个组件只生成目标权重，由一个 VN.py Strategy 实例合成并下单，执行生命周期保持
单层；每次调仓同时记录组件目标和最终账户目标的贡献。
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.base import AuditedTargetStrategy
from qrs.strategy.decision_cores import (
    dual_moving_average_weights,
    time_series_momentum_weights,
)


class EqualStrategyCombinationParameters(BaseModel):
    """校验底层组件窗口、预算和调仓参数。"""

    model_config = ConfigDict(extra="forbid")
    capital: float = Field(
        gt=0,
        description=("账户初始资金，使用数据集声明的计价货币，由冻结的组合配置提供。"),
    )
    gross_exposure: float = Field(
        gt=0,
        le=1,
        description=(
            "目标总敞口与资金基数的比例，由冻结的组合配置提供；资金基数按"
            " portfolio.sizing_basis 选择初始资金"
            "或当前权益，实际持仓还受策略规则与整股成交约束。"
        ),
    )
    momentum_lookback: int = Field(
        default=60, ge=2, le=504, description="动量组件使用的交易日回看窗口。"
    )
    fast_window: int = Field(
        default=20, ge=2, le=252, description="快速移动平均使用的交易日窗口。"
    )
    slow_window: int = Field(
        default=100, ge=3, le=504, description="慢速移动平均使用的交易日窗口。"
    )
    momentum_budget: float = Field(
        default=0.5,
        ge=0,
        le=1,
        description=(
            "动量组件分配的目标资金预算比例，与趋势组件预算共同受总敞口约束。"
        ),
    )
    trend_budget: float = Field(
        default=0.5,
        ge=0,
        le=1,
        description=(
            "趋势组件分配的目标资金预算比例，与动量组件预算共同受总敞口约束。"
        ),
    )
    rebalance_interval: int = Field(
        default=5, ge=1, le=126, description="两次计划调仓之间的交易日数。"
    )
    momentum_rebalance_interval: int | None = Field(
        default=None,
        ge=1,
        le=126,
        description="动量组件独立调仓的交易日周期；缺省时沿用公共周期。",
    )
    trend_rebalance_interval: int | None = Field(
        default=None,
        ge=1,
        le=126,
        description="趋势组件独立调仓的交易日周期；缺省时沿用公共周期。",
    )
    price_add: float = Field(
        default=0.0,
        ge=0,
        description=(
            "下单限价相对当前价格的偏移，单位为报价货币；买单加偏移、卖单"
            "减偏移，成交价格仍由执行引擎确定。"
        ),
    )

    @model_validator(mode="after")
    def validate_combination(self) -> EqualStrategyCombinationParameters:
        """保证窗口和组件预算形成有效组合。"""
        if self.fast_window >= self.slow_window:
            raise ValueError("fast_window 必须小于 slow_window")
        if abs(self.momentum_budget + self.trend_budget - 1.0) > 1e-12:
            raise ValueError("组件预算总和必须等于 1")
        if self.momentum_rebalance_interval is None:
            self.momentum_rebalance_interval = self.rebalance_interval
        if self.trend_rebalance_interval is None:
            self.trend_rebalance_interval = self.rebalance_interval
        return self


class EqualStrategyCombinationStrategy(AuditedTargetStrategy):
    """等预算合成时间序列动量和双均线组件目标。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    momentum_lookback = 60
    fast_window = 20
    slow_window = 100
    momentum_budget = 0.5
    trend_budget = 0.5
    rebalance_interval = 5
    momentum_rebalance_interval = 5
    trend_rebalance_interval = 1
    price_add = 0.0
    parameters = [
        "capital",
        "gross_exposure",
        "momentum_lookback",
        "fast_window",
        "slow_window",
        "momentum_budget",
        "trend_budget",
        "rebalance_interval",
        "momentum_rebalance_interval",
        "trend_rebalance_interval",
        "price_add",
    ]

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """为两个组件建立独立历史、时钟和最近目标。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        window = max(int(self.momentum_lookback) + 1, int(self.slow_window))
        self.component_bar_count = 0
        self.component_closes: dict[str, deque[float]] = {
            symbol: deque(maxlen=window) for symbol in self.vt_symbols
        }
        self.momentum_component: dict[str, float] | None = None
        self.trend_component: dict[str, float] | None = None

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """独立计算两个组件目标并按冻结预算合成。"""
        if not self.trading:
            return
        missing = sorted(set(self.vt_symbols) - set(bars))
        if missing:
            raise RuntimeError(f"日线切片缺少标的: {missing}")
        self.component_bar_count += 1
        for symbol in self.vt_symbols:
            self.component_closes[symbol].append(bars[symbol].close_price)
        momentum_due = (
            all(
                len(values) >= int(self.momentum_lookback) + 1
                for values in self.component_closes.values()
            )
            and (self.component_bar_count - int(self.momentum_lookback) - 1)
            % int(self.momentum_rebalance_interval)
            == 0
        )
        trend_due = (
            all(
                len(values) >= int(self.slow_window)
                for values in self.component_closes.values()
            )
            and (self.component_bar_count - int(self.slow_window))
            % int(self.trend_rebalance_interval)
            == 0
        )
        if momentum_due:
            self.momentum_component = time_series_momentum_weights(
                self.component_closes, int(self.momentum_lookback)
            )
        if trend_due:
            self.trend_component = dual_moving_average_weights(
                self.component_closes, int(self.fast_window), int(self.slow_window)
            )
        if not (momentum_due or trend_due):
            return
        momentum = self.momentum_component or {
            symbol: 0.0 for symbol in self.vt_symbols
        }
        trend = self.trend_component or {symbol: 0.0 for symbol in self.vt_symbols}
        weights = {
            symbol: self.gross_exposure
            * (
                self.momentum_budget * momentum[symbol]
                + self.trend_budget * trend[symbol]
            )
            for symbol in self.vt_symbols
        }
        self.apply_weights(
            bars,
            weights,
            "equal_strategy_combination_target",
            {
                "method": "equal_strategy_budget",
                "momentum_weights_json": json.dumps(momentum, sort_keys=True),
                "trend_weights_json": json.dumps(trend, sort_keys=True),
            },
        )
