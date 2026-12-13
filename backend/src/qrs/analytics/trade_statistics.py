"""从配对成交事实计算统一胜率、盈亏比、滚动统计与贡献分组。"""

from itertools import groupby
from operator import itemgetter
from typing import Any

import numpy as np

AVAILABLE: dict[str, Any] = {"status": "generated", "reason": None}


def unavailable(reason: str) -> dict[str, Any]:
    """没有支持事实时明确返回暂缺能力与原因。"""
    return {"status": "unavailable", "reason": reason}


def _trade_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """从对账后的实际交易计算净盈亏、胜率和初始止损倍数。"""
    nets = [row["net_pnl"] for row in trades]
    risk_multiples = [row["net_r"] for row in trades if row["net_r"] is not None]
    loss = -sum(value for value in nets if value < 0)
    losses = [
        sum(1 for _ in group)
        for losing, group in groupby(nets, lambda value: value < 0)
        if losing
    ]
    return {
        "trade_count": len(trades),
        "completed_trade_count": len(trades),
        "net_pnl": sum(nets),
        "gross_pnl": sum(row["gross_pnl"] for row in trades),
        "transaction_cost": sum(row["transaction_cost"] for row in trades),
        "mean_net_r": sum(risk_multiples) / len(risk_multiples)
        if risk_multiples
        else None,
        "net_win_rate": sum(value > 0 for value in nets) / len(nets) if nets else None,
        "win_rate": sum(value > 0 for value in nets) / len(nets) if nets else None,
        "profit_factor": sum(value for value in nets if value > 0) / loss
        if loss
        else None,
        "longest_net_loss_streak": max(losses, default=0),
    }


def _trade_performance(
    trades: list[dict[str, Any]], *, unit: str = "笔完整交易"
) -> dict[str, Any]:
    """滚动窗口沿用平台的二十笔窗口，初始风险缺失时只展示金额和胜率。"""
    values = [row["net_r"] for row in trades if row["net_r"] is not None]
    histogram = []
    if len(values) >= 20:
        counts, edges = np.histogram(values, bins=12)
        histogram = [
            {"lower": left, "upper": right, "count": int(count)}
            for left, right, count in zip(edges[:-1], edges[1:], counts, strict=True)
        ]
    rolling = []
    if len(trades) >= 40:
        for index in range(19, len(trades)):
            row = trades[index]
            window = _trade_stats(trades[index - 19 : index + 1])
            rolling.append(
                {
                    "exit_at": row["exit_at"],
                    "outcome_id": row["outcome_id"],
                    "net_pnl": row["net_pnl"],
                    "net_r": row["net_r"],
                    "rolling_trade_count": 20,
                    "rolling_win_rate": window["net_win_rate"],
                    "rolling_mean_net_r": window["mean_net_r"],
                    "rolling_net_pnl": window["net_pnl"],
                }
            )
    grouped = {
        "exit_reasons": "exit_reason",
        "symbol_contributions": "vt_symbol",
    }
    payload = {
        name: [
            {field: key, **_trade_stats(list(group))}
            for key, group in groupby(
                sorted(trades, key=itemgetter(field)), itemgetter(field)
            )
        ]
        for name, field in grouped.items()
    }
    return {
        **payload,
        "distribution_status": AVAILABLE
        if histogram
        else unavailable(f"净 R 分布至少需要 20 {unit}，且须记录初始止损"),
        "net_r_distribution": histogram,
        "rolling_status": AVAILABLE
        if rolling
        else unavailable(f"滚动统计至少需要 40 {unit}"),
        "rolling_edge": rolling,
    }
