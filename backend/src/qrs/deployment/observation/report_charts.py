"""从已落地策略净值生成统一收益曲线，网页与飞书共用。

曲线以冻结分配资金为本金，净损益包含账本当时已入账费用；不把账户底仓或
外部现金变动纳入策略收益。抽样保留首尾和分桶极值，缺估值保持断点。
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from qrs.deployment.observation.account_report import AccountReport
from qrs.deployment.observation.observation_contracts import ObservationView
from qrs.notifications.reports import (
    ReportLineChart,
    ReportLinePoint,
    refresh_report_identity,
    sample_points,
)


def add_account_equity_chart(
    report: AccountReport,
    history: list[dict[str, Any]],
    currency: str | None,
    through: str,
    deployment_id: str | None = None,
) -> AccountReport:
    """展示真实账户净值，缺少完整资金基线时保持收益率待核对。"""
    cutoff = datetime.fromisoformat(through)
    values: dict[datetime, float | None] = {}
    for row in history:
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None:
            raise ValueError("账户净值时点缺少时区")
        if at > cutoff:
            continue
        equity = row.get("account_equity")
        if equity is not None:
            if (
                isinstance(equity, bool)
                or not isinstance(equity, (int, float))
                or not math.isfinite(equity)
            ):
                raise ValueError("账户净值包含非有限数值")
            if currency is None or row.get("account_currency") != currency:
                raise ValueError("账户净值历史与账户币种不一致")
        values[at.astimezone(UTC)] = equity
    points = [
        ReportLinePoint(at=at.isoformat(), value=value)
        for at, value in sorted(values.items())
    ]
    if any(point.value is not None for point in points):
        assert currency is not None
        report.line_charts = [
            ReportLineChart(
                title="账户净值",
                unit=currency,
                source_count=len(points),
                description="券商账户净值；时间为 UTC；缺少估值的时点保持断点。",
                points=sample_points(points),
            )
        ]
    else:
        report.line_charts = []
        report.metrics.append(
            {"label": "账户净值曲线", "value": "尚无已确认的账户净值"}
        )
        report.completeness = "incomplete"
    if deployment_id is not None:
        report.metrics.append(
            {"label": "完整期间账户表现", "value": f"见 Trading {deployment_id}"}
        )
        report.source_refs.append(
            {"scope": "account_performance_trading", "deployment_id": deployment_id}
        )
    else:
        report.metrics.append(
            {"label": "账户收益率", "value": "完整期间资金基线待核对"}
        )
    return refresh_report_identity(report)


def account_run_performance(
    view: ObservationView,
    equity_rows: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    deployment_id: str | None,
) -> dict[str, Any]:
    """仅用该 Run 已发布账户事实展示绝对净值，完整期间统计保持待核对。"""
    from qrs.brokers.accounts.futures_economics import position_risk_weight
    from qrs.data.instruments.calendar import session_date

    from .reports import instrument_label

    currency = view.account.get("currency") or view.strategy["currency"]
    cutoff = datetime.fromisoformat(view.generated_at)
    rows = list(equity_rows)
    account_at = view.account.get("as_of")
    if account_at:
        rows.append(
            {
                "at": account_at,
                "account_equity": view.account.get("equity"),
                "account_currency": view.account.get("currency"),
            }
        )
    values: dict[datetime, float | None] = {}
    for row in rows:
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None or at > cutoff:
            raise ValueError("Run 账户净值超出已发布时间水位或缺少时区")
        value = row.get("account_equity")
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or row.get("account_currency") != currency
        ):
            raise ValueError("Run 账户净值或币种无效")
        values[at.astimezone(UTC)] = value
    sampled = sample_points(
        [
            ReportLinePoint(at=at.isoformat(), value=value)
            for at, value in sorted(values.items())
        ],
        maximum=1000,
    )
    points = [
        {
            "at": point.at,
            "equity": point.value,
            "return_percent": None,
            "drawdown_percent": None,
        }
        for point in sampled
    ]
    latest: dict[str, dict[str, Any]] = {}
    if account_at:
        snapshots = [
            *snapshots,
            {"at": account_at, "account": view.account, "positions": view.positions},
        ]
    for row in snapshots:
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None or at > cutoff:
            raise ValueError("Run 账户仓位超出已发布时间水位或缺少时区")
        day = session_date(row["at"], view.calendar, view.timezone)
        if day not in latest or datetime.fromisoformat(latest[day]["at"]) <= at:
            latest[day] = row
    allocations = []
    for day, row in sorted(latest.items()):
        complete = bool(row["account"].get("positions_complete"))
        weights = []
        for position in row["positions"]:
            weight = position_risk_weight(position)
            if weight is None:
                complete = False
            else:
                weights.append(
                    {"symbol": instrument_label(position), "weight": weight / 100}
                )
        allocations.append(
            {
                "date": day,
                "at": row["at"],
                "complete": complete,
                "reason": None if complete else "该时点账户持仓或估值不完整",
                "turnover_ratio_percent": None,
                "basis": "notional_exposure"
                if any(
                    position.get("sec_type") == "FUT" for position in row["positions"]
                )
                else "cash_equity",
                "weights": weights,
            }
        )
    return {
        "run_id": view.run_id,
        "view_id": view.view_id,
        "source_sequence": view.source_sequence,
        "source_digest": view.source_digest,
        "observation_cutoff": view.generated_at,
        "deployment_id": deployment_id,
        "capital_basis": "account_equity",
        "performance_scope": "run_account_observations",
        "allocated_capital": None,
        "initial_equity": None,
        "normalized_equity": None,
        "return_verified": False,
        "currency": currency,
        "as_of": max(values).isoformat() if values else None,
        "equity": values[max(values)] if values else None,
        "cash": view.account.get("cash_by_currency", {}).get(currency),
        "initial_margin": view.account.get("initial_margin"),
        "maintenance_margin": view.account.get("maintenance_margin"),
        "available_funds": view.account.get("available_funds"),
        "margin_source": view.account.get("margin_source"),
        "margin_as_of": view.account.get("as_of"),
        "position_count": len(view.positions),
        "positions_complete": bool(view.account.get("positions_complete")),
        "points": points,
        "source_count": len(values),
        "allocations": allocations,
        "metrics": {
            key: None
            for key in (
                "total_return",
                "max_ddpercent",
                "total_trade_count",
                "total_turnover",
                "total_commission",
            )
        },
        "notes": [
            "仅展示该 Run 已发布水位内的真实账户净值和仓位。",
            "本 Run 不能独立证明完整期间资金基线与外部资金进出，"
            "收益、回撤及完整成交统计待核对。",
            *(
                [f"完整期间账户表现见持续 Trading {deployment_id}。"]
                if deployment_id
                else []
            ),
        ],
    }


def add_performance_charts(
    report: AccountReport,
    history: list[dict[str, Any]],
    capital: float,
    currency: str,
    through: str | None = None,
) -> AccountReport:
    """仅用真实策略净值计算累计净损益及收益率，保留完整数值范围。"""
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError("收益曲线需要正的冻结策略分配资金")
    cutoff = datetime.fromisoformat(through) if through else None
    values: dict[datetime, float | None] = {}
    for row in history:
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None:
            raise ValueError("收益时点缺少时区")
        if cutoff is not None and at > cutoff:
            continue
        if row.get("strategy_currency") != currency:
            raise ValueError("收益历史与策略币种不一致")
        equity = row.get("strategy_equity")
        if equity is not None and not math.isfinite(equity):
            raise ValueError("策略净值包含非有限数值")
        values[at.astimezone(UTC)] = equity
    base = [
        ReportLinePoint(
            at=at.isoformat(), value=(equity - capital) if equity is not None else None
        )
        for at, equity in sorted(values.items())
    ]
    valid = [point for point in base if point.value is not None]
    if not valid:
        report.metrics.append(
            {"label": "收益曲线", "value": "尚无具有估值依据的策略净值"}
        )
        report.completeness = "incomplete"
        return refresh_report_identity(report)
    if len(valid) == 1:
        report.completeness = "incomplete"
        report.summary += "目前仅有一个有效估值时点，走势等待后续观测。"
    sampled = sample_points(base)
    description = (
        f"冻结分配资金 {capital:,.2f} {currency}；"
        "费用按当时账本入账；时间为 UTC；缺估值保留断点。"
    )
    report.line_charts = [
        ReportLineChart(
            title="策略累计净损益",
            unit=currency,
            description=description,
            source_count=len(base),
            points=sampled,
        ),
        ReportLineChart(
            title="策略累计收益率",
            unit="%",
            description=description,
            source_count=len(base),
            points=[
                ReportLinePoint(
                    at=point.at,
                    value=point.value / capital * 100
                    if point.value is not None
                    else None,
                )
                for point in sampled
            ],
        ),
    ]
    pnl = valid[-1].value
    assert pnl is not None
    report.metrics.extend(
        [
            {"label": "最近有效累计净损益", "value": f"{pnl:,.2f}", "unit": currency},
            {
                "label": "最近有效累计收益率",
                "value": f"{pnl / capital * 100:.2f}",
                "unit": "%",
            },
        ]
    )
    report.metrics.append({"label": "收益估值时点", "value": valid[-1].at})
    return refresh_report_identity(report)
