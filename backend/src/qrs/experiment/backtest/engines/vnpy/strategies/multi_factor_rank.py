"""实现动量、趋势和低波动三个可复用 Factor 的等权排名策略。

每个调仓日只使用收盘时已经可得的历史价格，分别计算中期动量、价格相对均线距离
和滚动波动率，再对横截面百分位排名等权合成，选取综合分数最高的一组资产。
"""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.history import DailyHistoryStrategy
from qrs.factor.library.classic.momentum import momentum_series
from qrs.factor.library.classic.moving_average import moving_average_distance_series
from qrs.factor.library.classic.volatility import volatility_series


class MultiFactorRankParameters(BaseModel):
    """校验三个 Factor 的窗口、选择比例和调仓频率。"""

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
    momentum_window: int = Field(
        default=60, ge=2, le=252, description="计算动量因子所用的交易日回看窗口。"
    )
    trend_window: int = Field(
        default=100,
        ge=2,
        le=504,
        description="计算价格相对移动平均趋势信号的交易日窗口。",
    )
    volatility_window: int = Field(
        default=20,
        ge=3,
        le=252,
        description="使用历史日收益估算年化波动率的交易日窗口。",
    )
    top_fraction: float = Field(
        default=0.3,
        gt=0,
        le=1,
        description=(
            "按信号从高到低选择的资产比例；实际选入数量按策略的取整规则确定。"
        ),
    )
    rebalance_interval: int = Field(
        default=20, ge=1, le=126, description="两次计划调仓之间的交易日数。"
    )
    price_add: float = Field(
        default=0.0,
        ge=0,
        description=(
            "下单限价相对当前价格的偏移，单位为报价货币；买单加偏移、卖单"
            "减偏移，成交价格仍由执行引擎确定。"
        ),
    )


class MultiFactorRankStrategy(DailyHistoryStrategy):
    """等权合成三个 Factor 排名并持有综合排名靠前的资产。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    momentum_window = 60
    trend_window = 100
    volatility_window = 20
    top_fraction = 0.3
    rebalance_interval = 20
    price_add = 0.0
    parameters = [
        "capital",
        "gross_exposure",
        "momentum_window",
        "trend_window",
        "volatility_window",
        "top_fraction",
        "rebalance_interval",
        "price_add",
    ]

    @classmethod
    def factor_research_parameters(
        cls, parameters: dict[str, Any], asset_count: int
    ) -> dict[str, Any]:
        """声明三个实际组件、方向、排名与等权综合分数。"""
        return {
            "factors": [
                {
                    "factor_key": "momentum",
                    "factor_id": "price_momentum",
                    "parameters": {
                        "lookback": int(parameters["momentum_window"]),
                        "skip_recent": 0,
                    },
                    "processing": {"normalization": "rank"},
                },
                {
                    "factor_key": "trend",
                    "factor_id": "moving_average_distance",
                    "parameters": {"window": int(parameters["trend_window"])},
                    "processing": {"normalization": "rank"},
                },
                {
                    "factor_key": "low_volatility",
                    "factor_id": "rolling_volatility",
                    "parameters": {
                        "window": int(parameters["volatility_window"]),
                        "annualization_days": 252,
                    },
                    "processing": {
                        "direction_multiplier": -1,
                        "normalization": "rank",
                    },
                },
            ],
            "evaluation": {
                "horizons": [1, 5],
                "quantiles": min(5, asset_count),
                "min_assets": asset_count,
            },
            "combinations": [
                {
                    "output_key": "multi_factor_score",
                    "weights": {
                        "momentum": 1 / 3,
                        "trend": 1 / 3,
                        "low_volatility": 1 / 3,
                    },
                }
            ],
            "outputs": {"relations": True, "combinations": True},
        }

    def history_window(self) -> int:
        """返回三个 Factor 所需的最大历史窗口。"""
        return int(max(self.momentum_window, self.trend_window, self.volatility_window))

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """计算横截面综合分数并生成等权目标。"""
        if not self.trading or not self.update_closes(bars):
            return
        rows: dict[str, dict[str, float]] = {}
        for symbol, history in self.closes.items():
            prices = pd.Series(list(history), dtype=float)
            rows[symbol] = {
                "momentum": float(
                    momentum_series(prices, self.momentum_window).iloc[-1]
                ),
                "trend": float(
                    moving_average_distance_series(prices, self.trend_window).iloc[-1]
                ),
                "low_volatility": -float(
                    volatility_series(prices, self.volatility_window).iloc[-1]
                ),
            }
        raw_components = pd.DataFrame.from_dict(rows, orient="index")
        processed_components = raw_components.rank(pct=True)
        scores = processed_components.mean(axis=1)
        count = max(1, math.ceil(len(scores) * self.top_fraction))
        selected = set(
            sorted(scores.index, key=lambda symbol: (-scores[symbol], symbol))[:count]
        )
        weight = self.gross_exposure / count
        self.apply_weights(
            bars,
            {
                symbol: weight if symbol in selected else 0.0
                for symbol in self.vt_symbols
            },
            "multi_factor_rank_target",
            {
                "method": "equal_factor_rank",
                "factors": "momentum,moving_average_distance,rolling_volatility",
                "raw_components_json": raw_components.sort_index().to_json(),
                "processed_components_json": (
                    processed_components.sort_index().to_json()
                ),
                "scores_json": scores.sort_index().to_json(),
                "selected_json": json.dumps(sorted(selected)),
            },
        )
