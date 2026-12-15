"""实现带独立入场和退出窗口的 Donchian 突破策略。"""

from __future__ import annotations

from collections import deque
from decimal import Decimal
from math import isfinite

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.data.query.indicators import donchian_bounds
from qrs.strategy.definition.core import StrategyContext, TargetDecision


class DonchianBreakoutParameters(BaseModel):
    """校验 Donchian 入场、退出窗口和资金参数。"""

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
    entry_window: int = Field(
        default=20, ge=2, le=504, description="计算入场突破所需此前最高价的交易日窗口。"
    )
    exit_window: int = Field(
        default=10, ge=2, le=252, description="计算退出突破所需此前最低价的交易日窗口。"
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
    def validate_windows(self) -> DonchianBreakoutParameters:
        """保证退出窗口不长于入场窗口。"""
        if self.exit_window > self.entry_window:
            raise ValueError("exit_window 不能大于 entry_window")
        return self


class DonchianBreakoutStrategy:
    """按先前完整窗口判断入场与退出，在信号后更新最高价和最低价。"""

    @staticmethod
    def vnpy_template():
        """延迟加载两端共用的 VN.py 模板，目录查询可独立运行。"""
        from qrs.strategy.adapters.vnpy.donchian import DonchianEngineStrategy

        return DonchianEngineStrategy

    def __init__(self, **parameters):
        """冻结资金、权重、价格偏移和两个窗口的有效参数。"""
        self.parameters = DonchianBreakoutParameters(**parameters)
        self.history = {}
        self.active = set()
        self.last_context_metrics = {}

    def weights(self, bars):
        """消费同一时刻的全量高低收盘价，预热结束后返回完整目标权重。"""
        if not bars or self.history and set(bars) != set(self.history):
            raise ValueError("Donchian 调仓切片不完整")
        for high, low, close in bars.values():
            if (
                not all(isfinite(x) and x > 0 for x in (high, low, close))
                or not low <= close <= high
            ):
                raise ValueError("Donchian 价格无效")
        if not self.history:
            self.history = {
                s: (
                    deque(maxlen=self.parameters.entry_window),
                    deque(maxlen=self.parameters.exit_window),
                )
                for s in bars
            }
        ready = all(len(highs) == highs.maxlen for highs, _ in self.history.values())
        for symbol, (high, low, close) in bars.items():
            highs, lows = self.history[symbol]
            if ready:
                entry_level, exit_level = donchian_bounds(highs, lows)
                self.last_context_metrics[symbol] = {
                    "收盘价": close,
                    "入场通道": entry_level,
                    "退出通道": exit_level,
                }
                if close > entry_level:
                    self.active.add(symbol)
                elif close < exit_level:
                    self.active.discard(symbol)
            highs.append(high)
            lows.append(low)
        if ready:
            weight = (
                Decimal(str(self.parameters.gross_exposure)) / len(self.active)
                if self.active
                else Decimal(0)
            )
            return {s: weight if s in self.active else Decimal(0) for s in bars}
        return None

    def decide(self, context: StrategyContext) -> TargetDecision:
        """由同一通道规则生成下一可执行时刻的目标，预热时保持原仓。"""
        bars = context.features["bars"]
        if set(bars) != set(context.quotes):
            raise ValueError("Donchian 缺少标的行情")
        weights = self.weights(
            {s: (bar["high"], bar["low"], bar["close"]) for s, bar in bars.items()}
        )
        basis = context.features["sizing_basis"]
        if basis not in {"initial_capital", "current_equity"}:
            raise ValueError("未知仓位资金口径")
        return TargetDecision(
            weights=weights or {},
            timing=context.features["timing"],
            semantics="incremental" if weights is None else "complete",
            fixed_capital=self.parameters.capital
            if basis == "initial_capital"
            else None,
            limit_offset=self.parameters.price_add,
        )

    def dump_config(self):
        """保存重建决策核心所需的参数。"""
        return self.parameters.model_dump(mode="json")

    def dump_state(self):
        """保存已确认的持有标记与两段预热行情。"""
        return {
            "active": sorted(self.active),
            "history": {
                s: [list(highs), list(lows)]
                for s, (highs, lows) in self.history.items()
            },
        }

    def load_state(self, state):
        """从空状态或已有检查点恢复下一根行情的决策条件。"""
        self.active = set(state.get("active", []))
        self.history = {
            s: (
                deque(highs, maxlen=self.parameters.entry_window),
                deque(lows, maxlen=self.parameters.exit_window),
            )
            for s, (highs, lows) in state.get("history", {}).items()
        }
        if self.active - self.history.keys():
            raise ValueError("持有标记缺少行情历史")
