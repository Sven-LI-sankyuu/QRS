"""用与回测及 Trading 页面相同的账户事实生成金融表现报告。

账户权益与当前持仓取自券商快照，历史收益与回撤按绩效查询选定的来源展示。
手工估算的累计时点和日频范围分别标记，报告保留可复核的来源摘要。
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from qrs.brokers.accounts.futures_economics import position_risk_weight
from qrs.data.instruments.calendar import session_date
from qrs.deployment.observation.account_report import AccountReport
from qrs.deployment.observation.observation_contracts import ObservationView
from qrs.deployment.observation.reports import annotate_runtime, build_report
from qrs.deployment.observation.reports import (
    report_session_bounds as report_session_bounds,
)
from qrs.notifications.reports import (
    ReportLineChart,
    ReportLinePoint,
    refresh_report_identity,
    sample_points,
)

from .deployment_performance import display_basis


def account_allocation(
    view: ObservationView,
) -> tuple[list[dict[str, Any]], str | None]:
    """按账户权益生成非负资产构成，现金及其他净资产由权益余额表达。"""
    equity = view.account.get("equity")
    if equity is None or not math.isfinite(equity) or equity <= 0:
        raise ValueError("账户资产配置需要有限正账户权益")
    if any(row.get("sec_type") == "FUT" for row in view.positions):
        return [], "期货按名义敞口展示，账户权益采用券商净值。"
    if not view.account.get("positions_complete") or any(
        row.get("weight_percent") is None for row in view.positions
    ):
        return [], "账户仓位估值不完整，资产配置图待补齐。"
    weights = [(row["symbol"], float(row["weight_percent"])) for row in view.positions]
    if any(not math.isfinite(weight) for _, weight in weights):
        raise ValueError("账户持仓权重必须为有限数值")
    total = sum(weight for _, weight in weights)
    if any(weight < 0 for _, weight in weights) or total > 100 + 1e-8:
        return [], "账户包含空头或杠杆，持仓表保留实际权重，饼图不适用。"
    rows = [
        {"label": symbol, "value": weight} for symbol, weight in weights if weight > 0
    ]
    remainder = 100 - total
    if remainder > 1e-8:
        rows.append({"label": "现金及其他净资产", "value": remainder})
    return rows, None


def instance_report(
    view: ObservationView,
    performance: dict[str, Any],
    kind: str,
    session: str | None,
    event: dict[str, Any] | None,
    details_url: str | None,
) -> AccountReport:
    """突出净值、回撤及账户仓位，并保留市场、候选和实际决策信息。"""
    report = build_report(view, kind, session, details_url)
    report.tables.extend(view.statement_tables)
    report.deployment_id = view.deployment_id
    zone = ZoneInfo((view.instance or {})["timezone"])
    as_of = datetime.fromisoformat(performance["as_of"]).astimezone(zone)
    start = datetime.fromisoformat(performance["period_start"]).astimezone(zone)
    baseline_at = datetime.fromisoformat(performance["baseline_at"]).astimezone(zone)
    day = session or session_date(
        as_of.isoformat(),
        (view.instance or {}).get("calendar", view.calendar),
        str(zone),
    )
    state = {"paused": "安排暂停", "active": "持续安排有效", "ended": "安排已结束"}[
        str(view.lifecycle)
    ]
    environment = {"paper": "模拟账户", "live": "实盘账户"}[view.environment]
    report.title = f"{day} · {view.trading_name} · {report.title.split(' · ')[-1]}"
    verified = performance["return_verified"]
    estimated = performance.get("estimated")
    estimate = (
        estimated if display_basis(performance, estimated) == "estimated" else None
    )
    report.summary = (
        f"{environment} · {state}；账户期间 "
        f"{start:%Y-%m-%d} 至 {as_of:%Y-%m-%d}。"
        f"账户数据截至 {as_of:%Y-%m-%d %H:%M:%S %Z}。"
    )
    supervision_at = datetime.fromisoformat(view.generated_at).astimezone(zone)
    if session is not None:
        report.summary += f"运行状态截至 {supervision_at:%Y-%m-%d %H:%M:%S %Z}。"
    if estimate is not None:
        estimated_at = datetime.fromisoformat(estimate["as_of"]).astimezone(zone)
        daily_scope = (
            f"{estimate['scope_start']} 至 {estimate['daily_metrics_through']}"
        )
        report.summary += (
            f"累计收益为手工估算，截至 {estimated_at:%Y-%m-%d %H:%M:%S %Z}。"
            f"日频统计覆盖 {daily_scope}。"
        )
    elif not verified:
        report.summary += (
            "当前区间的资金进出尚未核实，收益率保留缺口，已核验结果保留实际截止时间。"
        )
    if performance["missing_sessions"] and estimate is None:
        report.summary += (
            f"缺少 {len(performance['missing_sessions'])} 个交易日的账户观测。"
            "曲线保留断点。"
        )
    if event is not None:
        report.summary += (
            f" 本次判断：{event.get('symbol', '')} "
            f"{event.get('reason', event['kind'])}。"
        )
    currency = performance["currency"]
    futures = any(row.get("sec_type") == "FUT" for row in view.positions) or bool(
        view.strategy.get("instruments")
        and any(row.get("sec_type") == "FUT" for row in view.strategy["instruments"])
    )
    position_weights = [position_risk_weight(row) for row in view.positions]
    complete_weights = view.account.get("positions_complete") and all(
        value is not None for value in position_weights
    )
    known_weights = [float(value) for value in position_weights if value is not None]
    net_exposure = sum(known_weights) if complete_weights else None
    gross_exposure = (
        sum(abs(value) for value in known_weights) if complete_weights else None
    )
    if estimate is not None:
        returns = [
            {
                "label": "累计收益率（手工估算）",
                "value": f"{estimate['metrics']['total_return']:+.2f}%",
            },
            {
                "label": "日频最大回撤（手工估算）",
                "value": f"{estimate['metrics']['max_ddpercent']:.2f}%",
            },
        ]
    else:
        returns = [
            {
                "label": "累计收益率",
                "value": f"{performance['metrics']['total_return']:+.2f}%"
                if performance["metrics"]["total_return"] is not None
                else "待核对资金进出",
            },
            {
                "label": "最大回撤（已观测）",
                "value": f"{performance['observed_max_drawdown_percent']:.2f}%"
                if performance["observed_max_drawdown_percent"] is not None
                else "待核验",
            },
        ]
    total_return = (estimate or performance)["metrics"]["total_return"]
    drawdown = (
        estimate["metrics"]["max_ddpercent"]
        if estimate is not None
        else performance["observed_max_drawdown_percent"]
    )
    returns[0].update(
        key="total_return",
        raw_value=total_return,
        raw_unit="%",
        missing_reason="cash_flow_unverified" if total_return is None else None,
    )
    returns[1].update(
        key="max_ddpercent",
        raw_value=drawdown,
        raw_unit="%",
        missing_reason="unverified" if drawdown is None else None,
    )
    report.metrics = [
        {
            "label": "账户权益",
            "value": f"{performance['equity']:,.2f}",
            "unit": currency,
        },
        {
            "label": "期初权益",
            "value": f"{performance['initial_equity']:,.2f}",
            "unit": currency,
        },
        {
            "label": "收益率截至",
            "value": performance["return_session_date"] or "待核验",
        },
        *returns,
        {
            "key": "total_net_pnl",
            "raw_value": performance["pnl"],
            "raw_unit": currency,
            "missing_reason": "unverified" if performance["pnl"] is None else None,
            "label": "累计净利润",
            "value": f"{performance['pnl']:+,.2f}"
            if performance["pnl"] is not None
            else "待核验",
            "unit": currency,
        },
        {
            "key": "current_drawdown",
            "raw_value": performance["current_drawdown_percent"],
            "raw_unit": "%",
            "missing_reason": "unverified"
            if performance["current_drawdown_percent"] is None
            else None,
            "label": "当前回撤（已观测）",
            "value": f"{performance['current_drawdown_percent']:.2f}%"
            if performance["current_drawdown_percent"] is not None
            else "待核验",
        },
        {
            "key": "net_exposure",
            "raw_value": net_exposure,
            "raw_unit": "%",
            "missing_reason": "valuation_missing" if net_exposure is None else None,
            "label": "名义净敞口" if futures else "持仓净仓位",
            "value": f"{net_exposure:.2f}%"
            if net_exposure is not None
            else "估值待补齐",
        },
        {
            "key": "gross_exposure",
            "raw_value": gross_exposure,
            "raw_unit": "%",
            "missing_reason": "valuation_missing" if gross_exposure is None else None,
            "label": "名义总敞口" if futures else "证券总敞口",
            "value": f"{gross_exposure:.2f}%"
            if gross_exposure is not None
            else "估值待补齐",
        },
        {"label": "持仓标的数", "value": str(performance["position_count"])},
        *[
            {"label": f"{code} 现金", "value": f"{amount:,.2f}", "unit": code}
            for code, amount in sorted(performance["cash_by_currency"].items())
        ],
        *(
            [
                {
                    "label": "初始保证金",
                    "value": f"{view.account['initial_margin']:,.2f}"
                    if view.account.get("initial_margin") is not None
                    else "券商未提供",
                    "unit": currency,
                },
                {
                    "label": "维持保证金",
                    "value": f"{view.account['maintenance_margin']:,.2f}"
                    if view.account.get("maintenance_margin") is not None
                    else "券商未提供",
                    "unit": currency,
                },
                {
                    "label": "可用资金",
                    "value": f"{view.account['available_funds']:,.2f}"
                    if view.account.get("available_funds") is not None
                    else "券商未提供",
                    "unit": currency,
                },
            ]
            if futures
            else []
        ),
    ]
    report.tables[0] = {
        "column_keys": [
            "instrument",
            "quantity",
            "price",
            "exposure" if futures else "market_value",
            "weight_percent",
            "unrealized_pnl",
            "currency",
        ],
        "raw_rows": [
            [
                row["symbol"],
                row["quantity"],
                row.get("price"),
                row.get(
                    "notional_exposure"
                    if row.get("sec_type") == "FUT"
                    else "market_value"
                ),
                position_risk_weight(row),
                row.get("unrealized_pnl"),
                row["currency"],
            ]
            for row in view.positions
        ],
        "title": "账户实际持仓",
        "columns": [
            "合约／证券",
            "数量",
            "现价",
            "名义敞口／市值",
            "敞口／账户权益",
            "浮动损益",
            "币种",
        ]
        if futures
        else ["标的", "数量", "现价", "原币市值", "账户仓位", "浮动损益", "币种"],
        "rows": [
            [
                (
                    f"{row['symbol']} · {row.get('contract_month') or '月份待确认'}"
                    if row.get("sec_type") == "FUT"
                    and str(row.get("contract_month")) not in row["symbol"]
                    else row["symbol"]
                ),
                f"{row['quantity']:,.0f} 手"
                if row.get("sec_type") == "FUT"
                else f"{row['quantity']:,.2f}",
                f"{row['price']:,.2f}" if row.get("price") is not None else "待估值",
                f"{row['notional_exposure']:,.2f}"
                if row.get("sec_type") == "FUT"
                and row.get("notional_exposure") is not None
                else "待核验敞口"
                if row.get("sec_type") == "FUT"
                else f"{row['market_value']:,.2f}"
                if row.get("market_value") is not None
                else "待估值",
                f"{position_risk_weight(row):.2f}%"
                if position_risk_weight(row) is not None
                else "待估值",
                f"{row['unrealized_pnl']:+,.2f}"
                if row.get("unrealized_pnl") is not None
                else "待确认",
                row["currency"],
            ]
            for row in view.positions
        ],
    }
    report.chart, allocation_note = account_allocation(view)
    report.chart_measure = "equity_percent"
    report.chart_unit = "%"
    report.chart_missing_reason = allocation_note
    report.chart_title = "账户资产配置（占账户权益）"
    if allocation_note:
        report.summary += allocation_note
    report.source_refs += [
        {
            "scope": "deployment",
            "deployment_id": view.deployment_id,
            "revision": performance["revision"],
            "watermarks": view.source_watermarks,
        }
    ]
    if estimate is None:
        points = performance["points"]
        source_count = performance["source_count"]
        description = (
            f"期初快照 {baseline_at:%Y-%m-%d %H:%M:%S %Z}。缺少观测的日期留空。"
        )
        drawdown_description = "按剔除资金进出的收益路径高点计算。"
        path_title = "累计收益率"
        drawdown_title = "回撤"
    else:
        points = estimate["daily_points"]
        source_count = len(points)
        description = f"手工估算日频记录，{daily_scope}。"
        drawdown_description = description
        path_title = "日频累计收益率（手工估算）"
        drawdown_title = "回撤（手工估算）"
        report.source_refs.append(
            {
                "scope": "manual_estimate",
                "deployment_id": view.deployment_id,
                "source_sha256": estimate["provenance"]["source_sha256"],
                "as_of": estimate["as_of"],
                "daily_start": estimate["scope_start"],
                "daily_through": estimate["daily_metrics_through"],
            }
        )
    first = ReportLineChart(
        title=path_title,
        unit="%",
        description=description,
        source_count=source_count,
        baseline=0,
        decimals=2,
        points=sample_points(
            [
                ReportLinePoint(
                    at=point["at"],
                    value=point["return_percent"],
                )
                for point in points
            ]
        ),
    )
    report.line_charts = [
        first,
        ReportLineChart(
            title=drawdown_title,
            unit="%",
            baseline=0,
            decimals=2,
            description=drawdown_description,
            source_count=source_count,
            points=sample_points(
                [
                    ReportLinePoint(at=point["at"], value=point["drawdown_percent"])
                    for point in points
                ]
            ),
        ),
    ]
    report.completeness = (
        "incomplete"
        if performance["missing_sessions"]
        or not verified
        or (allocation_note and not futures)
        else report.completeness
    )
    return refresh_report_identity(annotate_runtime(report, view))
