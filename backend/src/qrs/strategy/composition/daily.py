"""为只读行情的日线组件约定窗口、时钟、预算与目标，组合层不接管成交。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from math import isfinite
from typing import Any

from qrs.strategy.decision_cores import (
    dual_moving_average_weights,
    time_series_momentum_weights,
)


@dataclass(frozen=True)
class DailyRule:
    """从第一份完整窗口加 offset 根开始，每隔 interval 根检查。"""

    identity: str
    bars: int
    interval: int
    budget: float
    decide: Callable[[dict[str, list[float]]], dict[str, float]]
    changes_only: bool = False
    offset: int = 0
    requires_fills: bool = False

    def __post_init__(self) -> None:
        """只允许独立的纯价格规则。"""
        if self.requires_fills:
            raise ValueError("未定义成交反馈归属，无法组合")
        if (
            self.bars < 2
            or self.interval < 1
            or self.offset < 0
            or not 0 <= self.budget <= 1
        ):
            raise ValueError("日线组件窗口、间隔、锚点或预算无效")

    def contract(self) -> dict[str, object]:
        """重启校验包含决定窗口与选股的规则身份。"""
        return dict(
            identity=self.identity,
            bars=self.bars,
            interval=self.interval,
            budget=self.budget,
            offset=self.offset,
            changes_only=self.changes_only,
        )


def momentum_rule(
    lookback: int, interval: int, budget: float = 1.0, offset: int = 0
) -> DailyRule:
    """N 日收益依赖 N+1 个收盘。"""
    return DailyRule(
        f"momentum:{lookback}",
        lookback + 1,
        interval,
        budget,
        partial(time_series_momentum_weights, lookback=lookback),
        offset=offset,
    )


def trend_rule(
    fast: int,
    slow: int,
    interval: int,
    budget: float = 1.0,
    offset: int = 0,
    changes_only: bool = False,
) -> DailyRule:
    """均线只需要慢线窗口内的收盘。"""
    return DailyRule(
        f"average:{fast}:{slow}",
        slow,
        interval,
        budget,
        partial(dual_moving_average_weights, fast_window=fast, slow_window=slow),
        changes_only,
        offset,
    )


def initial_state(rules: dict[str, DailyRule], symbols: list[str]) -> dict[str, Any]:
    """共用完整切片，分别保存下次检查序号和上次有效目标。"""
    if not rules or sum(r.budget for r in rules.values()) > 1 + 1e-12:
        raise ValueError("日线组件缺失或超预算")
    return dict(
        count=0,
        last_at=None,
        history={s: [] for s in symbols},
        components={
            key: dict(
                contract=r.contract(),
                next_bar=r.bars + r.offset,
                weights=None,
                inputs=None,
            )
            for key, r in rules.items()
        },
    )


def advance(
    rules: dict[str, DailyRule],
    state: dict[str, Any],
    prices: dict[str, float],
    at: datetime,
) -> tuple[dict[str, float], dict[str, dict[str, Any]]] | None:
    """先验证切片再推进行情，缺价终止运行。空闲预算留在现金。"""

    if (
        prices.keys() != state["history"].keys()
        or not prices
        or at.tzinfo is None
        or state["last_at"]
        and at <= datetime.fromisoformat(state["last_at"])
        or any(not isfinite(p) or p <= 0 for p in prices.values())
    ):
        raise ValueError("日线行情缺失、无效或时钟倒序")
    count = state["count"] + 1
    window = max(r.bars for r in rules.values())
    history = {
        s: (values + [prices[s]])[-window:] for s, values in state["history"].items()
    }
    updated = {}
    details = {}
    target = dict.fromkeys(prices, 0.0)
    changed = False
    for key, r in rules.items():
        part = state["components"][key].copy()
        updated[key] = part
        action = "warming" if part["weights"] is None else "hold"
        if count == part["next_bar"]:
            part["next_bar"] += r.interval
            inputs = {s: v[-r.bars :] for s, v in history.items()}
            weights = r.decide(inputs)
            if (
                weights.keys() != prices.keys()
                or not all(map(isfinite, weights.values()))
                or sum(map(abs, weights.values())) > 1 + 1e-12
            ):
                raise ValueError(f"组件 {key} 目标无效")
            if not r.changes_only or part["weights"] != weights:
                part.update(weights=weights, inputs=inputs)
                action = "target" if any(weights.values()) else "clear"
                changed |= r.budget > 0
        contributions = {s: r.budget * w for s, w in (part["weights"] or {}).items()}
        for s, v in contributions.items():
            target[s] += v
        details[key] = dict(**part, action=action, contributions=contributions)
    state.update(
        count=count, last_at=at.isoformat(), history=history, components=updated
    )
    return (target, details) if changed else None
