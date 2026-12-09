"""把单次交易运行的已保存事实转换为共用策略结果展示。

净值与回撤复用公共本金锚定规则；仓位按冻结交易日保留最后快照，完整估值才生成
实际权重。缺失值和未知费用保留原因，盘中记录不用于伪造逐日年化统计。
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from qrs.analytics.performance import anchor_equity_curve
from qrs.brokers.accounts.futures_economics import execution_notional
from qrs.data.instruments.calendar import session_date
from qrs.deployment.observation.observation_contracts import ObservationView
from qrs.notifications.reports import ReportLinePoint, sample_points


def _moment(value: str) -> datetime:
    """校验有时区的事实时间并转为 UTC。"""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise ValueError("策略表现事实缺少时区")
    return moment.astimezone(UTC)


def _number(value: Any) -> float:
    """拒绝无法参与资金运算的数值。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("策略表现包含非法资金数值")
    if not math.isfinite(value):
        raise ValueError("策略表现包含非有限资金数值")
    return float(value)


def strategy_performance(
    view: ObservationView,
    equity_rows: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
) -> dict[str, Any]:
    """在同一观察水位计算单个策略的曲线、实际仓位和有依据的指标。"""
    capital = _number(view.strategy["allocated_capital"])
    currency = view.strategy["currency"]
    if capital <= 0:
        raise ValueError("策略表现要求正的冻结分配资金")
    cutoff = _moment(view.generated_at)
    known_times = [value for value in (view.as_of, view.account.get("as_of")) if value]
    current_at = max(known_times, key=_moment) if known_times else None
    values: dict[datetime, float | None] = {}
    for row in equity_rows:
        at = _moment(row["at"])
        if at > cutoff or row["strategy_currency"] != currency:
            raise ValueError("策略净值超出时间水位或币种不符")
        value = row.get("strategy_equity")
        values[at] = None if value is None else _number(value)
    if current_at:
        at = _moment(current_at)
        if at > cutoff:
            raise ValueError("当前策略估值超出观察时间水位")
        values[at] = (
            _number(view.strategy["equity"])
            if view.strategy["valuation_complete"]
            else None
        )
    # 同一秒最后一次估值用于前端时间坐标；统计仍使用完整原始净值。
    valid = [(at, value) for at, value in sorted(values.items()) if value is not None]
    drawdowns: dict[datetime, float] = {}
    if valid:
        frame = anchor_equity_curve(
            pd.DataFrame(
                {"date": [at for at, _ in valid], "balance": [v for _, v in valid]}
            ),
            capital,
        )
        drawdowns = dict(zip((at for at, _ in valid), frame["ddpercent"], strict=True))
    seconds: dict[str, dict[str, Any]] = {}
    for at, value in sorted(values.items()):
        key = at.replace(microsecond=0).isoformat()
        seconds[key] = {
            "at": key,
            "equity": value,
            "return_percent": (value / capital - 1) * 100
            if value is not None
            else None,
            "drawdown_percent": drawdowns.get(at),
        }
    # 收益和回撤分别保留极值后取并集，避免抽样遗漏最大回撤。
    all_points = list(seconds.values())
    selected: set[str] = set()
    for field in ("return_percent", "drawdown_percent"):
        selected.update(
            point.at
            for point in sample_points(
                [ReportLinePoint(at=row["at"], value=row[field]) for row in all_points],
                maximum=1000,
            )
        )
    curve = [point for point in all_points if point["at"] in selected]
    latest_by_day: dict[str, dict[str, Any]] = {}
    current = (
        [
            {
                "at": current_at,
                "source_sequence": view.source_sequence,
                "strategy": view.strategy,
                "positions": view.positions,
            }
        ]
        if current_at
        else []
    )
    for row in [*snapshots, *current]:
        at = _moment(row["at"])
        if at > cutoff:
            raise ValueError("策略仓位超出观察时间水位")
        strategy = row["strategy"]
        if strategy["currency"] != currency or strategy["allocated_capital"] != capital:
            raise ValueError("策略历史仓位的资金合同发生变化")
        day = session_date(row["at"], view.calendar, view.timezone)
        old = latest_by_day.get(day)
        if old is None or (at, row["source_sequence"]) >= (
            _moment(old["at"]),
            old["source_sequence"],
        ):
            latest_by_day[day] = row
    allocations = [_allocation(day, row) for day, row in sorted(latest_by_day.items())]
    turnover = 0.0
    commission = 0.0
    fees_complete = view.strategy["fee_pending_count"] == 0
    for execution in view.executions:
        if execution["currency"] != currency:
            raise ValueError("成交币种与策略资金不一致，无法汇总成交额")
        turnover += execution_notional(execution)
        if execution.get("commission") is None:
            fees_complete = False
        else:
            commission += _number(execution["commission"])
    latest_value = values[max(values)] if values else None
    metrics = {
        "total_return": (latest_value / capital - 1) * 100
        if latest_value is not None
        else None,
        "max_ddpercent": min(drawdowns.values()) if drawdowns else None,
        "total_trade_count": len(view.executions),
        "total_turnover": turnover,
        "total_commission": commission if fees_complete else None,
    }
    return {
        "run_id": view.run_id,
        "view_id": view.view_id,
        "source_sequence": view.source_sequence,
        "as_of": current_at,
        "currency": currency,
        "allocated_capital": capital,
        "equity": latest_value,
        "cash": view.strategy["cash"],
        "position_count": view.strategy["position_count"],
        "metrics": metrics,
        "points": curve,
        "source_count": len(values),
        "allocations": allocations,
        "notes": [
            "累计收益以冻结分配资金为起点；回撤以本金及此前已观测净值的最高值为基准；账户底仓不纳入策略。",
            "曲线展示已保存的盘中观测，缺估值保留断点；未观测时段的峰谷未知，最大回撤仅覆盖已观测事实。",
            "年化收益、风险比率和逐日换手率需要完整的每日收盘账本；基准和滑点尚未核对，相关指标显示为横线。",
            *(
                ["部分成交费用尚未确认，总手续费暂不汇总。"]
                if not fees_complete
                else []
            ),
        ],
    }


def _allocation(day: str, row: dict[str, Any]) -> dict[str, Any]:
    """从完整的策略数量与估值生成当日实际仓位，核对账本金额。"""
    strategy = row["strategy"]
    equity = strategy["equity"]
    complete = bool(strategy["valuation_complete"] and equity is not None)
    weights = []
    reasons = []
    if complete and _number(equity) <= 0:
        raise ValueError("实际仓位要求正策略净值")
    for position in row["positions"]:
        quantity = position["strategy_quantity"]
        if quantity is None:
            complete = False
            reasons.append("存在归属待确认的持仓")
            continue
        if not quantity:
            continue
        if position.get("sec_type") == "FUT":
            complete = False
            reasons.append("期货使用整账户净值和名义敞口，分配资金净值不支持该资产")
            continue
        amount = position.get("strategy_market_value")
        if amount is None or position["currency"] != strategy["currency"]:
            complete = False
            reasons.append("策略持仓缺少同币种估值")
            continue
        weights.append({"symbol": position["symbol"], "value": _number(amount)})
    if len(weights) != strategy["position_count"]:
        complete = False
        reasons.append("持仓明细与策略账本数量尚未对齐")
    cash = strategy["cash"]
    if len({item["symbol"] for item in weights}) != len(weights):
        raise ValueError("实际策略仓位存在重复股票身份")
    if complete and (
        cash is None
        or not math.isclose(
            _number(cash) + sum(item["value"] for item in weights),
            _number(equity),
            rel_tol=1e-8,
            abs_tol=0.01,
        )
    ):
        complete = False
        reasons.append("逐只估值与策略总净值尚未对齐")
    return {
        "date": day,
        "at": row["at"],
        "complete": complete,
        "reason": "；".join(dict.fromkeys(reasons))
        if reasons
        else (None if complete else "策略估值待确认"),
        "weights": [
            {"symbol": item["symbol"], "weight": item["value"] / equity}
            for item in weights
        ]
        if complete
        else [],
        "turnover_ratio_percent": None,
    }
