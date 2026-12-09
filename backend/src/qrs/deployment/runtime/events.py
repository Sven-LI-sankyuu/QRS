"""处理 Gateway 重复事件、订单拒绝与持仓对账。"""

from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any


@dataclass
class TradingEventJournal:
    """按稳定事件键接受一次 Gateway 事实并保留拒绝原因。"""

    events: list[dict[str, Any]] = field(default_factory=list)
    _keys: set[str] = field(default_factory=set)

    def append(self, event_key: str, payload: dict[str, Any]) -> bool:
        """追加新事件，重复键返回 False 且不重复记账。"""
        if not event_key:
            raise ValueError("交易事件键不能为空")
        if "event_key" in payload:
            raise ValueError("payload 不能覆盖事件身份")
        if event_key in self._keys:
            previous = next(row for row in self.events if row["event_key"] == event_key)
            if previous != {"event_key": event_key, **payload}:
                raise ValueError("相同事件键对应不同事实")
            return False
        self._keys.add(event_key)
        self.events.append({"event_key": event_key, **deepcopy(payload)})
        return True


def reconcile_positions(
    expected: dict[str, float], broker: dict[str, float], tolerance: float = 1e-9
) -> dict[str, float]:
    """比较策略账本与券商持仓，存在差异时明确失败。"""
    if not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("持仓对账容差必须有限且非负")
    for positions in (expected, broker):
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in positions.values()
        ):
            raise ValueError("持仓数量必须为有限数值")
    instruments = sorted(set(expected) | set(broker))
    differences = {
        instrument: broker.get(instrument, 0.0) - expected.get(instrument, 0.0)
        for instrument in instruments
        if abs(broker.get(instrument, 0.0) - expected.get(instrument, 0.0)) > tolerance
    }
    if differences:
        raise RuntimeError(f"IBKR 持仓对账失败: {differences}")
    return {instrument: broker.get(instrument, 0.0) for instrument in instruments}
