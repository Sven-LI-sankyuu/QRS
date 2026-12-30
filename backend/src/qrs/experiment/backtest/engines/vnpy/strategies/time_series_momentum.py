"""实现逐资产时间序列动量策略。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from qrs.experiment.backtest.engines.vnpy.history import DailyComponentStrategy
from qrs.strategy.composition.daily import DailyRule, momentum_rule


class TimeSeriesMomentumParameters(BaseModel):
    """校验时间序列动量窗口和资金参数。"""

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
    lookback: int = Field(
        default=60,
        ge=2,
        le=504,
        description="信号回看的交易日数量，使用截至当前决策时刻可见的历史数据。",
    )
    rebalance_interval: int = Field(
        default=5, ge=1, le=63, description="两次计划调仓之间的交易日数。"
    )
    first_offset: int = Field(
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


class TimeSeriesMomentumStrategy(DailyComponentStrategy):
    """等权持有自身观察期收益为正的标的。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    lookback = 60
    rebalance_interval = 5
    price_add = 0.0
    first_offset = 0
    parameters = [
        "first_offset",
        "capital",
        "gross_exposure",
        "lookback",
        "rebalance_interval",
        "price_add",
    ]

    signal = "time_series_momentum_target"

    def component_rules(self) -> dict[str, DailyRule]:
        """为本次运行冻结窗口与调仓周期。"""
        return {
            "momentum": momentum_rule(
                self.lookback, self.rebalance_interval, offset=self.first_offset
            )
        }
