"""实现时间序列动量与双均线组件的等预算研究型组合。

两个组件只生成目标权重，由一个 VN.py Strategy 实例合成并下单，执行生命周期保持
单层；每次调仓同时记录组件目标和最终账户目标的贡献。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.experiment.backtest.engines.vnpy.history import DailyComponentStrategy
from qrs.strategy.composition.daily import DailyRule, momentum_rule, trend_rule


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
    momentum_first_offset: int = Field(
        default=0, ge=0, description="首次完整窗口后额外等待的交易日数。"
    )
    trend_first_offset: int = Field(
        default=0, ge=0, description="首次完整窗口后额外等待的交易日数。"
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


class EqualStrategyCombinationStrategy(DailyComponentStrategy):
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
    trend_rebalance_interval = 5
    price_add = 0.0
    momentum_first_offset = 0
    trend_first_offset = 0
    parameters = [
        "trend_first_offset",
        "momentum_first_offset",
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

    signal = "equal_strategy_combination_target"

    def component_rules(self) -> dict[str, DailyRule]:
        """为本次运行冻结窗口与调仓周期。"""
        return {
            "momentum": momentum_rule(
                self.momentum_lookback,
                self.momentum_rebalance_interval,
                self.momentum_budget,
                self.momentum_first_offset,
            ),
            "trend": trend_rule(
                self.fast_window,
                self.slow_window,
                self.trend_rebalance_interval,
                self.trend_budget,
                self.trend_first_offset,
            ),
        }
