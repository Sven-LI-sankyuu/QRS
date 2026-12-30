"""提供独立策略和组合策略共用的无状态纯决策核心。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from itertools import islice


def time_series_momentum_weights(
    histories: Mapping[str, Sequence[float]], lookback: int
) -> dict[str, float]:
    """对观察期收益为正的资产给出组件内部等权目标。"""
    selected = [
        symbol
        for symbol, values in histories.items()
        if len(values) >= lookback + 1 and values[-1] / values[-lookback - 1] - 1 > 0
    ]
    weight = 1.0 / len(selected) if selected else 0.0
    return {symbol: weight if symbol in selected else 0.0 for symbol in histories}


def dual_moving_average_weights(
    histories: Mapping[str, Sequence[float]], fast_window: int, slow_window: int
) -> dict[str, float]:
    """对快均线高于慢均线的资产给出组件内部等权目标。"""
    selected: list[str] = []
    for symbol, values in histories.items():
        if len(values) < slow_window:
            continue
        fast = sum(islice(values, len(values) - fast_window, None)) / fast_window
        slow = sum(islice(values, len(values) - slow_window, None)) / slow_window
        if fast > slow:
            selected.append(symbol)
    weight = 1.0 / len(selected) if selected else 0.0
    return {symbol: weight if symbol in selected else 0.0 for symbol in histories}
