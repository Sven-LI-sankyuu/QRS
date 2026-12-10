"""从公开交易视图选取重要子集，构建网页和飞书共用的报告。

所有数值沿用观察视图，报告只选择与排版；持仓表、市场判断、候选和近期决策
均保留来源及日期。估值或服务状态不足时明确标记不完整。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from qrs.data.instruments.calendar import session_date as trading_session_date
from qrs.deployment.observation.observation_contracts import ObservationView
from qrs.notifications.reports import TradingReport

KINDS = {
    "overview": "运行概览",
    "premarket": "盘前计划",
    "close": "收盘快报",
    "daily": "日线资料更新",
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


def annotate_runtime(report: TradingReport, view: ObservationView) -> TradingReport:
    """标出实际执行、输入版本和数据时效，重复调用保持同一报告内容。"""
    import exchange_calendars as xcals
    import pandas as pd

    if view.observation_source == "statement":
        return report

    previous = next(
        (row for row in report.source_refs if row.get("scope") == "runtime_annotation"),
        None,
    )
    if previous:
        report.source_refs.remove(previous)
        for field, key in (("title", "title_prefix"), ("summary", "summary_prefix")):
            prefix = previous[key]
            value = getattr(report, field)
            if value.startswith(prefix):
                setattr(report, field, value[len(prefix) :])

    status = view.health["status"]
    futures_only = is_futures_observer(view)
    labels = {
        "healthy": "策略运行正常" if view.health["execute"] else "行情观察中，订单关闭",
        "starting": "策略启动中",
        "calculating": "正在计算下一分钟",
        "closing": "收盘核对中",
        "outside_session": "休市等待",
        "unknown": "策略状态待确认",
        "waiting": "等待交易时段",
        "stopped": "策略已停止",
        "degraded": "策略运行故障",
        "stale": "策略状态已过期",
        "historical": "历史运行",
        "paused": "策略已暂停",
        "ended": "策略已结束",
    }
    calendar = xcals.get_calendar((view.instance or {}).get("calendar", view.calendar))
    day = pd.Timestamp(report.session_date)
    label = labels.get(status, "策略状态待确认")
    preopen = view.health.get("preopen") or {}
    entry_proof = view.health.get("entry_input") or {}
    if (
        status == "starting"
        and view.health.get("runtime_fresh") is True
        and not view.health.get("issues")
        and (view.health.get("preparation") or {}).get("stage") == "preopen_waiting"
        and preopen.get("phase") == "waiting"
        and preopen.get("target_session") == report.session_date
        and preopen.get("history_completed_at")
        and preopen.get("strategy_prepared_at")
        and entry_proof.get("state") == "ready"
        and entry_proof.get("target_session") == report.session_date
    ):
        opened, _ = report_session_bounds(view, report.session_date)
        observed = datetime.fromisoformat(view.generated_at)
        if observed < opened:
            zone = ZoneInfo((view.instance or {}).get("timezone", view.timezone))
            local_open = opened.astimezone(zone)
            label = f"盘前就绪，等待开盘（{local_open:%H:%M %Z}）"
    if status == "outside_session" and report.kind == "premarket":
        label = "等待交易时段"
        if calendar.is_session(day):
            opened, _ = report_session_bounds(view, report.session_date)
            zone = ZoneInfo((view.instance or {}).get("timezone", view.timezone))
            local_open = opened.astimezone(zone)
            observed = datetime.fromisoformat(view.generated_at).astimezone(zone)
            if observed.date() == local_open.date() and observed < local_open:
                label = f"盘前等待开盘（{local_open:%H:%M %Z}）"
        for row in report.metrics:
            if row["label"] == "服务状态":
                row["value"] = label
    last_minute = view.health.get("last_strategy_minute") or "尚无完成记录"
    notes = [f"{label}；最后策略计算：{last_minute}。"]
    metrics = [
        {"label": "策略运行状态", "value": label},
        {"label": "最后策略计算", "value": last_minute},
        {
            "label": "下单权限",
            "value": "已启用" if view.health["execute"] else "关闭",
        },
    ]
    market = view.strategy.get("market")
    prepared = view.strategy.get("prepared")
    entry = view.health.get("entry_input")
    prepared_market = (prepared or {}).get("market")
    expected = calendar.date_to_session(day, direction="previous")
    if report.kind != "daily" and calendar.is_session(day):
        expected = calendar.previous_session(expected)
    pending_consumption = bool(
        status in {"waiting", "starting"}
        and entry
        and entry.get("state") == "blocked"
        and entry.get("reason_kind", str(entry.get("reason", "")).rsplit("_", 1)[-1])
        == "missing"
        and prepared_market
        and str(prepared_market["session_date"])[:10] == entry["source_session"]
        and entry["source_session"] == str(expected.date())
    )
    if report.kind in {"premarket", "daily"} and prepared is not None:
        market = prepared["market"]
    if futures_only and report.kind in {"premarket", "daily"}:
        metrics.append({"label": "策略输入状态", "value": "使用冻结月份资格及券商行情"})
    elif report.kind in {"premarket", "daily"}:
        if entry is None:
            value = "当前记录缺少输入消费证明"
        elif entry["state"] == "ready":
            value = "盘前日包已消费并核验"
            notes.append(
                f"目标交易日 {entry['target_session']}，已消费日包第 "
                f"{entry['revision_sequence']} 版。"
            )
        elif entry["state"] == "blocked":
            value = (
                "盘前日包已准备，等待本次运行消费"
                if pending_consumption
                else "盘前日包校验失败"
                if entry.get(
                    "reason_kind", str(entry.get("reason", "")).rsplit("_", 1)[-1]
                )
                == "invalid"
                else "尚缺本次运行的盘前日包消费证明"
            )
            notes.append(
                f"目标交易日 {entry['target_session']}，本次运行尚无已核验的消费记录。"
            )
        else:
            raise ValueError(f"无法识别报告的盘前输入状态：{entry['state']}")
        metrics.append({"label": "策略输入状态", "value": value})
    fresh = False
    if futures_only:
        fresh = bool(
            view.health.get("market_ready")
            or (status == "outside_session" and view.health.get("last_market_minute"))
        )
        metrics.append(
            {
                "label": "合约行情有效性",
                "value": "已确认完整分钟" if fresh else "尚未确认完整分钟",
            }
        )
        if not fresh:
            notes.append("合约完整分钟尚未确认，最新行情以实际分钟时间为准。")
    else:
        if market is not None:
            market_day = str(market["session_date"])[:10]
            fresh = market_day == str(expected.date())
            metrics.append(
                {
                    "label": "市场数据有效性",
                    "value": "已更新" if fresh else f"已过期，应为 {expected.date()}",
                }
            )
            if not fresh:
                notes.append(
                    f"市场判断停留在 {market_day}，应更新至 {expected.date()}；"
                    "当前市场比例、开仓许可和风险倍率待更新。"
                )
                for row in report.metrics:
                    if row["label"] in {
                        "市场强势比例",
                        "强势数／有效数",
                        "市场规则开仓许可",
                        "风险倍率",
                    }:
                        row["value"] = "待更新（历史数据已过期）"
        else:
            if pending_consumption:
                notes.append("盘前市场数据已准备，等待本次运行消费。")
                if not any(
                    row.get("scope") == "published_inputs" for row in report.source_refs
                ):
                    report.source_refs.append(
                        {
                            "scope": "published_inputs",
                            "sequence": prepared["input_revision_sequence"],
                            "digest": prepared["input_digest"],
                            "run_id": view.health.get("run_id", view.run_id),
                        }
                    )
            else:
                notes.append(f"市场判断缺失，应取得 {expected.date()} 的数据。")
            metrics.append(
                {
                    "label": "市场数据有效性",
                    "value": "已准备，待消费"
                    if pending_consumption
                    else f"缺失，应为 {expected.date()}",
                }
            )
            for row in report.metrics:
                if row["label"] in {
                    "市场强势比例",
                    "强势数／有效数",
                    "市场规则开仓许可",
                    "风险倍率",
                }:
                    row["value"] = "待更新（市场判断缺失）"
    report.metrics = [
        row for row in report.metrics if row["label"] != "历史市场强势比例"
    ]

    candidate_stale = False
    if report.tables:
        candidate_table = next(
            (
                table
                for table in report.tables
                if table["title"].startswith(("候选精选", "当日候选"))
            ),
            None,
        )
        if candidate_table is not None:
            candidate_session = (
                calendar.next_session(day).date()
                if report.kind == "daily" and calendar.is_session(day)
                else calendar.date_to_session(day, direction="next").date()
            )
            candidates = (
                prepared["candidates"]
                if report.kind in {"premarket", "daily"} and prepared is not None
                else view.candidates
            )
            dates = {str(row.get("session_date", ""))[:10] for row in candidates}
            if candidates and dates != {str(candidate_session)}:
                candidate_stale = True
                latest = max(dates)
                candidate_table["title"] = "当日候选（未取得有效名单）"
                candidate_table["rows"] = []
                notes.append(
                    f"候选名单停留在 {latest}，应为 {candidate_session}；"
                    "当前候选价格与涨跌待更新。"
                )
            elif candidates:
                for row, candidate in zip(
                    candidate_table["rows"], candidates[:10], strict=True
                ):
                    price_at = candidate.get("price_at")
                    if (
                        price_at
                        and pd.Timestamp(price_at)
                        .tz_convert(
                            (view.instance or {}).get("timezone", "America/New_York")
                        )
                        .date()
                        < expected.date()
                    ):
                        candidate_stale = True
                        row[3] = "待更新（价格过期）"
                        row[4] = "待更新（价格过期）"
                        report.completeness = "incomplete"

    failure = view.health.get("last_failure")
    unhealthy = [
        (name, row)
        for name, row in view.health.get("services", {}).items()
        if not row.get("healthy", False)
    ]
    observer = view.health.get("observer")
    if observer and not observer.get("healthy", False):
        unhealthy.append(("observer", observer))
    if failure and status in {"stopped", "degraded", "stale"}:
        module = {
            "runner_failure": "交易运行",
            "broker_failure": "券商连接",
            "market_failure": "行情接收",
        }.get(failure.get("kind"), str(failure.get("kind") or "交易运行"))
        reason = next(
            (
                failure[key]
                for key in ("message", "detail", "reason", "error_type")
                if isinstance(failure.get(key), str) and failure[key].strip()
            ),
            "待确认",
        )
        notes.append(
            f"故障模块：{module}；发生时间：{failure.get('at') or '待确认'}；"
            f"原因：{reason}。"
        )
    for name, row in unhealthy:
        module = {
            "service": "交易监督",
            "inputs": "策略输入",
            "watchdog": "守护进程",
            "observer": "观察服务",
        }.get(name, name)
        source_at = row.get("updated_at") or row.get("at")
        time_label = "发生时间" if source_at else "发现时间"
        failed_at = source_at or view.generated_at
        reason = (
            row.get("message")
            or row.get("error_type")
            or row.get("state")
            or "健康检查未通过"
        )
        notes.append(f"故障模块：{module}；{time_label}：{failed_at}；原因：{reason}。")
    severe = bool(
        unhealthy
        or (failure and status in {"stopped", "degraded", "stale"})
        or status == "degraded"
    )
    if severe:
        metrics.append({"label": "严重级别", "value": "严重"})
    needs_headline = status != "healthy" or not fresh or severe or candidate_stale
    if needs_headline:
        headline = (
            f"{label}，{'合约行情' if futures_only else '市场数据'}待更新"
            if status in {"healthy", "waiting"}
            and not fresh
            and not severe
            and not pending_consumption
            else "候选数据待更新"
            if status == "healthy" and candidate_stale and not severe
            else label
        )
        report.title = f"{'严重故障：' if severe else ''}{headline} · {report.title}"
    if (
        not fresh
        or severe
        or candidate_stale
        or status not in {"healthy", "outside_session"}
    ):
        report.completeness = "incomplete"
    estimate_notes, estimate_refs = cash_estimate_disclosures(view.account)
    notes.extend(estimate_notes)
    report.source_refs = [
        row
        for row in report.source_refs
        if row.get("scope") != "cash_activity_estimate"
    ] + estimate_refs
    summary_prefix = "".join(notes)
    report.summary = summary_prefix + report.summary
    own_labels = {row["label"] for row in metrics}
    report.metrics = metrics + [
        row
        for row in report.metrics
        if row["label"] not in own_labels and row["label"] != "严重级别"
    ]
    report.source_refs.append(
        {
            "scope": "runtime_annotation",
            "title_prefix": f"{'严重故障：' if severe else ''}{headline} · "
            if needs_headline
            else "",
            "summary_prefix": summary_prefix,
        }
    )
    return report


def build_report(
    view: ObservationView,
    kind: str,
    session_date: str | None = None,
    event: dict[str, Any] | None = None,
    details_url: str | None = None,
) -> TradingReport:
    """选择前端重要数据形成自包含报告，消息与页面共用同一合同。"""
    if kind not in KINDS:
        raise ValueError("未知交易报告类型")
    source_refs = [
        {
            "scope": "trading_events",
            "sequence": view.source_sequence,
            "digest": view.source_digest,
        }
    ]
    prepared = view.strategy.get("prepared")
    if kind in {"premarket", "daily"} and prepared is not None:
        view = view.model_copy(deep=True)
        view.strategy["market"] = prepared["market"]
        view.candidates = prepared["candidates"]
        source_refs.append(
            {
                "scope": "published_inputs",
                "sequence": prepared["input_revision_sequence"],
                "digest": prepared["input_digest"],
            }
        )
    session = session_date or trading_session_date(
        view.generated_at, view.calendar, view.timezone
    )
    market = view.strategy.get("market")
    mode = "下单模式" if view.health["execute"] else "只观察，订单关闭"
    metrics: list[dict[str, Any]] = [
        {"label": "运行模式", "value": mode},
        {
            "label": "服务状态",
            "value": {
                "healthy": "正常",
                "starting": "启动中",
                "calculating": "正在计算下一分钟",
                "closing": "收盘核对中",
                "outside_session": "休市等待",
                "unknown": "待确认",
                "waiting": "等待交易时段",
                "degraded": "存在故障",
                "stale": "观察数据已过期",
                "stopped": "已停止",
                "historical": "历史运行",
                "paused": "已暂停交易",
                "active": "持续交易",
                "ended": "已结束",
            }.get(view.health["status"], "待确认"),
        },
        {
            "label": "账户净值",
            "value": display(view.account.get("equity")),
            "unit": view.account.get("currency"),
        },
        {
            "label": "账户可用资金",
            "value": display(view.account.get("available_funds")),
            "unit": view.account.get("currency"),
        },
        {
            "label": "策略净值",
            "value": display(view.strategy.get("equity")),
            "unit": view.strategy["currency"],
        },
        {
            "label": "策略现金",
            "value": display(view.strategy.get("cash")),
            "unit": view.strategy["currency"],
        },
        {"label": "当前可开仓", "value": display(view.health["can_open"])},
        {"label": "佣金待确认笔数", "value": str(view.strategy["fee_pending_count"])},
    ]
    if (
        is_futures_observer(view)
        and view.strategy.get("capital_basis") == "account_equity"
    ):
        metrics = [
            row for row in metrics if row["label"] not in {"策略净值", "策略现金"}
        ]
    if market is not None:
        metrics.extend(
            [
                {
                    "label": "市场强势比例",
                    "value": display(float(market["strong_breadth"]) * 100, "%"),
                },
                {
                    "label": "强势数／有效数",
                    "value": f"{market['strong_count']} / {market['eligible_count']}",
                },
                {"label": "市场数据日期", "value": str(market["session_date"])[:10]},
                {
                    "label": "市场规则开仓许可",
                    "value": display(market["allow_new_entries"]),
                },
                {"label": "风险倍率", "value": str(market["risk_multiplier"])},
            ]
        )
    tables = [
        {
            "title": "账户实际持仓",
            "columns": [
                "合约／证券",
                "归属",
                "数量",
                "价格",
                "名义敞口／市值",
                "敞口／账户权益",
                "浮动损益",
                "币种",
                "估值时间",
            ],
            "rows": [
                [
                    instrument_label(row),
                    {
                        "baseline": "账户底仓",
                        "strategy": "本策略",
                        "mixed": "混合归属",
                        "unknown": "归属待确认",
                    }[row["ownership"]],
                    display(row["quantity"])
                    + " "
                    + row.get(
                        "quantity_unit", "手" if row.get("sec_type") == "FUT" else "股"
                    ),
                    display(row["price"]),
                    display(
                        row.get("notional_exposure")
                        if row.get("sec_type") == "FUT"
                        else row["market_value"]
                    ),
                    display(
                        row.get("notional_weight_percent")
                        if row.get("sec_type") == "FUT"
                        else row["weight_percent"],
                        "%",
                    ),
                    display(row["unrealized_pnl"]),
                    row["currency"],
                    row["price_at"] or "尚无估值",
                ]
                for row in view.positions
            ],
        }
    ]
    tables.append(
        {
            "title": "账户分币种现金",
            "columns": ["币种", "现金"],
            "rows": [
                [currency, display(amount)]
                for currency, amount in sorted(
                    view.account.get("cash_by_currency", {}).items()
                )
            ],
        }
    )
    futures_only = is_futures_observer(view)
    if futures_only:
        contracts = [
            row
            for row in view.strategy.get("instruments", [])
            if row.get("sec_type") == "FUT"
        ]
        tables.append(
            {
                "title": "观察月份合约",
                "columns": [
                    "合约",
                    "月份",
                    "交易所",
                    "乘数",
                    "最小价格变动",
                    "核验时间",
                ],
                "rows": [
                    [
                        row["symbol"],
                        row["contract_month"],
                        row["exchange"],
                        display(row["multiplier"]),
                        display(row.get("min_tick")),
                        str(row.get("source_at") or "待确认"),
                    ]
                    for row in contracts
                ],
            }
        )
    else:
        tables.append(
            {
                "title": f"候选精选前十项／共 {len(view.candidates)} 项",
                "columns": ["股票", "名次", "实际观察", "日涨跌", "价格时间"],
                "rows": [
                    [
                        row["symbol"],
                        str(row["rank"]),
                        "待核对"
                        if row["observed"] is None
                        else "是"
                        if row["observed"]
                        else "否",
                        display(row["change_percent"], "%"),
                        row["price_at"] or row["price_reason"],
                    ]
                    for row in view.candidates[:10]
                ],
            }
        )
    from qrs.data.instruments.calendar import session_date as event_session

    decisions = (
        [event]
        if event is not None
        else [
            row
            for row in view.decisions
            if event_session(
                row.get("decision_at", row["recorded_at"]), view.calendar, view.timezone
            )
            == session
        ][-5:]
    )
    tables.append(
        {
            "title": "关键决策与事件",
            "columns": ["时间", "合约" if futures_only else "股票", "结果／原因"],
            "rows": [
                [
                    str(row.get("decision_at", row.get("recorded_at", ""))),
                    instrument_label(report_instrument(view, row))
                    if futures_only
                    else str(row.get("symbol", row.get("instrument_id", ""))),
                    str(row.get("reason", row.get("kind", ""))),
                ]
                for row in decisions
            ],
        }
    )
    failures = [
        [
            name,
            str(row["state"]),
            str(
                row.get("message")
                or row.get("error_type")
                or "心跳或发布身份未通过检查"
            ),
        ]
        for name, row in view.health["services"].items()
        if not row["healthy"]
    ]
    if failures:
        names = {"service": "交易监督", "inputs": "策略输入", "watchdog": "守护进程"}
        for row in failures:
            row[0] = names.get(row[0], row[0])
        tables.append(
            {
                "title": "服务与数据异常",
                "columns": ["服务", "状态", "说明"],
                "rows": failures,
            }
        )
    chart = [
        {"label": row["symbol"], "value": row["market_value"]}
        for row in view.positions
        if row.get("sec_type") != "FUT"
        and row["currency"] == view.account.get("currency")
        and row["market_value"] is not None
        and row["market_value"] > 0
    ]
    complete = bool(
        view.account.get("equity") is not None
        and view.account.get("positions_complete")
        and view.strategy["valuation_complete"]
        and view.health["status"]
        in {"healthy", "waiting", "outside_session", "stopped"}
        and not view.strategy["fee_pending_count"]
        and not view.health.get("incomplete_transactions")
        and (not futures_only or bool(contracts))
    )
    suffix = event.get("event_id", "") if event else ""
    identity = ":".join(
        [
            view.account_key,
            view.run_id or view.source_digest or view.account_key,
            view.strategy_id or "",
            str(view.account.get("as_of")),
            session,
            kind,
            str(view.source_sequence),
            str(suffix),
            str(
                prepared.get("input_digest")
                if prepared and kind in {"premarket", "daily"}
                else ""
            ),
        ]
    )
    report = TradingReport(
        report_id=hashlib.sha256(
            json.dumps(
                {
                    "identity": identity,
                    "metrics": metrics,
                    "tables": tables,
                    "chart": chart,
                    "complete": complete,
                    "details_url": details_url,
                },
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        ).hexdigest()[:32],
        kind=kind,
        session_date=session,
        as_of=view.account.get("as_of") or view.as_of or view.generated_at,
        run_id=view.run_id,
        account_key=view.account_key,
        title=f"{session} · "
        + ("月份行情资料更新" if futures_only and kind == "daily" else KINDS[kind]),
        summary=f"{mode}；账户及市场数据分别保留各自时点。"
        + ("已核验月份合约缺失。" if futures_only and not contracts else "")
        + ("本报告资料不完整，请查看服务与数据状态。" if not complete else ""),
        completeness="complete" if complete else "incomplete",
        metrics=metrics,
        tables=tables,
        chart=chart,
        source_sequence=view.source_sequence,
        source_digest=view.source_digest,
        details_url=details_url,
        source_refs=source_refs,
    )
    from qrs.notifications.reports import refresh_report_identity

    return refresh_report_identity(annotate_runtime(report, view))
