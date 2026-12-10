"""为订单报告保存决定前的分钟价格窗口与委托参考线。

只消费同一 Run 已发布的行情记录，同时限制事件序号、行情时刻和实际记录时刻。
报告保存完整窗口、缺口和来源摘要，后续发送不查询外部行情、不补画未来价格。
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from qrs.deployment.observation.account_report import AccountReport
from qrs.notifications.reports import (
    ReportLineChart,
    ReportLinePoint,
    refresh_report_identity,
)


def add_order_price_chart(
    report: AccountReport,
    event: dict[str, Any],
    rows: list[dict[str, Any]],
    timezone: str,
) -> AccountReport:
    """冻结最近九十分钟的真实分钟收盘价，空档明确断线。"""
    context = event["order_context"]
    intent = context["intent"]
    cutoff = datetime.fromisoformat(intent["decision_at"])
    checked = datetime.fromisoformat(context["checked_at"])
    if cutoff.tzinfo is None or checked.tzinfo is None:
        raise ValueError("订单价格窗口缺少决定或检查时区")
    cutoff = min(cutoff, checked)
    through = cutoff.replace(second=0, microsecond=0)
    start = through - timedelta(minutes=89)
    prices: dict[datetime, dict[str, Any]] = {}
    for row in rows:
        if row["instrument_id"] != intent["instrument_id"]:
            raise ValueError("订单价格窗口包含其他证券")
        at = datetime.fromisoformat(row["at"])
        recorded = datetime.fromisoformat(row["recorded_at"])
        if at.tzinfo is None or recorded.tzinfo is None:
            raise ValueError("行情记录缺少时区")
        if (
            row["source_sequence"] >= context["source_sequence"]
            or not start <= at <= through
            or recorded > cutoff
        ):
            continue
        value = row["price"]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or at.second
            or at.microsecond
        ):
            raise ValueError("订单价格窗口包含无效分钟价格")
        if at in prices and prices[at]["price"] != value:
            raise ValueError("同一决定前的同分钟价格不一致")
        prices[at] = row
    selected = [prices[at] for at in sorted(prices)]
    evidence = {
        "scope": "order_price_window",
        "run_id": intent["run_id"],
        "instrument_id": intent["instrument_id"],
        "before_sequence": context["source_sequence"],
        "cutoff": cutoff.isoformat(),
        "start": start.isoformat(),
        "source_count": len(selected),
        "state": "available" if len(selected) >= 2 else "insufficient",
        "rows_sha256": hashlib.sha256(
            json.dumps(
                selected, ensure_ascii=False, sort_keys=True, allow_nan=False
            ).encode()
        ).hexdigest(),
        "records": [
            {
                key: row[key]
                for key in (
                    "at",
                    "recorded_at",
                    "price",
                    "source_sequence",
                    "source_digest",
                )
            }
            for row in selected
        ],
    }
    report.source_refs.append(evidence)
    if len(selected) < 2:
        report.metrics.append({"label": "价格图", "value": "决定前分钟记录不足"})
        return refresh_report_identity(report)
    currency = context["instrument"].get("currency") or context["before"]["currency"]
    entry = (context.get("decision") or {}).get("entry_context") or {}
    levels = []
    trigger = intent.get("stop_price")
    limit = intent.get("limit_price")
    if trigger is not None:
        levels.append(
            {
                "label": "保护价"
                if intent["purpose"] == "protective_stop"
                else "触发价",
                "value": trigger,
                "kind": "stop" if intent["purpose"] == "protective_stop" else "entry",
            }
        )
    if limit is not None and limit != trigger:
        levels.append({"label": "限价", "value": limit, "kind": "limit"})
    if entry.get("initial_stop") is not None and intent["purpose"] == "entry":
        levels.append(
            {"label": "初始保护价", "value": entry["initial_stop"], "kind": "stop"}
        )
    last_at = max(prices)
    local = last_at.astimezone(ZoneInfo(timezone))
    age = (cutoff - last_at).total_seconds()
    evidence["last_price_at"] = last_at.isoformat()
    evidence["age_seconds"] = age
    evidence["state"] = "stale" if age > 120 else "available"
    report.metrics.append(
        {
            "label": "最近价格",
            "value": f"{prices[last_at]['price']:g} {currency} · {local:%m-%d %H:%M %Z}"
            + (" · 行情已过期" if age > 120 else ""),
        }
    )
    first = min(prices)
    count = int((through - first).total_seconds() // 60) + 1
    report.line_charts = [
        ReportLineChart(
            title="近期价格 · 1 分钟",
            unit=currency,
            description=(
                f"{local:%m-%d} · {first.astimezone(ZoneInfo(timezone)):%H:%M}"
                f"–{through.astimezone(ZoneInfo(timezone)):%H:%M %Z}"
            ),
            timezone=timezone,
            source_count=len(prices),
            points=[
                ReportLinePoint(
                    at=(first + timedelta(minutes=i)).isoformat(),
                    value=prices.get(first + timedelta(minutes=i), {}).get("price"),
                )
                for i in range(count)
            ],
            reference_lines=levels,
        )
    ]
    return refresh_report_identity(report)
