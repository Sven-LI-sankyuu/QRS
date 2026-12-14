"""实现快慢双移动平均交叉趋势策略。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.history import DailyHistoryStrategy
from qrs.strategy.decision_cores import dual_moving_average_weights


class DualMovingAverageParameters(BaseModel):
    """校验双均线策略的资金与窗口参数。"""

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
    fast_window: int = Field(
        default=20, ge=2, le=252, description="快速移动平均使用的交易日窗口。"
    )
    slow_window: int = Field(
        default=100, ge=3, le=504, description="慢速移动平均使用的交易日窗口。"
    )
    rebalance_mode: Literal["interval", "signal_change"] = Field(
        default="interval",
        description=(
            "interval 按间隔重算。signal_change 每日检查，仅首次及入选集合变化时重算，"
            "间隔须为 1。未成交限价单保留至成交或下次调仓撤换。"
        ),
    )
    rebalance_interval: int = Field(
        default=1, ge=1, le=63, description="两次计划调仓之间的交易日数。"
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
    def validate_windows(self) -> DualMovingAverageParameters:
        """保证快线窗口短于慢线窗口。"""
        if self.fast_window >= self.slow_window:
            raise ValueError("fast_window 必须小于 slow_window")
        if self.rebalance_mode == "signal_change" and self.rebalance_interval != 1:
            raise ValueError("signal_change 要求 rebalance_interval=1")
        return self


class DualMovingAverageStrategy(DailyHistoryStrategy):
    """等权持有快均线高于慢均线的标的。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    fast_window = 20
    slow_window = 100
    rebalance_mode = "interval"
    _selection: frozenset[str] | None = None
    rebalance_interval = 1
    price_add = 0.0
    decision_summary = (
        "快均线高于慢均线时等额持有，其他标的退出；无符合条件的标的时持有现金"
    )
    parameters = [
        "capital",
        "gross_exposure",
        "fast_window",
        "slow_window",
        "rebalance_mode",
        "rebalance_interval",
        "price_add",
    ]

    def history_window(self) -> int:
        """使用慢均线窗口作为最大历史长度。"""
        return int(self.slow_window)

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """在收盘形成交叉状态，并生成下一根 Bar 执行的权重。"""
        if not self.trading or not self.update_closes(bars):
            return
        histories = {symbol: list(values) for symbol, values in self.closes.items()}
        component = dual_moving_average_weights(
            histories, int(self.fast_window), int(self.slow_window)
        )
        if self.rebalance_mode == "signal_change":
            selected = frozenset(
                symbol for symbol, weight in component.items() if weight
            )
            if self._selection == selected:
                return
            self._selection = selected
        if len(self.vt_symbols) == 1:
            values = histories[self.vt_symbols[0]]
            self.decision_context["indicators"] = [
                dict(key=key, name=label, metric=label, parameters=dict(window=period))
                for key, label, period in (
                    ("fast", "快均线", self.fast_window),
                    ("slow", "慢均线", self.slow_window),
                )
            ]
            self.decision_context["context_metrics"] = {
                "快均线": sum(values[-self.fast_window :]) / self.fast_window,
                "慢均线": sum(values[-self.slow_window :]) / self.slow_window,
                "快线窗口": self.fast_window,
                "慢线窗口": self.slow_window,
            }
        self.apply_weights(
            bars,
            {
                symbol: self.gross_exposure * component[symbol]
                for symbol in self.vt_symbols
            },
            "dual_moving_average_target",
        )
