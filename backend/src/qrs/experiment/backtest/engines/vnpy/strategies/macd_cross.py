"""实现 MACD 线与信号线交叉趋势策略。"""

from __future__ import annotations

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.history import DailyHistoryStrategy


class MacdCrossParameters(BaseModel):
    """校验 MACD 窗口、零轴过滤和调仓参数。"""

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
        default=12, ge=2, le=126, description="快速移动平均使用的交易日窗口。"
    )
    slow_window: int = Field(
        default=26, ge=3, le=252, description="慢速移动平均使用的交易日窗口。"
    )
    signal_window: int = Field(
        default=9,
        ge=2,
        le=63,
        description="平滑快慢指数均线之差的信号线窗口，单位为交易日。",
    )
    require_positive_macd: bool = Field(
        default=False,
        description="是否同时要求快慢指数均线之差大于零，才允许建立多头目标。",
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
    def validate_windows(self) -> MacdCrossParameters:
        """保证快线窗口短于慢线窗口。"""
        if self.fast_window >= self.slow_window:
            raise ValueError("fast_window 必须小于 slow_window")
        return self


class MacdCrossStrategy(DailyHistoryStrategy):
    """等权持有 MACD 线位于信号线之上的标的。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    fast_window = 12
    slow_window = 26
    signal_window = 9
    require_positive_macd = False
    rebalance_interval = 1
    price_add = 0.0
    parameters = [
        "capital",
        "gross_exposure",
        "fast_window",
        "slow_window",
        "signal_window",
        "require_positive_macd",
        "rebalance_interval",
        "price_add",
    ]

    def history_window(self) -> int:
        """为慢线与信号线保留充分预热历史。"""
        return int(self.slow_window + self.signal_window)

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """计算当日 MACD 状态并形成完整权重。"""
        if not self.trading or not self.update_closes(bars):
            return
        selected: list[str] = []
        for symbol, history in self.closes.items():
            close = pd.Series(list(history), dtype=float)
            fast = close.ewm(span=self.fast_window, adjust=False).mean()
            slow = close.ewm(span=self.slow_window, adjust=False).mean()
            macd = fast - slow
            signal = macd.ewm(span=self.signal_window, adjust=False).mean()
            active = macd.iloc[-1] > signal.iloc[-1]
            if self.require_positive_macd:
                active = active and macd.iloc[-1] > 0
            if active:
                selected.append(symbol)
        weight = self.gross_exposure / len(selected) if selected else 0.0
        self.apply_weights(
            bars,
            {
                symbol: weight if symbol in selected else 0.0
                for symbol in self.vt_symbols
            },
            "macd_cross_target",
        )
