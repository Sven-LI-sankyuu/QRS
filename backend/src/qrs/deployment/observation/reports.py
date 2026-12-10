"""从公开交易视图选取重要子集，构建网页和飞书共用的报告。

账户数值沿用标准观察与绩效，运行说明只读取现行状态投影。
报告保留来源及日期，缺少估值或核验事实时明确标记不完整。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any

from qrs.deployment.observation.account_report import AccountReport
from qrs.deployment.observation.observation_contracts import ObservationView

KINDS = {
    "overview": "账户概览",
    "premarket": "盘前账户摘要",
    "close": "收盘快报",
    "daily": "账户日报",
    "event": "盘中事件",
    "health": "运行状态变化",
    "test": "通知接入测试",
}


def is_futures_observer(view: ObservationView) -> bool:
    """识别使用月份合约和分钟事实的期货观察报告。"""
    instruments = view.strategy.get("instruments", [])
    return bool(
        instruments and all(row.get("sec_type") == "FUT" for row in instruments)
    )


def instrument_label(instrument: dict[str, Any]) -> str:
    """保留证券旧名称，期货明确列出具体月份。"""
    symbol = str(
        instrument.get("symbol") or instrument.get("instrument_id") or "合约待确认"
    )
    if instrument.get("sec_type") == "FUT":
        month = str(instrument.get("contract_month") or "月份待确认")
        return symbol if month in symbol else f"{symbol} · {month}"
    return symbol


def report_instrument(view: ObservationView, event: dict[str, Any]) -> dict[str, Any]:
    """按已核验 conId 或合约标识关联事件，拒绝把同根相邻月份合并。"""
    instruments = [*view.strategy.get("instruments", []), *view.positions]
    con_id, instrument_id = event.get("con_id"), event.get("instrument_id")
    if con_id is not None:
        matches = [row for row in instruments if row.get("con_id") == con_id]
    elif instrument_id:
        matches = [
            row for row in instruments if row.get("instrument_id") == instrument_id
        ]
    else:
        matches = [
            row for row in instruments if row.get("symbol") == event.get("symbol")
        ]
        identities = {row.get("con_id", row.get("instrument_id")) for row in matches}
        if len(identities) > 1:
            raise ValueError("报告事件仅有同根代码，无法唯一确认具体月份")
    selected = dict(matches[0]) if matches else {}
    for key in ("sec_type", "contract_month", "multiplier"):
        value = event.get(key)
        if value is not None and selected.get(key) is not None:
            same = value == selected[key]
            if key == "multiplier":
                same = float(value) == float(selected[key])
            elif key == "contract_month":
                same = same or (
                    len(str(value)) == 6 and str(selected[key]).startswith(str(value))
                )
            if not same:
                raise ValueError("报告事件与已核验合约身份冲突")
        if value is not None:
            selected[key] = value
    selected.setdefault("symbol", event.get("symbol") or instrument_id or "合约待确认")
    if (
        "sec_type" not in selected
        and not is_futures_observer(view)
        and not any(row.get("sec_type") == "FUT" for row in instruments)
    ):
        selected["sec_type"] = "STK"
    return selected


def display(value: Any, suffix: str = "") -> str:
    """保留缺失含义并统一公开数值格式。"""
    if value is None:
        return "待确认"
    if isinstance(value, bool):
        return "允许" if value else "禁止"
    if isinstance(value, float):
        return f"{value:,.2f}{suffix}"
    return f"{value}{suffix}"


def report_session_bounds(
    view: ObservationView, session: str
) -> tuple[datetime, datetime]:
    """优先使用已核验具体合约时段，股票继续使用冻结交易所日历。"""
    import exchange_calendars as xcals
    import pandas as pd

    instance = view.instance or {}
    calendar = instance.get("calendar", view.calendar)
    timezone = instance.get("timezone", view.timezone)
    instruments = view.strategy.get("instruments", [])
    future_specs = [row for row in instruments if row.get("sec_type") == "FUT"]
    if future_specs:
        from qrs.data.instruments.futures_schedule import FuturesContractSchedule
        from qrs.data.instruments.subscription import InstrumentSubscription

        schedule = FuturesContractSchedule(
            [InstrumentSubscription.model_validate(row) for row in future_specs],
            calendar,
            timezone,
        )
        day = pd.Timestamp(session)
        return schedule.session_open(day).to_pydatetime(), schedule.session_close(
            day
        ).to_pydatetime()
    if is_futures_observer(view):
        raise ValueError("期货报告缺少已核验的具体月份交易时段")
    exchange = xcals.get_calendar(calendar)
    day = pd.Timestamp(session)
    return exchange.session_open(day).to_pydatetime(), exchange.session_close(
        day
    ).to_pydatetime()


def cash_estimate_disclosures(
    account: dict[str, Any],
) -> tuple[list[str], list[dict[str, Any]]]:
    """展示账本已核验的人工暂估来源，现金数值继续取自真实券商快照。"""
    notes, refs = [], []
    for row in account.get("cash_activity_estimates", []):
        amount = Decimal(row["amount"])
        if not amount.is_finite() or row["classification"] != "dividend":
            raise ValueError("人工暂估派息公开事实无效")
        state = row["status"]
        if state not in {"pending_broker_verification", "verified_by_broker_statement"}:
            raise ValueError("人工暂估派息核实阶段无效")
        result = (
            "待券商核实"
            if state == "pending_broker_verification"
            else "已由券商报表核实"
        )
        notes.append(f"人工暂估派息 {amount:.2f} {row['currency']}，{result}。")
        refs.append({"scope": "cash_activity_estimate", **row})
    return notes, refs


def annotate_runtime(report: AccountReport, view: ObservationView) -> AccountReport:
    """只按现行账户状态标注运行与门禁，不解释已退出的策略观察字段。"""
    if view.observation_source == "statement":
        return report
    if view.observation_source != "broker":
        raise ValueError("报告只接受标准券商或官方报表观察")
    old = next(
        (row for row in report.source_refs if row.get("scope") == "runtime_annotation"),
        None,
    )
    if old:
        report.source_refs.remove(old)
        for field, key in (("title", "title_prefix"), ("summary", "summary_prefix")):
            prefix = old[key]
            value = getattr(report, field)
            if prefix and value.startswith(prefix):
                setattr(report, field, value[len(prefix) :])
    state = getattr(view, "status_state", {})
    if state:
        gate = state["execution_gate"]["state"]
        healthy = state["health"]["status"] == "ok"
        issues = state["health"]["active_issues"]
    else:
        armed = view.health.get("armed")
        gate = "armed" if armed is True else "disarmed" if armed is False else "unknown"
        healthy = (view.health.get("broker_health") or {}).get("healthy") is True
        issues = []
    permission = {
        "armed": "已授权，仍受账户风控检查",
        "blocked": "下单受限",
        "disarmed": "下单关闭",
        "unknown": "下单权限待核验",
    }[gate]
    status = "账户观察正常" if healthy else "账户观察待检查"
    issues_text = "；".join(row["message"] for row in issues)
    notes, refs = cash_estimate_disclosures(view.account)
    prefix = (
        f"{status}；{permission}。"
        + (issues_text + "。" if issues_text else "")
        + " ".join(notes)
    )
    title_prefix = "账户观察待检查 · " if not healthy or issues else ""
    report.title = title_prefix + report.title
    report.summary = prefix + report.summary
    own = {"账户观察", "下单权限"}
    report.metrics = [
        dict(label="账户观察", value=status),
        dict(label="下单权限", value=permission),
        *[row for row in report.metrics if row["label"] not in own],
    ]
    report.source_refs = [
        row
        for row in report.source_refs
        if row.get("scope") != "cash_activity_estimate"
    ]
    report.source_refs.extend(refs)
    report.source_refs.append(
        dict(
            scope="runtime_annotation",
            title_prefix=title_prefix,
            summary_prefix=prefix,
            basis="standard_account_status",
            as_of=view.generated_at,
        )
    )
    if not healthy or issues or gate == "unknown":
        report.completeness = "incomplete"
    return report


def build_report(
    view: ObservationView,
    kind: str,
    session_date: str | None = None,
    details_url: str | None = None,
) -> AccountReport:
    """从标准账户快照构造报告骨架，收益与图表由账户绩效层补齐。"""
    if kind not in KINDS:
        raise ValueError("未知账户报告类型")
    if view.observation_source not in {"broker", "statement"}:
        raise ValueError("旧执行观察需要先离线转换")
    day = session_date or view.session_date
    if day is None:
        raise ValueError("账户报告缺少已确定交易日")
    complete = (
        view.account.get("equity") is not None
        and view.account.get("positions_complete") is True
    )
    identity = dict(
        deployment_id=view.deployment_id,
        source_sequence=view.source_sequence,
        source_digest=view.source_digest,
        kind=kind,
        session=day,
    )
    report = AccountReport(
        deployment_id=view.deployment_id,
        report_id=hashlib.sha256(
            json.dumps(identity, sort_keys=True).encode()
        ).hexdigest()[:32],
        kind=kind,
        session_date=day,
        as_of=view.as_of or view.generated_at,
        run_id=view.run_id,
        account_key=view.account_key,
        title=f"{day} · {KINDS[kind]}",
        summary="账户事实保留各自取得时刻。",
        completeness="complete" if complete else "incomplete",
        metrics=[
            dict(
                label="账户权益",
                value=view.account.get("equity"),
                unit=view.account.get("currency"),
            )
        ],
        tables=[
            dict(
                title="账户实际持仓",
                columns=["标的", "数量", "币种"],
                rows=[
                    [row["symbol"], row["quantity"], row["currency"]]
                    for row in view.positions
                ],
            )
        ],
        source_sequence=view.source_sequence,
        source_digest=view.source_digest,
        details_url=details_url,
        source_refs=[
            dict(
                scope="account_observation",
                sequence=view.source_sequence,
                digest=view.source_digest,
                as_of=view.as_of,
            )
        ],
    )
    from qrs.notifications.reports import refresh_report_identity

    return refresh_report_identity(annotate_runtime(report, view))
