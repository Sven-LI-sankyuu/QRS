"""实现横截面动量策略。

策略在固定回看期内计算各标的收益率，按排名选择强势标的，并在固定间隔重新分配
等额目标仓位。数据准备、撮合、成本和结果保存继续由平台统一处理。
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.base import AuditedTargetStrategy
from qrs.factor.library.classic.momentum import momentum_series


class MomentumParameters(BaseModel):
    """校验横截面动量策略参数。"""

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
        default=20,
        ge=2,
        le=252,
        description="信号回看的交易日数量，使用截至当前决策时刻可见的历史数据。",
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
        default=5, ge=1, le=252, description="两次计划调仓之间的交易日数。"
    )
    price_add: float = Field(
        default=0.0,
        ge=0,
        description=(
            "下单限价相对当前价格的偏移，单位为报价货币；买单加偏移、卖单"
            "减偏移，成交价格仍由执行引擎确定。"
        ),
    )


class CrossSectionalMomentumStrategy(AuditedTargetStrategy):
    """持有回看期收益率排名靠前的标的。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    lookback = 20
    top_fraction = 0.3
    rebalance_interval = 5
    price_add = 0.0

    parameters = [
        "capital",
        "gross_exposure",
        "lookback",
        "top_fraction",
        "rebalance_interval",
        "price_add",
    ]
    variables = ["bar_count"]

    @classmethod
    def factor_research_parameters(
        cls, parameters: dict[str, Any], asset_count: int
    ) -> dict[str, Any]:
        """声明策略实际使用的动量实例、排名和评价合同。"""
        return {
            "factors": [
                {
                    "factor_key": "momentum",
                    "factor_id": "price_momentum",
                    "parameters": {
                        "lookback": int(parameters["lookback"]),
                        "skip_recent": 0,
                    },
                    "processing": {"normalization": "rank"},
                }
            ],
            "evaluation": {
                "horizons": [1, 5],
                "quantiles": min(5, asset_count),
                "min_assets": asset_count,
            },
        }

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """建立每个标的独立的收盘价窗口。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.bar_count = 0
        self.closes: dict[str, deque[float]] = {
            vt_symbol: deque(maxlen=self.lookback + 1) for vt_symbol in vt_symbols
        }

    def on_init(self) -> None:
        """记录策略初始化。"""
        self.write_log("横截面动量策略初始化")

    def on_start(self) -> None:
        """记录策略进入可交易阶段。"""
        self.write_log("横截面动量策略启动")

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """更新收益率排名，并按设定间隔生成完整目标仓位。"""
        if not self.trading:
            return
        missing = sorted(set(self.vt_symbols) - set(bars))
        if missing:
            raise RuntimeError(f"动量切片缺少标的: {missing}")
        self.bar_count += 1
        for vt_symbol in self.vt_symbols:
            self.closes[vt_symbol].append(bars[vt_symbol].close_price)
        if any(len(window) < self.lookback + 1 for window in self.closes.values()):
            return
        if (self.bar_count - self.lookback) % self.rebalance_interval:
            return

        scores = {
            vt_symbol: float(
                momentum_series(pd.Series(list(window)), self.lookback).iloc[-1]
            )
            for vt_symbol, window in self.closes.items()
        }
        selected_count = max(1, math.ceil(len(scores) * self.top_fraction))
        selected = set(
            sorted(scores, key=lambda symbol: (-scores[symbol], symbol))[
                :selected_count
            ]
        )
        weight = self.gross_exposure / selected_count
        weights = {
            vt_symbol: weight if vt_symbol in selected else 0.0
            for vt_symbol in self.vt_symbols
        }
        self.apply_weights(bars, weights, "momentum_target")
