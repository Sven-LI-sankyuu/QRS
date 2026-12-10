"""把固定原件集合的完整账户历史加入既有总览报告，不改变策略绩效起点。"""

from __future__ import annotations

from typing import Any

import exchange_calendars as xcals

from qrs.brokers.adapters.ibkr.flex_account import adapt_activity
from qrs.brokers.adapters.ibkr.statements import merge_net_assets
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment
from qrs.deployment.observation.account_report import AccountReport
from qrs.notifications.reports import (
    ReportLineChart,
    ReportLinePoint,
    sample_points,
)

from .statement_sources import load_activity


def add_statement_history(
    report: AccountReport,
    settings: Settings,
    instance: Deployment,
    sources: list[dict[str, str]],
) -> None:
    """只供开户以来总览使用；曲线和财务表均来自同一已验账原件集合。"""
    activity = load_activity(settings, instance, sources)
    parsed = adapt_activity(activity, instance.calendar)
    start = parsed["fromDate"]
    rows = [
        row
        for row in parsed["snapshots"]
        if row["account"]["report_date"].replace("-", "") >= start
    ]
    points = [
        ReportLinePoint(at=row["at"], value=row["account"]["equity"]) for row in rows
    ]
    report.line_charts.append(
        ReportLineChart(
            title="账户历史净资产",
            unit=instance.currency,
            description="",
            source_count=len(points),
            points=sample_points(points),
            timezone=instance.timezone,
        )
    )
    report.tables.extend(
        [
            dict(
                title="历史日终净资产",
                columns=[
                    "日期",
                    f"净资产（{instance.currency}）",
                    "现金",
                    "股票",
                    "应计股息",
                    "应计利息",
                    "持仓项数",
                ],
                rows=[
                    [
                        nav.day.isoformat(),
                        str(nav.total),
                        str(nav.cash),
                        str(nav.stock),
                        str(nav.dividends),
                        str(nav.interest),
                        str(len(nav.positions)) if nav.positions is not None else "—",
                    ]
                    for nav in merge_net_assets(activity.periods)
                    if nav.day >= activity.periods[0].start
                ],
            ),
            *parsed["tables"],
        ]
    )
    report.source_refs.extend(
        [dict(scope="account-statement", **source) for source in sources]
    )


def coverage_summary(parsed: dict[str, Any], calendar: str) -> dict[str, Any]:
    """核对账户报告区间内应有交易日，真实休市报表仍保留在报告日集合。"""
    from datetime import datetime

    start, end = [
        datetime.strptime(parsed[key], "%Y%m%d").date().isoformat()
        for key in ("fromDate", "toDate")
    ]
    expected = {
        day.date().isoformat()
        for day in xcals.get_calendar(calendar).sessions_in_range(start, end)
    }
    actual = set(parsed["report_dates"])
    return dict(
        from_date=start,
        to_date=end,
        reporting_days=len(actual),
        missing_sessions=sorted(expected - actual),
        extra_report_days=sorted(actual - expected),
    )
