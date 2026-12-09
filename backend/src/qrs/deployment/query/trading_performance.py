"""在后端完成实际账户与所选基准的区间、基线和回撤对齐。"""

from __future__ import annotations

from copy import deepcopy
from math import isfinite
from typing import Any


def align_returns(
    points: list[dict[str, Any]], start: str, end: str
) -> list[dict[str, Any]]:
    """要求真实起点，裁剪同一观察区间并重定基，缺口保留空值。"""
    base = next((point["value"] for point in points if point["date"] == start), None)
    if base is None or not isfinite(base) or base <= -100:
        raise ValueError(start + " 缺少有效对齐收盘点")
    return [
        {
            "date": point["date"],
            "value": None
            if point["value"] is None
            else ((1 + point["value"] / 100) / (1 + base / 100) - 1) * 100,
        }
        for point in points
        if start <= point["date"] <= end
    ]


def path_drawdowns(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """由同一账户路径计算回撤，缺失日继续断开。"""
    peak = 1.0
    result = []
    for point in points:
        value = point["value"]
        if value is None:
            result.append({"date": point["date"], "value": None})
            continue
        level = 1 + value / 100
        peak = max(peak, level)
        result.append({"date": point["date"], "value": (level / peak - 1) * 100})
    return result


def performance_view(
    payload: dict[str, Any], basis: str, overlays: list[dict[str, Any]]
) -> dict[str, Any]:
    """生成前端可直接绑定的收益和回撤，仅使用实际账户记录。"""
    result = deepcopy(payload)
    if basis not in {"actual", "auto"}:
        raise ValueError("手工估算已下线，绩效来源必须为 actual 或 auto")
    selected = "actual"
    chosen = result
    verified = result["return_verified"]
    account = [
        {
            "date": point["date"],
            "value": point["return_percent"]
            if verified
            else None
            if point["equity"] is None
            else point["equity"] / result["initial_equity"],
        }
        for point in chosen["daily_points"]
    ]
    drawdowns = [
        {"date": point["date"], "value": point["drawdown_percent"]}
        for point in chosen["daily_points"]
    ]
    aligned = False
    start = end = None
    selected_overlays = deepcopy(overlays)
    result["metrics"].update(
        benchmark_total_return_percent=None, excess_total_return_percent=None
    )
    result["benchmark_as_of"] = None
    if overlays:
        account_values = {
            point["date"]: point["return_percent"]
            for point in chosen["daily_points"]
            if point["return_percent"] is not None
        }
        common = [
            point for point in overlays[0]["points"] if point["date"] in account_values
        ]
        if common:
            point = common[-1]
            result["benchmark_as_of"] = point["date"]
            result["metrics"].update(
                benchmark_total_return_percent=point["cumulative_return_percent"],
                excess_total_return_percent=account_values[point["date"]]
                - point["cumulative_return_percent"],
            )
    if not verified:
        for overlay in selected_overlays:
            overlay["points"] = [
                {
                    **point,
                    "cumulative_return_percent": 1
                    + point["cumulative_return_percent"] / 100,
                }
                for point in overlay["points"]
            ]
    result["selected_basis"] = selected
    result["chart"] = {
        "account": account,
        "account_drawdowns": drawdowns,
        "benchmarks": selected_overlays,
        "aligned": aligned,
        "start": start,
        "end": end,
        "return_percentage": verified,
        "return_label": ("对齐累计收益率 · " + start + " 起")
        if aligned
        else "累计收益率（Cumulative Return）"
        if verified
        else "账户净值（期初=1）",
        "drawdown_label": "对齐回撤" if aligned else "回撤（已观测）",
    }
    result["metrics"]["currency"] = result["currency"]
    return result
