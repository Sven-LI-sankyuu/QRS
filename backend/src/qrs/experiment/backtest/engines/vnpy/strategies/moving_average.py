"""实现逐标的移动平均趋势策略。

策略比较当前收盘价与此前窗口均价，只持有处于上升趋势的标的，并在固定间隔重新
分配等额目标仓位，用于验证时序型策略和横截面策略可以共享同一运行合同。
"""

from __future__ import annotations

from collections import deque
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from vnpy.trader.object import BarData

from qrs.experiment.backtest.engines.vnpy.base import AuditedTargetStrategy


class MovingAverageParameters(BaseModel):
    """校验移动平均趋势策略参数。"""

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
    window: int = Field(
        default=20,
        ge=2,
        le=252,
        description="滚动统计的交易日窗口长度，必须满足完整窗口后才输出信号。",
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


class MovingAverageTrendStrategy(AuditedTargetStrategy):
    """等额持有价格高于此前移动均线的标的。"""

    capital = 1_000_000.0
    gross_exposure = 0.9
    window = 20
    rebalance_interval = 5
    price_add = 0.0

    parameters = [
        "capital",
        "gross_exposure",
        "window",
        "rebalance_interval",
        "price_add",
    ]
    variables = ["bar_count"]

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """建立每个标的独立的移动窗口。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.bar_count = 0
        self.closes: dict[str, deque[float]] = {
            vt_symbol: deque(maxlen=self.window + 1) for vt_symbol in vt_symbols
        }

    def on_init(self) -> None:
        """记录策略初始化。"""
        self.write_log("移动平均趋势策略初始化")

    def on_start(self) -> None:
        """记录策略进入可交易阶段。"""
        self.write_log("移动平均趋势策略启动")

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """更新移动窗口并按设定间隔生成完整目标仓位。"""
        if not self.trading:
            return
        missing = sorted(set(self.vt_symbols) - set(bars))
        if missing:
            raise RuntimeError(f"趋势切片缺少标的: {missing}")
        self.bar_count += 1
        for vt_symbol in self.vt_symbols:
            self.closes[vt_symbol].append(bars[vt_symbol].close_price)
        if any(len(window) < self.window + 1 for window in self.closes.values()):
            return
        if (self.bar_count - self.window) % self.rebalance_interval:
            return

        selected = [
            vt_symbol
            for vt_symbol, window in self.closes.items()
            if window[-1] > sum(list(window)[:-1]) / self.window
        ]
        weight = self.gross_exposure / len(selected) if selected else 0.0
        weights = {
            vt_symbol: weight if vt_symbol in selected else 0.0
            for vt_symbol in self.vt_symbols
        }
        self.apply_weights(bars, weights, "moving_average_target")
