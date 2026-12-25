"""从已观测账户路径与券商成交计算部署统计，显式区分净值口径及证据范围。

风险统计只消费完整收盘日；官方成交与实时回报按券商执行身份归并，费用使用
官方精度。缺少乘数、币种换算、交易身份或完整费用时，对应汇总保持未知。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from qrs.analytics.performance import (
    anchor_equity_curve,
    annualized_return_percent,
    annualized_sharpe_ratio,
)
from qrs.brokers.accounts.futures_economics import (
    execution_economics,
    execution_notional,
)
from qrs.brokers.accounts.statement_facts import StatementExecution
from qrs.brokers.adapters.ibkr.execution_evidence import same_fee
from qrs.deployment.definition.deployment_registry import Deployment


def daily_metrics(
    points: list[dict[str, Any]],
    initial: float,
    calendar: Any,
    through: datetime,
    annual_risk_free_rate: float = 0.0,
    external_flows: bool = False,
) -> dict[str, Any]:
    """沿用公共几何年化与比率公式，至少五个完整收盘日才发布年化和风险比率。"""
    if not math.isfinite(annual_risk_free_rate) or annual_risk_free_rate <= -1:
        raise ValueError("年化无风险收益率必须有限且大于负百分之百")
    # 跨夜期货等官方日终快照可能早于收盘边界 1 微秒以避免滚入次日。
    close_tolerance = timedelta(seconds=1)
    closed = [
        row
        for row in points
        if row["equity"] is not None
        and datetime.fromisoformat(row["at"])
        >= calendar.session_close(row["date"]).to_pydatetime() - close_tolerance
        and through >= calendar.session_close(row["date"]).to_pydatetime()
    ]
    result = dict(
        annual_return=None,
        sharpe_ratio=None,
        sortino_ratio=None,
        calmar_ratio=None,
        periods_per_year=None,
        annual_risk_free_rate=annual_risk_free_rate,
        statistics_reason="完整收盘日不足五日" if len(closed) < 5 else None,
        statistics_count=len(closed),
        statistics_as_of=closed[-1]["date"] if closed else None,
    )
    if external_flows:
        result["statistics_reason"] = (
            "期间存在已确认的外部资金流，净值比率不代表投资收益"
        )
        return result
    if len(closed) < 5:
        return result
    # 中间的未知交易日不能通过删除空值变成完整日频路径。
    expected = calendar.sessions_in_range(closed[0]["date"], closed[-1]["date"])
    if [day.date().isoformat() for day in expected] != [row["date"] for row in closed]:
        result["statistics_reason"] = "完整收盘路径存在缺失交易日"
        return result
    frame = anchor_equity_curve(
        pd.DataFrame(
            [{"date": row["date"], "balance": row["equity"]} for row in closed]
        ),
        initial,
    )
    periods = len(
        calendar.sessions_in_range(
            f"{closed[-1]['date'][:4]}-01-01", f"{closed[-1]['date'][:4]}-12-31"
        )
    )
    returns = frame["return"]
    annual = annualized_return_percent(returns, periods)
    downside = returns.loc[returns < 0]
    deviation = float(downside.std(ddof=0)) if not downside.empty else 0.0
    drawdown = abs(float(frame["ddpercent"].min()))
    result.update(
        annual_return=annual,
        periods_per_year=periods,
        sharpe_ratio=annualized_sharpe_ratio(returns, annual_risk_free_rate, periods)
        if returns.std(ddof=1) > 0
        else None,
        sortino_ratio=float(returns.mean() / deviation * np.sqrt(periods))
        if deviation > 0
        else None,
        calmar_ratio=annual / drawdown if drawdown > 0 else None,
    )
    reasons = []
    if returns.std(ddof=1) <= 0:
        reasons.append("收益没有波动，夏普比率无定义")
    if deviation <= 0:
        reasons.append("下跌收益的波动为零，索提诺比率无定义")
    if drawdown <= 0:
        reasons.append("没有回撤，卡玛比率无定义")
    result["statistics_reason"] = "；".join(reasons) or None
    return result


def reconciled_executions(
    instance: Deployment,
    events: list[dict[str, Any]],
    statement_fills: tuple[StatementExecution, ...] | list[StatementExecution],
    through: datetime,
) -> tuple:
    """归并实际账户成交并拒绝身份冲突；未确定时区的官方边界日不猜测成交时刻。"""
    executions: dict[str, dict[str, Any]] = {}
    fees: dict[str, dict[str, Any]] = {}
    for event in events:
        kind = event["kind"]
        if kind not in {"execution", "fee"}:
            continue
        at = datetime.fromisoformat(
            event.get("broker_at") or event.get("at") or event["recorded_at"]
        )
        known = datetime.fromisoformat(event.get("observed_at") or event["recorded_at"])
        if (
            at > through
            or known > through
            or (kind == "execution" and at < instance.baseline_at)
        ):
            continue
        identity = event.get("canonical_execution_id", event["exec_id"])
        value = (
            execution_economics(event)
            if kind == "execution"
            else {key: event[key] for key in ("commission", "currency")}
        )
        if kind == "execution" and event.get("native_contract"):
            value["native_contract"] = event["native_contract"]
        target = executions if kind == "execution" else fees
        if identity in target and target[identity] != value:
            raise ValueError("相同券商成交或费用身份出现冲突")
        target[identity] = value
    zone = ZoneInfo(instance.timezone)
    first = instance.baseline_at.astimezone(zone).date()
    last = through.astimezone(zone).date()
    uncertain_ids = 0
    boundary_excluded = 0
    official_ids = set()
    for fill in statement_fills:
        if not first <= fill.day <= last:
            continue
        identity = fill.execution_id
        previous = executions.get(identity)
        if previous is None and (
            fill.day == first
            or (
                fill.day == last
                and through.astimezone(zone).time().isoformat() != "23:59:59.999999"
            )
        ):
            # 报表只有日期，实际部署从日内开始或结束时无法证明边界成交属于窗口。
            boundary_excluded += 1
            continue
        if not identity:
            uncertain_ids += 1
            continue
        core = dict(
            quantity=float(fill.quantity),
            price=float(fill.price),
            currency=fill.currency,
            side=fill.side,
        )
        if previous:
            if (
                Decimal(str(previous["quantity"])) != fill.quantity
                or Decimal(str(previous["price"])) != fill.price
                or previous["side"] != fill.side
                or previous["currency"] != fill.currency
            ):
                raise ValueError("官方与实时成交的同一执行身份存在经济字段冲突")
            if previous.get("native_contract") and fill.native_contract:
                matches = previous["native_contract"] == fill.native_contract
            else:
                matches = previous.get("instrument_id") == fill.instrument
            if not matches:
                raise ValueError("官方与实时成交合约无法核对")
        executions[identity] = {
            **(previous or core),
            "instrument_id": fill.instrument,
            "native_contract": fill.native_contract,
            "notional": float(fill.notional_base)
            if fill.notional_base is not None
            else None,
            "notional_currency": instance.currency,
        }
        official_fee = {
            "commission": float(fill.commission),
            "currency": fill.fee_currency,
        }
        pending = fees.get(identity)
        if pending and (
            pending["currency"] != official_fee["currency"]
            or not (
                same_fee(
                    Decimal(str(pending["commission"])),
                    fill.commission,
                    fill.fee_currency,
                )
                if instance.metadata.get("broker_kind") == "ibkr"
                else Decimal(str(pending["commission"])) == fill.commission
            )
        ):
            raise ValueError("官方与实时成交费用冲突")
        fees[identity] = official_fee
        official_ids.add(identity)
    return executions, fees, uncertain_ids, boundary_excluded, official_ids


def execution_metrics(
    instance: Deployment,
    events: list[dict[str, Any]],
    statement_fills: tuple[StatementExecution, ...] | list[StatementExecution],
    through: datetime,
    day_count: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """绩效与复盘共用成交身份、官方精度、冲突与日期边界核验。"""
    executions, fees, uncertain_ids, boundary_excluded, official_ids = (
        reconciled_executions(instance, events, statement_fills, through)
    )
    fees = {key: value for key, value in fees.items() if key in executions}
    amounts = []
    for value in executions.values():
        amount = (
            value.get("notional") if "notional" in value else execution_notional(value)
        )
        amounts.append(
            amount
            if value.get("notional_currency", value["currency"]) == instance.currency
            else None
        )
    all_fees = (
        not uncertain_ids
        and set(executions) <= set(fees)
        and all(row["currency"] == instance.currency for row in fees.values())
    )
    commission = sum(row["commission"] for row in fees.values()) if all_fees else None
    turnover = (
        sum(amounts)
        if not uncertain_ids and all(value is not None for value in amounts)
        else None
    )
    if any(
        value is not None and not math.isfinite(value)
        for value in [commission, turnover]
    ):
        raise ValueError("成交或费用汇总无效")
    count = len(executions) if not uncertain_ids else None
    return dict(
        total_trade_count=count,
        total_turnover=turnover,
        total_commission=commission,
        daily_trade_count=count / day_count
        if count is not None and day_count
        else None,
        daily_turnover=turnover / day_count
        if turnover is not None and day_count
        else None,
        daily_commission=commission / day_count
        if commission is not None and day_count
        else None,
        total_transaction_cost=commission,
    ), dict(
        basis="observed_account_executions",
        observed_execution_count=len(executions),
        official_execution_count=len(official_ids),
        fee_confirmed_count=len(fees),
        unidentified_execution_count=uncertain_ids,
        boundary_excluded_count=boundary_excluded,
        cost_basis="confirmed_broker_commission",
        slippage_available=False,
    )
