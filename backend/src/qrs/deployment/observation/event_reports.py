"""从已发布事实生成简短的交易事件与运行状态通知。

即时消息保存事件时间、动作、数量、价格和来源，完整账户曲线及持仓留给周期报告。
本模块只组织已有事实，不连接券商，不把策略判断描述成订单或成交。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from qrs.deployment.observation.account_report import AccountReport
from qrs.deployment.observation.observation_contracts import ObservationView
from qrs.notifications.reports import refresh_report_identity

from .reports import annotate_runtime, display, instrument_label, report_instrument

EVENT_TITLES = {
    "decision": "策略决策",
    "market_state_changed": "市场状态变化",
    "execution": "成交确认",
    "fee": "费用确认",
    "order": "订单状态",
    "order_submitted": "订单已提交",
    "intent_result": "交易意图结果",
    "runner_failure": "交易运行故障",
    "broker_failure": "券商连接故障",
    "market_failure": "行情故障",
    "health_state_changed": "运行状态变化",
}
HEALTH_LABELS = {
    "healthy": "正常",
    "starting": "启动中",
    "unknown": "待确认",
    "active": "持续交易",
    "paused": "交易暂停",
    "ended": "已结束",
    "waiting": "等待交易时段",
    "stale": "观察数据已过期",
    "degraded": "存在故障",
    "stopped": "已停止",
    "historical": "历史运行",
}


def build_notice(
    view: ObservationView,
    kind: str,
    event: dict[str, Any] | None = None,
    details_url: str | None = None,
) -> AccountReport:
    """生成单次动作的精简报告，事件原文随来源保留，账户估值不混作事件时间。"""
    if kind not in {"event", "health"}:
        raise ValueError("即时通知仅接受事件或运行状态")
    event = event or {
        "kind": "health_state_changed",
        "recorded_at": view.generated_at,
        "reason": "运行状态变化",
    }
    if kind == "event" and event.get("order_context"):
        from .order_action_reports import order_action_report

        return order_action_report(view, event, details_url)
    at = (
        event.get("decision_at")
        or event.get("broker_at")
        or event.get("at")
        or event["recorded_at"]
    )
    zone = ZoneInfo((view.instance or {}).get("timezone", view.timezone))
    happened_at = datetime.fromisoformat(at)
    if happened_at.tzinfo is None:
        raise ValueError("通知事件时间必须包含时区")
    local = happened_at.astimezone(zone)
    event_kind = event["kind"]
    title = EVENT_TITLES.get(event_kind, "交易事件")
    environment = {"paper": "模拟账户", "live": "实盘账户"}[view.environment]
    mode = "订单发送开启，仍受风控约束" if view.health["execute"] else "订单发送关闭"
    metrics: list[dict[str, Any]] = [
        {"label": "事件时间", "value": local.strftime("%Y-%m-%d %H:%M:%S %Z")},
        {"label": "运行模式", "value": mode},
    ]
    symbol = event.get("symbol") or event.get("instrument_id")
    order = (
        next(
            (
                row
                for row in view.orders
                if row.get("intent_id") == event.get("intent_id")
            ),
            {},
        )
        if event.get("intent_id")
        else {}
    )
    symbol = symbol or order.get("instrument_id")
    instrument = report_instrument(view, {**order, **event, "symbol": symbol})
    future = instrument.get("sec_type") == "FUT"
    if symbol or instrument.get("symbol") != "合约待确认":
        metrics.append(
            {
                "label": "合约"
                if future
                else "证券"
                if instrument.get("sec_type") == "STK"
                else "标的",
                "value": instrument_label(instrument)
                if future
                else str(symbol).removesuffix(".SMART"),
            }
        )
    summary = f"{environment}；{event.get('reason') or title}。"
    if event_kind == "decision" and event.get("decision") == "accepted":
        summary += "策略判断接受入场；订单与成交以券商后续回报为准。"
    if event_kind == "decision" and event.get("decision") in {
        "entry_trigger_budget_rejected",
        "entry_price_tick_unavailable",
    }:
        summary += (
            "策略初步通过定仓后，成交预算或价格刻度检查拒绝；"
            "未生成下单意图，未形成券商订单或成交。"
        )
    if event_kind == "execution":
        summary += "券商已确认本笔成交。"
    if event.get("severity") == "error":
        metrics.append({"label": "严重级别", "value": "严重"})
    if event.get("module"):
        metrics.append({"label": "故障模块", "value": str(event["module"])})
    if event.get("occurred_at"):
        metrics.append({"label": "故障发生时间", "value": str(event["occurred_at"])})
    if event.get("error_type"):
        metrics.append({"label": "故障原因类型", "value": str(event["error_type"])})
    if event.get("impact"):
        metrics.append({"label": "影响", "value": str(event["impact"])})
    fields = {
        "side": "方向",
        "quantity": "数量",
        "price": "成交价",
        "commission": "佣金",
        "currency": "币种",
        "status": "订单状态",
        "filled": "已成交数量",
        "remaining": "剩余数量",
        "sizing_volume": "计划股数",
        "sizing_entry_price": "定仓参考价",
        "sizing_risk_per_share": "计划每股风险",
        "pause_sessions_remaining": "剩余暂停交易日",
        "consecutive_losses": "连续亏损次数",
    }
    if future:
        fields.update(
            quantity="手数",
            filled="已成交手数",
            remaining="剩余手数",
            sizing_volume="计划手数",
            sizing_risk_per_share="原始单位风险",
        )
    elif instrument.get("sec_type") != "STK":
        fields.update(sizing_volume="计划数量", sizing_risk_per_share="原始单位风险")
    for field, label in fields.items():
        if event.get(field) is not None:
            value = event[field]
            if field == "side":
                value = {
                    "buy": "买入",
                    "sell": "卖出",
                    "BOT": "买入",
                    "SLD": "卖出",
                }.get(value, value)
            metrics.append({"label": label, "value": display(value)})
    for field, label in {
        "quantity": "委托数量",
        "limit_price": "委托限价",
        "side": "委托方向",
    }.items():
        if order.get(field) is not None and event.get(field) is None:
            metrics.append({"label": label, "value": display(order[field])})
    market = view.strategy.get("market")
    missing_context = bool(
        market and datetime.fromisoformat(market["available_at"]) > happened_at
    )
    if missing_context:
        market = None
        summary += "该事件时点的市场背景未完整归档。"
    if event_kind == "market_state_changed":
        before, after = event["previous_state"], event["current_state"]
        metrics.extend(
            [
                {
                    "label": "开仓许可",
                    "value": " → ".join(
                        display(state["allow_new_entries"]) for state in (before, after)
                    ),
                },
                {
                    "label": "风险倍率",
                    "value": " → ".join(
                        str(state["risk_multiplier"]) for state in (before, after)
                    ),
                },
            ]
        )
    if event_kind in {"decision", "market_state_changed"} and market:
        metrics.extend(
            [
                {
                    "label": "市场强势比例",
                    "value": f"{float(market['strong_breadth']) * 100:.2f}%",
                },
                {
                    "label": "市场规则开仓许可",
                    "value": display(market["allow_new_entries"]),
                },
                {"label": "市场数据日期", "value": str(market["session_date"])[:10]},
            ]
        )
    tables: list[dict[str, Any]] = []
    if kind == "health":
        metrics.append(
            {
                "label": "当前状态",
                "value": HEALTH_LABELS.get(
                    view.health["status"], view.health["status"]
                ),
            }
        )
        tables = [
            {
                "title": "异常详情",
                "columns": ["服务", "状态", "说明"],
                "rows": [
                    [
                        name,
                        row["state"],
                        row.get("message") or row.get("error_type") or "健康检查未通过",
                    ]
                    for name, row in view.health["services"].items()
                    if not row["healthy"]
                ],
            }
        ]
        observer = view.health.get("observer")
        if observer and not observer["healthy"]:
            tables[0]["rows"].append(
                [
                    "观察服务",
                    observer["state"],
                    observer.get("error_type") or "观察心跳未通过检查",
                ]
            )
        tables = [table for table in tables if table["rows"]]
    from qrs.data.instruments.calendar import session_date

    report = AccountReport(
        deployment_id=view.deployment_id,
        report_id="pending",
        kind=kind,
        session_date=session_date(at, view.calendar, view.timezone),
        as_of=at,
        run_id=view.run_id,
        account_key=view.account_key,
        title=f"{local:%Y-%m-%d} · {view.trading_name or view.strategy_id} · {title}"
        + (f" · {instrument_label(instrument)}" if future else ""),
        summary=summary,
        completeness="incomplete"
        if tables or missing_context or event.get("severity") == "error"
        else "complete",
        metrics=metrics,
        tables=tables,
        source_sequence=view.source_sequence,
        source_digest=view.source_digest,
        details_url=details_url,
        source_refs=[{"scope": "notification_event", "event": event}],
    )
    if kind == "health":
        report = annotate_runtime(report, view)
    return refresh_report_identity(report)
