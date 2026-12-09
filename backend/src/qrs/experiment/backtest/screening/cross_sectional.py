"""纯内存两段日收益快筛；开盘前旧仓承担跳空，开盘后新仓承担日内收益。"""

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class MatrixResearchResult:
    """研究估计保留净值、成本、实际漂移权重；不声明逐笔成交。"""

    equity: np.ndarray
    returns: np.ndarray
    turnover: np.ndarray
    costs: np.ndarray
    close_weights: np.ndarray
    result_kind: str = "research_estimate"
    execution_timing: str = "next_open"


def run_cross_sectional(
    previous_close,
    opens,
    closes,
    targets,
    *,
    initial_capital=1.0,
    initial_weights=None,
    tradable=None,
    delisting_returns=None,
    fee_rate=0.0,
    impact_rate=0.0,
    execution_timing="next_open",
):
    """目标为执行日开盘前已知权重，成本从现金扣除，未成交持仓保持真实数量。

    delisting_returns 在发生日给出相对前收的实际清算收益，其余位置为 NaN。
    初始权重对应首日前收，目标数组由调用方按冻结信号时点对齐到执行日。
    """
    if execution_timing != "next_open":
        raise ValueError("矩阵估计仅支持 next_open")
    previous_close, opens, closes, targets = [
        np.asarray(a, dtype=float) for a in (previous_close, opens, closes, targets)
    ]
    if targets.ndim != 2 or not targets.size:
        raise ValueError("输入必须为非空日×标的矩阵")
    shape = targets.shape
    if any(a.shape != shape for a in (previous_close, opens, closes)):
        raise ValueError("行情与目标形状不一致")
    active = (
        np.ones(shape, dtype=bool)
        if tradable is None
        else np.asarray(tradable, dtype=bool)
    )
    delist = (
        np.full(shape, np.nan)
        if delisting_returns is None
        else np.asarray(delisting_returns, float)
    )
    if active.shape != shape or delist.shape != shape:
        raise ValueError("事件掩码形状不一致")
    if (
        any(not np.isfinite(a).all() for a in (previous_close, opens, closes, targets))
        or any((a <= 0).any() for a in (previous_close, opens, closes))
        or np.isinf(delist).any()
        or (delist[np.isfinite(delist)] < -1).any()
    ):
        raise ValueError("价格、目标或退市收益无效；停牌需提供真实最近估值")
    if (
        not np.isfinite([initial_capital, fee_rate, impact_rate]).all()
        or initial_capital <= 0
        or min(fee_rate, impact_rate) < 0
    ):
        raise ValueError("本金或成本参数无效")
    weights = (
        np.zeros(shape[1])
        if initial_weights is None
        else np.asarray(initial_weights, dtype=float).copy()
    )
    if weights.shape != (shape[1],) or not np.isfinite(weights).all():
        raise ValueError("初始权重无效")
    equity = np.empty(shape[0])
    turnover, costs, returns = [np.empty(shape[0]) for _ in range(3)]
    history = np.empty(shape)
    capital = float(initial_capital)
    retired = np.zeros(shape[1], bool)
    gap = opens / previous_close - 1
    intraday = closes / opens - 1
    for t in range(shape[0]):
        removed = np.isfinite(delist[t])
        if np.any(removed & retired) or np.any(targets[t, retired | removed] != 0):
            raise ValueError("退市后不能重新配置持仓或重复清算")
        overnight = np.where(removed, delist[t], gap[t])
        open_factor = 1 + weights @ overnight
        if open_factor <= 0:
            raise ValueError("开盘权益非正")
        drift = weights * (1 + overnight) / open_factor
        drift[removed] = 0
        retired |= removed
        chosen = np.where(active[t] & ~retired, targets[t], drift)
        turn = np.abs(chosen - drift).sum()
        cost = turn * (fee_rate + impact_rate)
        day_factor = 1 + chosen @ intraday[t] - cost
        if day_factor <= 0:
            raise ValueError("收盘权益非正")
        capital *= open_factor * day_factor
        equity[t], returns[t] = capital, open_factor * day_factor - 1
        turnover[t], costs[t] = turn, cost
        weights = chosen * (1 + intraday[t]) / day_factor
        history[t] = weights
    return MatrixResearchResult(equity, returns, turnover, costs, history)
