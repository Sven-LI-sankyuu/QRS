"""实现同一动量选股信号下的多种资产配置方法。

该策略用于在完全相同的信号、日期、成本和 VN.py 撮合下比较等权、逆波动率、
最小方差、风险预算、HRP 与均值方差，滚动估计只读取决策日以前的收益历史。
"""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.history import DailyHistoryStrategy
from qrs.strategy.composition import (
    AllocationConstraints,
    AllocationMethod,
    optimize_weights,
)


class AllocatedMomentumParameters(BaseModel):
    """校验动量选择、滚动估计和配置方法参数。"""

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
    estimation_window: int = Field(
        default=60,
        ge=20,
        le=504,
        description="资产配置器估算收益、协方差等历史统计的交易日窗口。",
    )
    rebalance_interval: int = Field(
        default=20, ge=1, le=126, description="两次计划调仓之间的交易日数。"
    )
    allocation_method: AllocationMethod = Field(
        default=AllocationMethod.EQUAL_WEIGHT,
        description="将选中资产配置为权重的方法；可选值由此字段的枚举固定。",
    )
    max_weight: float = Field(
        default=1.0,
        gt=0,
        le=1,
        description=(
            "配置器内部单资产权重上限；配置器权重先归一化，再整体乘 gr"
            "oss_exposure，实际资金基数由 portfolio"
            ".sizing_basis 冻结。"
        ),
    )
    transaction_cost: float = Field(
        default=0.0005,
        ge=0,
        le=0.1,
        description=(
            "配置优化中惩罚换手使用的单位成本系数；实际成交费用另由 cost 配置冻结。"
        ),
    )
    price_add: float = Field(
        default=0.0,
        ge=0,
        description=(
            "下单限价相对当前价格的偏移，单位为报价货币；买单加偏移、卖单"
            "减偏移，成交价格仍由执行引擎确定。"
        ),
    )


class AllocatedMomentumStrategy(DailyHistoryStrategy):
    """使用统一动量排名并通过 PortfolioOptimizer 生成资产权重。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    lookback = 60
    top_fraction = 0.3
    estimation_window = 60
    rebalance_interval = 20
    allocation_method = AllocationMethod.EQUAL_WEIGHT.value
    max_weight = 1.0
    transaction_cost = 0.0005
    price_add = 0.0
    parameters = [
        "capital",
        "gross_exposure",
        "lookback",
        "top_fraction",
        "estimation_window",
        "rebalance_interval",
        "allocation_method",
        "max_weight",
        "transaction_cost",
        "price_add",
    ]

    @classmethod
    def factor_research_parameters(
        cls, parameters: dict[str, Any], asset_count: int
    ) -> dict[str, Any]:
        """声明资产配置前实际使用的动量排名研究输出。"""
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
        """初始化上期权重用于换手约束和诊断。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.previous_weights: dict[str, float] | None = None

    def history_window(self) -> int:
        """使用动量与估计窗口中的较大值。"""
        return int(max(self.lookback, self.estimation_window + 1))

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """选择强势资产，基于历史收益求解权重并输出完整目标。"""
        if not self.trading or not self.update_closes(bars):
            return
        scores = {
            symbol: history[-1] / list(history)[-self.lookback - 1] - 1.0
            for symbol, history in self.closes.items()
        }
        count = max(2, math.ceil(len(scores) * self.top_fraction))
        selected = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))[:count]
        returns = pd.DataFrame(
            {
                symbol: pd.Series(list(self.closes[symbol]), dtype=float)
                .pct_change(fill_method=None)
                .iloc[-self.estimation_window :]
                .to_numpy()
                for symbol in selected
            }
        ).dropna()
        method = AllocationMethod(self.allocation_method)
        result = optimize_weights(
            method,
            returns,
            AllocationConstraints(
                max_weight=self.max_weight,
                transaction_cost=self.transaction_cost,
            ),
            self.previous_weights,
        )
        scaled = {
            symbol: result.weights.get(symbol, 0.0) * self.gross_exposure
            for symbol in self.vt_symbols
        }
        self.previous_weights = result.weights
        self.apply_weights(
            bars,
            scaled,
            "allocated_momentum_target",
            {
                "method": result.method.value,
                "status": result.status,
                "observation_count": result.observation_count,
                "expected_return": result.expected_return,
                "expected_risk": result.expected_risk,
                "turnover": result.turnover,
                "weights_json": json.dumps(result.weights, sort_keys=True),
                "diagnostics_json": json.dumps(result.diagnostics, sort_keys=True),
            },
        )
