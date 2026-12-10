"""从 Deployment 的连续账户快照生成共用绩效与实际仓位输入。

所有资产使用券商账户报告币种，期初由显式快照确定。收益使用剔除资金进出的
时间加权路径，未知区间保留空值；原始账户权益和仓位完整保留。
中间缺失交易日保留曲线断点，最新有效观测之后的缺失只列入缺失声明。
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, time, timedelta
from datetime import date as calendar_date
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from qrs.brokers.accounts.account_snapshots import daily_account_snapshots
from qrs.brokers.accounts.account_snapshots import (
    snapshot_available as snapshot_available,
)
from qrs.brokers.accounts.account_snapshots import (
    unique_account_snapshots as unique_account_snapshots,
)
from qrs.brokers.accounts.futures_economics import (
    position_risk_weight,
)
from qrs.brokers.accounts.returns import account_return_path
from qrs.brokers.accounts.statement_facts import StatementExecution
from qrs.data.instruments.calendar import session_date
from qrs.deployment.definition.deployment_registry import Deployment
from qrs.deployment.observation.account_summary import summarize_account
from qrs.notifications.reports import ReportLinePoint, sample_points

from .deployment_metrics import daily_metrics, execution_metrics


def display_basis(actual: dict[str, Any], estimated: dict[str, Any] | None) -> str:
    """按最新实际日期选择展示来源，资金核验与数据时效分别判断。"""
    if actual["return_verified"] or estimated is None:
        return "actual"
    actual_day = calendar_date.fromisoformat(actual["session_date"])
    estimate_day = calendar_date.fromisoformat(estimated["scope_end"])
    return "actual" if actual_day > estimate_day else "estimated"


def performance_session_cutoff(instance: Deployment, session: str) -> datetime:
    """限制指定交易日，跨夜市场截止于下一交易日开盘之前。"""
    day = calendar_date.fromisoformat(session)
    if instance.calendar == "XNYS":
        return datetime.combine(day, time.max, ZoneInfo(instance.timezone))
    calendar = xcals.get_calendar(instance.calendar)
    label = pd.Timestamp(day)
    if not calendar.is_session(label):
        raise ValueError("指定日期不属于实例交易日历")
    following = calendar.next_session(label)
    return calendar.session_open(following).to_pydatetime() - timedelta(microseconds=1)


def account_performance(
    instance: Deployment,
    snapshots: list[dict[str, Any]],
    events: list[dict[str, Any]],
    revision: int,
    session: str | None = None,
    include_allocations: bool = True,
    *,
    through: datetime | None = None,
    cash_flow_verification: dict[str, Any] | None = None,
    statement_fills: tuple[StatementExecution, ...] | list[StatementExecution] = (),
    return_periods=None,
    expected_day: calendar_date | None = None,
) -> dict[str, Any]:
    """完整计算已观测账户表现，图表采样保留缺口，资金基数跨 Run 保持连续。"""

    def session_day(at: datetime) -> str:
        """使用实例交易日统一归档账户、成交与区间端点。"""
        return session_date(at.isoformat(), instance.calendar, instance.timezone)

    cutoff = through
    if cutoff is not None and cutoff.tzinfo is None:
        raise ValueError("账户绩效截止时刻必须带时区")
    if session:
        cutoff = (
            min(cutoff, performance_session_cutoff(instance, session))
            if cutoff is not None
            else performance_session_cutoff(instance, session)
        )
    if instance.end_exclusive:
        cutoff = (
            min(cutoff, instance.end_exclusive - timedelta(microseconds=1))
            if cutoff is not None
            else instance.end_exclusive - timedelta(microseconds=1)
        )
    if cutoff is not None:
        snapshots = [row for row in snapshots if snapshot_available(row, cutoff)]
    if session:
        snapshots = [
            row
            for row in snapshots
            if session_day(datetime.fromisoformat(row["at"])) <= session
        ]
    snapshots = unique_account_snapshots(snapshots)
    summary, endpoints = summarize_account(instance, snapshots)
    baseline = endpoints[0]
    initial = summary["initial_equity"]
    points = {}
    calendar = xcals.get_calendar(instance.calendar)
    daily = daily_account_snapshots(snapshots, instance.calendar, instance.timezone)
    daily = {
        day: row for day, row in daily.items() if calendar.is_session(pd.Timestamp(day))
    }
    for row in snapshots:
        value = row["account"].get("equity")
        if (
            row["account"].get("currency") != instance.currency
            or value is None
            or not math.isfinite(value)
        ):
            raise ValueError("账户净值的币种或数值无效")
        at = datetime.fromisoformat(row["at"]).astimezone(UTC)
        points[at] = {
            "at": at.isoformat(),
            "equity": value,
            "return_percent": (value / initial - 1) * 100,
            "drawdown_percent": None,
            "pnl": value - initial,
        }
    if not points:
        raise ValueError("Deployment 没有可用账户事实")
    returns = account_return_path(
        list(points.values()),
        return_periods or [],
        instance.baseline_at,
        instance.currency,
        cutoff or datetime.now(UTC),
        instance.cash_flow_coverage == "verified_no_external_flows",
    )
    for at, row in points.items():
        row.update(
            returns["by_at"].get(
                at, dict(return_percent=None, drawdown_percent=None, pnl=None)
            )
        )
    clock = datetime.now(UTC)
    if through is not None:
        clock = min(clock, through)
    today = calendar_date.fromisoformat(session_day(clock))
    end_day = min(today, datetime.fromisoformat(session).date()) if session else today
    if instance.end_exclusive:
        end_day = min(
            end_day,
            calendar_date.fromisoformat(
                session_day(instance.end_exclusive - pd.Timedelta(microseconds=1))
            ),
        )
    start_day = calendar_date.fromisoformat(session_day(instance.started_at))
    sessions = (
        calendar.sessions_in_range(pd.Timestamp(start_day), pd.Timestamp(end_day))
        if start_day <= end_day
        else []
    )
    missing = []
    daily_points = {
        day: {
            **points[datetime.fromisoformat(row["at"]).astimezone(UTC)],
            "date": day,
        }
        for day, row in daily.items()
    }
    latest_day = max(daily, default=None)
    for date in sessions:
        day = date.date().isoformat()
        if day not in daily:
            close = calendar.session_close(date).to_pydatetime()
            if close > clock or (
                expected_day is not None and date.date() > expected_day
            ):
                continue
            missing.append(day)
            if close <= clock and latest_day is not None and day < latest_day:
                gap = {
                    "at": close.isoformat(),
                    "equity": None,
                    "return_percent": None,
                    "drawdown_percent": None,
                    "pnl": None,
                }
                points[close] = gap
                daily_points[day] = {**gap, "date": day}
    all_points = [points[at] for at in sorted(points)]
    keep: set[str] = set()
    for field in ("return_percent", "drawdown_percent"):
        keep.update(
            p.at
            for p in sample_points(
                [ReportLinePoint(at=r["at"], value=r[field]) for r in all_points],
                maximum=1000,
            )
        )
    allocations = []
    for day, row in sorted(daily.items()) if include_allocations else []:
        if datetime.fromisoformat(row["at"]) < instance.started_at:
            continue
        complete = row["account"].get("positions_complete", False) and all(
            position_risk_weight(p) is not None for p in row["positions"]
        )
        allocations.append(
            {
                "date": day,
                "at": row["at"],
                "complete": complete,
                "reason": None
                if complete
                else "缺少逐只账户估值、名义敞口或币种换算，保留实际数量",
                "basis": row["account"].get(
                    "allocation_basis",
                    "notional_exposure"
                    if any(p.get("sec_type") == "FUT" for p in row["positions"])
                    else "cash_equity",
                ),
                "turnover_ratio_percent": None,
                "weights": [
                    {
                        "symbol": (
                            f"{p['symbol']} [{p['con_id']}]"
                            if p.get("sec_type") == "FUT"
                            else p["symbol"]
                        ),
                        "weight": position_risk_weight(p) / 100,
                    }
                    for p in row["positions"]
                ]
                if complete
                else [],
            }
        )
    if include_allocations:
        allocations.extend(
            dict(
                date=day,
                at=row["at"],
                complete=False,
                reason="该交易日缺少实际账户与仓位快照",
                weights=[],
                turnover_ratio_percent=None,
            )
            for day, row in daily_points.items()
            if row["equity"] is None and day >= start_day.isoformat()
        )
        allocations.sort(key=lambda row: row["date"])
    latest = snapshots[-1]
    equity = latest["account"]["equity"]
    verification = cash_flow_verification or dict(
        verified=summary["return_verified"],
        source="declaration" if summary["return_verified"] else "unknown",
        reason="部署已显式核实期间无外部资金进出"
        if summary["return_verified"]
        else "全期间资金流尚未核实",
    )
    verified = returns["return_verified"]
    ordered_daily = [daily_points[day] for day in sorted(daily_points)]
    risk = daily_metrics(
        [
            dict(
                row,
                equity=initial * (1 + row["return_percent"] / 100)
                if row["return_percent"] is not None
                else None,
            )
            for row in ordered_daily
            if datetime.fromisoformat(row["at"]) > instance.baseline_at
        ],
        initial,
        calendar,
        clock,
        float(instance.metadata.get("annual_risk_free_rate", 0)),
        False,
    )
    drawdown = returns["observed_max_drawdown_percent"]
    if risk["annual_return"] is not None and drawdown is not None and drawdown < 0:
        risk["calmar_ratio"] = risk["annual_return"] / abs(drawdown)
        if risk["statistics_reason"]:
            risk["statistics_reason"] = (
                "；".join(
                    reason
                    for reason in risk["statistics_reason"].split("；")
                    if reason != "没有回撤，卡玛比率无定义"
                )
                or None
            )
    trades, execution_evidence = execution_metrics(
        instance,
        events,
        statement_fills,
        cutoff or clock,
        sum(row["equity"] is not None for row in ordered_daily),
    )
    cost = trades["total_transaction_cost"]
    metrics = {
        "currency": instance.currency,
        "total_return": returns["change_percent"],
        "total_net_pnl": returns["pnl"],
        "max_ddpercent": returns["observed_max_drawdown_percent"],
        **risk,
        **trades,
        "transaction_cost_ratio_percent": cost / initial * 100
        if cost is not None
        else None,
        "annual_return_convention": "geometric_from_daily_log_returns",
    }
    return {
        "deployment_id": instance.deployment_id,
        "calendar": instance.calendar,
        "timezone": instance.timezone,
        "session_date": session_day(datetime.fromisoformat(latest["at"])),
        "period_start_session": session_day(instance.started_at),
        "allocation_basis": latest["account"].get(
            "allocation_basis",
            "notional_exposure"
            if any(p.get("sec_type") == "FUT" for p in latest["positions"])
            else "cash_equity",
        ),
        "initial_margin": latest["account"].get("initial_margin"),
        "maintenance_margin": latest["account"].get("maintenance_margin"),
        "available_funds": latest["account"].get("available_funds"),
        "margin_source": latest["account"].get("margin_source"),
        "revision": revision,
        "as_of": latest["at"],
        "period_start": instance.started_at.isoformat(),
        "currency": instance.currency,
        "initial_equity": initial,
        "baseline_at": baseline["at"],
        "equity": equity,
        **{key: value for key, value in returns.items() if key != "by_at"},
        "cash_by_currency": latest["account"].get("cash_by_currency", {}),
        "position_count": len(latest["positions"]),
        "return_session_date": session_day(
            datetime.fromisoformat(returns["return_as_of"])
        )
        if returns["return_as_of"]
        else None,
        "return_verified": verified,
        "cash_flow_verification": verification,
        "source_count": len(snapshots),
        "points": [r for r in all_points if r["at"] in keep],
        "daily_points": [daily_points[day] for day in sorted(daily_points)],
        **({"allocations": allocations} if include_allocations else {}),
        "missing_sessions": missing,
        "observed_execution_count": execution_evidence["observed_execution_count"],
        "execution_evidence": execution_evidence,
        "metric_basis": "time_weighted_return",
        "statistics_as_of": risk["statistics_as_of"],
        "statistics_count": risk["statistics_count"],
        "statistics_reason": risk["statistics_reason"],
        "metrics": metrics,
        "notes": [
            "资金基数为整个账户，基金底仓与分币种现金均计入。",
            returns["return_reason"],
            "缺少账户快照的交易日保留断点；逐日年化统计需要完整收盘账本。",
            f"原始账户快照 {len(snapshots)} 条；"
            f"缺少观测的交易日 {len(missing)} 天；"
            f"已记录成交回报 {execution_evidence['observed_execution_count']} 笔。",
        ],
    }
