"""将已提交事务的订单决定及券商后续回报组织成同一层次的业务通知。

顶部说明资产、方向与执行结果，正文依次给出依据、委托计划和实际仓位。
计划只表达全部成交的条件结果，提交、受理及成交各依赖自己的已归档事实。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from qrs.data.instruments.calendar import session_date
from qrs.deployment.observation.account_report import AccountReport
from qrs.deployment.observation.observation_contracts import ObservationView
from qrs.notifications.reports import refresh_report_identity
from qrs.strategy.reporting import reporting_adapter

from .reports import instrument_label, report_instrument

RISK_REASONS = {
    "max_order_notional": "超过单笔金额上限",
    "max_daily_buy_notional": "超过当日买入上限",
    "max_strategy_market_value": "超过策略持仓金额上限",
    "virtual_cash": "可用策略现金不足",
    "stale_quote": "报价已过期",
    "broker_position": "可卖持仓不足",
    "minimum_available_funds": "可用资金低于保留额度",
    "negative_settled_cash": "结算现金为负",
    "settled_cash": "结算现金不足",
    "max_account_drawdown": "达到整账户回撤限制",
    "max_account_daily_loss": "达到当日亏损限制",
    "max_account_gross_exposure": "超过整账户敞口上限",
    "max_account_position_value": "超过单一资产仓位上限",
    "entry_expired": "入场有效期已结束",
    "strategy_decision_expired": "本次决策已过期",
    "deployment_paused": "交易安排已暂停",
    "observation_only_not_executable": "当前合约仅允许观察",
    "intent_not_active": "委托不在有效期内",
}
ORDER_STATUS = {
    "PendingSubmit": "等待券商受理",
    "ApiPending": "等待券商受理",
    "PreSubmitted": "券商已受理，等待触发",
    "Submitted": "券商已受理",
    "Filled": "券商报告全数成交",
    "Cancelled": "已撤单",
    "ApiCancelled": "已撤单",
    "Inactive": "订单已失效",
    "Rejected": "券商拒单",
    "PendingCancel": "撤单处理中",
}


def number(value: Any, unit: str = "") -> str:
    """统一数量与价格的紧凑表示，未知值不填零。"""
    if value is None:
        return "未记录"
    text = f"{float(value):,.4f}".rstrip("0").rstrip(".")
    return f"{text} {unit}".strip()


def order_action_report(
    view: ObservationView, event: dict[str, Any], details_url: str | None
) -> AccountReport:
    """从单笔动作的冻结上下文构造报告，禁止使用当前订单开关解释历史决定。"""
    context = event["order_context"]
    if context["schema_version"] != "1.0":
        raise ValueError("订单通知上下文版本不受支持")
    intent, risk = context["intent"], context.get("risk", {})
    decision = context.get("decision") or {}
    entry = decision.get("entry_context") or {}
    instrument = report_instrument(view, {**context["instrument"], **intent})
    # 上下文中的已核实合约事实优先，旧视图只用于补充显示名称。
    instrument.update(context["instrument"])
    future = instrument.get("sec_type", instrument.get("secType")) == "FUT"
    unit = "手" if future else "股"
    currency = instrument.get("currency") or context["before"].get("currency") or ""
    symbol = (
        instrument_label(instrument)
        if future
        else intent["instrument_id"].removesuffix(".SMART")
    )
    side = {"buy": "买入", "sell": "卖出"}[intent["side"]]
    action = {"submit": f"{side}计划", "replace": "修改委托", "cancel": "撤单决定"}[
        intent["action"]
    ]
    if intent["purpose"] == "protective_stop" and intent["action"] == "submit":
        action = "保护止损"
    outcome = context["outcome"]
    status = {
        "switch_off": "未提交 · 总开关关闭",
        "disarmed": "未提交 · 执行未授权",
        "submitted": "已提交 · 等待券商确认",
        "risk_rejected": "未提交 · 风控未通过",
        "not_sent": "未提交",
        "scheduled": "等待生效",
    }.get(outcome)
    tone = "blue"
    if outcome == "risk_rejected":
        status += " · " + RISK_REASONS.get(risk.get("reason"), str(risk.get("reason")))
        tone = "orange"
    elif outcome == "execution":
        filled = context.get("filled_quantity")
        status = (
            "全部成交"
            if filled is not None and filled >= intent["quantity"]
            else "部分成交"
        )
        action, tone = f"{side}成交", "green"
    elif outcome == "order_update":
        raw_status = context.get("order_status")
        status = ORDER_STATUS.get(raw_status, str(raw_status))
        action = "委托进展"
        if raw_status in {"Rejected", "Inactive"}:
            tone = "orange"
    if status is None:
        raise ValueError(f"未知订单通知结果：{outcome}")
    at = (
        event.get("broker_at") or event["recorded_at"]
        if outcome in {"execution", "order_update"}
        else intent["decision_at"]
    )
    local = datetime.fromisoformat(at).astimezone(ZoneInfo(view.timezone))
    amount = risk.get("order_notional")
    plan = [["委托数量", number(intent["quantity"], unit)]]
    order_type = {"market": "市价", "limit": "限价", "stop": "止损触发"}[
        intent["order_type"]
    ]
    if intent["order_type"] == "stop" and intent.get("limit_price") is not None:
        order_type = "止损限价"
    plan.append(["委托类型", order_type])
    for field, label in (("stop_price", "触发价"), ("limit_price", "委托限价")):
        if intent.get(field) is not None:
            plan.append([label, number(intent[field], currency)])
    if amount is not None and amount > 0:
        plan.append(
            ["计划名义金额" if future else "计划金额", number(amount, currency)]
        )
    if entry.get("initial_stop") is not None:
        plan.append(["初始保护价", number(entry["initial_stop"], currency)])
    stop, limit = entry.get("initial_stop"), intent.get("limit_price")
    if stop is not None and limit is not None and intent["side"] == "buy":
        if float(limit) > 0:
            distance = max(0, float(limit) - float(stop)) / float(limit) * 100
            plan.append(["限价至保护价距离", f"{distance:.2f}%"])
        multiplier = instrument.get("multiplier", 1 if not future else None)
        if multiplier is not None:
            price_risk = (
                max(0, float(limit) - float(stop))
                * intent["quantity"]
                * float(multiplier)
            )
            plan.append(["限价至止损价差金额", number(price_risk, currency)])
    if decision.get("sizing_equity") is not None:
        plan.append(["定仓权益", number(decision["sizing_equity"], currency)])
    if context["before"].get("available_funds") is not None:
        plan.append(
            [
                "决定前可用资金",
                number(
                    context["before"]["available_funds"], context["before"]["currency"]
                ),
            ]
        )
    expiry = datetime.fromisoformat(intent["expires_at"]).astimezone(
        ZoneInfo(view.timezone)
    )
    plan.append(["有效至", expiry.strftime("%m-%d %H:%M:%S %Z")])
    before, after = context["before"], context["after"]
    quantity, remaining = before["quantity"], context.get("quantity_to_fill")
    target = None
    if quantity is not None and remaining is not None:
        target = quantity + (1 if intent["side"] == "buy" else -1) * remaining
    holdings = [
        ["决定前实际持仓", number(quantity, unit)],
        ["全部成交后计划持仓", number(target, unit)],
        ["本次处理后实际持仓", number(after["quantity"], unit)],
    ]
    if outcome == "execution":
        holdings.insert(
            0,
            [
                "本次成交",
                f"{number(event['quantity'], unit)} × "
                f"{number(event['price'], currency)}",
            ],
        )
        holdings.insert(
            1,
            [
                "累计成交",
                f"{number(context.get('filled_quantity'), unit)} / "
                f"{number(intent['quantity'], unit)}",
            ],
        )
    rationale = reporting_adapter(view.strategy_id).order_rationale(context)
    metrics = [
        {
            "label": "账户",
            "value": f"{view.trading_name or view.strategy_id} · "
            f"{'模拟' if view.environment == 'paper' else '实盘'}",
        },
        {"label": "决定时下单开关", "value": "开启" if context["execute"] else "关闭"},
        {"label": "账户风控", "value": "通过" if risk.get("accepted") else "未通过"},
        {"label": "时间", "value": local.strftime("%m-%d %H:%M:%S %Z")},
    ]
    report = AccountReport(
        deployment_id=view.deployment_id,
        report_id="pending",
        kind="event",
        session_date=session_date(at, view.calendar, view.timezone),
        as_of=at,
        run_id=intent["run_id"],
        account_key=view.account_key,
        title=f"{action} · {symbol}",
        summary=status,
        completeness="complete"
        if quantity is not None and after["quantity"] is not None
        else "incomplete",
        metrics=metrics,
        tables=[
            {
                "title": "决策依据",
                "columns": ["依据"],
                "rows": [[line] for line in rationale],
            },
            {"title": "委托计划", "columns": ["项目", "计划"], "rows": plan},
            {"title": "仓位", "columns": ["状态", "数量"], "rows": holdings},
        ],
        source_sequence=event["source_sequence"],
        source_digest=event["source_digest"],
        details_url=details_url,
        source_refs=[
            {"scope": "notification_event", "event": event},
            {"scope": "order_action", "intent_id": intent["intent_id"], "tone": tone},
        ],
    )
    return refresh_report_identity(report)
