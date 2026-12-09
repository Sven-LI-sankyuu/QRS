"""实现横截面短期反转策略。"""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.history import DailyHistoryStrategy


class ShortTermReversalParameters(BaseModel):
    """校验反转窗口、持仓比例和调仓参数。"""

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
        default=5,
        ge=2,
        le=63,
        description="信号回看的交易日数量，使用截至当前决策时刻可见的历史数据。",
    )
    bottom_fraction: float = Field(
        default=0.2,
        gt=0,
        le=1,
        description="按近期收益从低到高选择的资产比例，用于短期反转组合。",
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


class ShortTermReversalStrategy(DailyHistoryStrategy):
    """等权持有观察期收益最低的一组资产。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    lookback = 5
    bottom_fraction = 0.2
    rebalance_interval = 5
    price_add = 0.0
    parameters = [
        "capital",
        "gross_exposure",
        "lookback",
        "bottom_fraction",
        "rebalance_interval",
        "price_add",
    ]

    @classmethod
    def factor_research_parameters(
        cls, parameters: dict[str, Any], asset_count: int
    ) -> dict[str, Any]:
        """声明策略实际使用的反转实例、排名和评价合同。"""
        return {
            "factors": [
                {
                    "factor_key": "reversal",
                    "factor_id": "short_term_reversal",
                    "parameters": {"lookback": int(parameters["lookback"])},
                    "processing": {"normalization": "rank"},
                }
            ],
            "evaluation": {
                "horizons": [1, 5],
                "quantiles": min(5, asset_count),
                "min_assets": asset_count,
            },
        }

    def history_window(self) -> int:
        """使用短期收益观察窗口。"""
        return int(self.lookback)

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """按历史收益升序选择弱势资产并生成权重。"""
        if not self.trading or not self.update_closes(bars):
            return
        scores = {
            symbol: values[-1] / values[0] - 1.0
            for symbol, values in self.closes.items()
        }
        count = max(1, math.ceil(len(scores) * self.bottom_fraction))
        selected = set(
            sorted(scores, key=lambda symbol: (scores[symbol], symbol))[:count]
        )
        weight = self.gross_exposure / count
        self.apply_weights(
            bars,
            {
                symbol: weight if symbol in selected else 0.0
                for symbol in self.vt_symbols
            },
            "short_term_reversal_target",
        )
