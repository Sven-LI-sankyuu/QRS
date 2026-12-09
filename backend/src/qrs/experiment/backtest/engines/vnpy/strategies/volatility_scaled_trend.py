"""实现双均线趋势过滤与逆波动率缩放组合策略。"""

from __future__ import annotations

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.history import DailyHistoryStrategy


class VolatilityScaledTrendParameters(BaseModel):
    """校验趋势窗口、波动窗口和固定总敞口配置。"""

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
    volatility_window: int = Field(
        default=20,
        ge=3,
        le=252,
        description="使用历史日收益估算年化波动率的交易日窗口。",
    )
    rebalance_interval: int = Field(
        default=5, ge=1, le=63, description="两次计划调仓之间的交易日数。"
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
    def validate_windows(self) -> VolatilityScaledTrendParameters:
        """保证快线窗口短于慢线窗口。"""
        if self.fast_window >= self.slow_window:
            raise ValueError("fast_window 必须小于 slow_window")
        return self


class VolatilityScaledTrendStrategy(DailyHistoryStrategy):
    """持有上升趋势资产并按实现波动率倒数配置。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    fast_window = 20
    slow_window = 100
    volatility_window = 20
    rebalance_interval = 5
    price_add = 0.0
    parameters = [
        "capital",
        "gross_exposure",
        "fast_window",
        "slow_window",
        "volatility_window",
        "rebalance_interval",
        "price_add",
    ]

    def history_window(self) -> int:
        """使用趋势和波动窗口中的较大值。"""
        return int(max(self.slow_window, self.volatility_window + 1))

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """先执行趋势过滤，再按逆波动率配置有效资产。"""
        if not self.trading or not self.update_closes(bars):
            return
        inverse_risk: dict[str, float] = {}
        asset_volatility: dict[str, float] = {}
        for symbol, history in self.closes.items():
            values = list(history)
            fast = np.mean(values[-self.fast_window :])
            slow = np.mean(values[-self.slow_window :])
            returns = pd.Series(values).pct_change(fill_method=None).dropna()
            volatility = float(
                returns.iloc[-self.volatility_window :].std(ddof=1) * np.sqrt(252)
            )
            if fast > slow and np.isfinite(volatility) and volatility > 0:
                asset_volatility[symbol] = volatility
                inverse_risk[symbol] = 1.0 / volatility
        scale = sum(inverse_risk.values())
        weights = {
            symbol: (
                self.gross_exposure * inverse_risk[symbol] / scale
                if symbol in inverse_risk and scale > 0
                else 0.0
            )
            for symbol in self.vt_symbols
        }
        self.apply_weights(
            bars,
            weights,
            "volatility_scaled_trend_target",
            {"method": "inverse_volatility", "asset_volatility": asset_volatility},
        )
