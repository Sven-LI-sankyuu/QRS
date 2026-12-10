"""提供日线历史窗口类 Strategy 共用的数据更新与调仓时钟。"""

from __future__ import annotations

from collections import deque
from typing import Any

from qrs.strategy.adapters.vnpy.targets import AuditedTargetStrategy
from vnpy.trader.object import BarData


class DailyHistoryStrategy(AuditedTargetStrategy):
    """集中维护完整多标的收盘价窗口。"""

    rebalance_interval = 1
    variables = ["bar_count"]

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """根据具体策略声明的最大窗口建立历史缓存。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.bar_count = 0
        self.closes: dict[str, deque[float]] = {
            symbol: deque(maxlen=self.history_window() + 1) for symbol in vt_symbols
        }

    def history_window(self) -> int:
        """返回策略需要的最大历史长度。"""
        raise NotImplementedError

    def update_closes(self, bars: dict[str, BarData]) -> bool:
        """验证完整切片、更新历史，并返回当前是否应调仓。"""
        missing = sorted(set(self.vt_symbols) - set(bars))
        if missing:
            raise RuntimeError(f"日线切片缺少标的: {missing}")
        self.bar_count += 1
        for symbol in self.vt_symbols:
            self.closes[symbol].append(bars[symbol].close_price)
        window = self.history_window()
        if any(len(values) < window + 1 for values in self.closes.values()):
            return False
        return (self.bar_count - window) % self.rebalance_interval == 0
