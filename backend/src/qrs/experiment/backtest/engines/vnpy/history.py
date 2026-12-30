"""提供日线历史窗口类 Strategy 共用的数据更新与调仓时钟。"""

from __future__ import annotations

from collections import deque
from typing import Any

from qrs.strategy.adapters.vnpy.targets import AuditedTargetStrategy
from qrs.strategy.composition.daily import DailyRule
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


class DailyComponentStrategy(AuditedTargetStrategy):
    """独立和组合共用此模板。首日参与预热，开始交易后才调仓。"""

    variables = ["component_state"]
    signal: str

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """使用已冻结参数装配纯规则及预热队列。"""
        from qrs.strategy.composition.daily import initial_state

        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.rules = self.component_rules()
        self._state = initial_state(self.rules, vt_symbols)

    def component_rules(self) -> dict[str, DailyRule]:
        """子类只声明规则与预算。"""
        raise NotImplementedError

    @property
    def component_state(self) -> dict[str, Any]:
        """供原生检查点保存，持仓和委托仍归引擎。"""
        from copy import deepcopy

        return deepcopy(self._state)

    @component_state.setter
    def component_state(self, value: dict[str, Any]) -> None:
        """拒绝配置、窗口或时钟不一致的恢复。"""
        from copy import deepcopy
        from math import isfinite

        n = value["count"]
        window = max(r.bars for r in self.rules.values())
        if (
            type(n) is not int
            or n < 0
            or bool(n) != bool(value["last_at"])
            or set(value["history"]) != set(self.vt_symbols)
            or any(
                len(h) != min(n, window) or not all(isfinite(p) and p > 0 for p in h)
                for h in value["history"].values()
            )
            or value["components"].keys() != self.rules.keys()
        ):
            raise ValueError("恢复行情或日线时钟无效")
        for k, r in self.rules.items():
            part = value["components"][k]
            first = r.bars + r.offset
            expected = first + max(0, (n - first) // r.interval + 1) * r.interval
            if (
                part["contract"] != r.contract()
                or part["next_bar"] != expected
                or (part["weights"] is None) != (n < first)
                or n >= first
                and (
                    set(part["inputs"]) != set(self.vt_symbols)
                    or any(len(h) != r.bars for h in part["inputs"].values())
                    or r.decide(part["inputs"]) != part["weights"]
                )
            ):
                raise ValueError(f"组件 {k} 恢复目标或参数无效")
        self._state = deepcopy(value)

    def annotate(self, details: dict[str, dict[str, Any]]) -> None:
        """单项策略可为决策补充专用指标。"""

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """合并后仅调用一次账户定仓，保存组件原始输入与仓位。"""
        import json

        from qrs.strategy.composition.daily import advance

        if len({b.datetime for b in bars.values()}) != 1:
            raise ValueError("日线行情切片为空或时间不一致")
        result = advance(
            self.rules,
            self._state,
            {s: b.close_price for s, b in bars.items()},
            next(iter(bars.values())).datetime,
        )
        if result is None or not self.trading:
            return
        target, details = result
        self.annotate(details)
        diagnostics: dict[str, object] = dict(
            method="strategy_budget",
            components_json=json.dumps(details, sort_keys=True),
        )
        for key, part in details.items():
            diagnostics[key + "_weights_json"] = json.dumps(
                part["weights"], sort_keys=True
            )
        self.apply_weights(
            bars,
            {s: w * self.gross_exposure for s, w in target.items()},
            self.signal,
            diagnostics,
        )
