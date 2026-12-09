"""由部署观察事实生成渠道无关事件；持久游标保证重启不重播历史订单。

报告仍使用统一账户查询。先冻结待发事件，再提交发件箱，最后推进来源水位。
通知失败单独暴露，不更改账户、运行、订单或观察事实。
"""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import exchange_calendars as xcals
import pandas as pd

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.io import read_json
from qrs.notifications import emit_notification
from qrs.notifications.contracts import (
    NotificationEvent,
)
from qrs.notifications.reports import (
    TradingReport,
    refresh_report_identity,
    report_event,
)
from qrs.notifications.store import NotificationStore
from qrs.storage.atomic import atomic_json
from qrs.strategy.reporting import reporting_adapter

from .reports import report_instrument, report_session_bounds


def order_key(strategy_id: str, event: dict[str, Any]) -> str | None:
    """只推送有业务意义的判断与真实委托回报，沿用策略声明的判断去重。"""
    kind = event["kind"]
    if kind == "decision":
        if event.get("order_intent_ids"):
            return None
        value = reporting_adapter(strategy_id).decision_notification_key(event)
        return f"decision:{value}" if value is not None else None
    if event.get("order_notice_pending"):
        return None
    if kind == "intent_result" and (event.get("risk") or {}).get("reason") in {
        "scheduled",
        "scheduled_cancelled",
        "already_terminal",
    }:
        return None
    if kind in {"execution", "order_submitted", "intent_result", "order"}:
        identity = {
            key: event.get(key)
            for key in (
                "exec_id",
                "intent_id",
                "status",
                "filled",
                "remaining",
                "submitted",
                "order_context",
            )
        }
        return (
            kind
            + ":"
            + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        )
    return None


def concise_order(report: TradingReport, event: dict[str, Any]) -> TradingReport:
    """订单摘要保留冻结数量、价格及提交结论，实际仓位与条件计划严格分开。"""
    context = event.get("order_context")
    if not context:
        return report
    intent, instrument = context["intent"], context["instrument"]
    filled = context["outcome"] == "execution"
    quantity = event.get("quantity") if filled else intent["quantity"]
    price = (
        event.get("price")
        if filled
        else intent.get("limit_price") or intent.get("stop_price")
    )
    currency = instrument.get("currency") or context["before"].get("currency")
    unit = "手" if instrument.get("sec_type") == "FUT" else "股"
    side = {"buy": "买入", "sell": "卖出"}[intent["side"]]
    multiplier = instrument.get("multiplier", 1 if unit == "股" else None)
    amount = (
        quantity * price * multiplier
        if price is not None and multiplier is not None
        else None
    )
    before, after = context["before"].get("quantity"), context["after"].get("quantity")
    position = (
        f"{before} → {after} {unit}"
        if before is not None and after is not None
        else "未记录"
    )
    report.source_refs.append(
        {
            "scope": "notification_basis",
            "original_summary": report.summary,
            "original_metrics": report.metrics,
        }
    )
    formatted_price = f"{price:,.2f} {currency}" if price is not None else "价格未记录"
    action = (
        "已成交"
        if filled
        else {"cancel": "计划撤销", "replace": "计划修改"}.get(intent["action"], "计划")
    )
    report.summary = (
        f"{action}{side} {quantity:,} {unit} @ {formatted_price}，{report.summary}。"
    )
    report.metrics = [
        {
            "label": "成交数量" if filled else "计划数量",
            "value": quantity,
            "unit": unit,
        },
        {"label": "成交价" if filled else "参考价", "value": price, "unit": currency},
        {
            "label": "成交名义金额" if filled else "计划名义金额",
            "value": amount,
            "unit": currency,
        },
        {"label": "实际持仓变化", "value": position},
    ]
    return refresh_report_identity(report)


def due_periods(view: Any, now: datetime) -> list[tuple[str, str, datetime, datetime]]:
    """按前后两个实际场次检查窗口，覆盖盘前、隔夜合约及提前收盘。"""
    instance = view.instance or {}
    calendar = xcals.get_calendar(instance.get("calendar", view.calendar))
    minute = pd.Timestamp(now).floor("min")
    sessions = {
        calendar.minute_to_session(minute, direction=direction)
        for direction in ("previous", "next")
    }
    result = []
    for day in sorted(sessions):
        session = day.date().isoformat()
        opened, closed = report_session_bounds(view, session)
        for kind, start, end in (
            ("premarket", opened - timedelta(minutes=30), opened),
            ("close", closed + timedelta(minutes=5), closed + timedelta(minutes=20)),
        ):
            if start <= now < end:
                result.append((session, kind, opened, end))
    return result


class DeploymentEventProducer:
    """观察进程拥有的单部署生产者，通知 YAML 与策略数量无关。"""

    def __init__(self, settings: Settings, query: Any = None) -> None:
        """注入标准查询便于隔离验证，目录与账户登记使用同一工作区。"""
        from qrs.deployment.query.deployment_history import DeploymentHistoryQuery
        from qrs.deployment.query.trading_status import TradingStatusQuery

        self.settings = settings
        self.query = query or DeploymentHistoryQuery(settings)
        self.health = query or TradingStatusQuery(settings)
        self.registry = Deployments(settings)

    def tick(self, deployment_id: str, now: datetime | None = None) -> None:
        """按来源水位生成订单，并按部署日历在盘前和收盘后各发布一次摘要。"""
        now = now or datetime.now(UTC)
        instance = self.registry.get(deployment_id)
        control = self.registry.control(deployment_id)
        ordinary = control["state"] == "active"
        if ordinary:
            status = self.health.status(deployment_id, include_probe=False)
            ordinary = not status["health"]["active_issues"]
        path = (
            self.settings.storage_root
            / "deployment_views"
            / deployment_id
            / "notification-events.json"
        )
        state = (
            read_json(path)
            if path.exists()
            else {"watermarks": {}, "periodic": [], "pending": []}
        )
        for pending in state["pending"]:
            real_fill = (
                pending["category"] == "order"
                and pending["payload"]["metadata"].get("order", {}).get("kind")
                == "execution"
            )
            if ordinary or (
                control["state"] == "active"
                and (real_fill or pending["category"] == "periodic_report")
            ):
                emit_notification(
                    NotificationEvent.model_validate(pending), settings=self.settings
                )
        state["pending"] = []
        published = self.query.published(deployment_id)
        if (
            state.get("revision") == published["revision"]
            and state.get("minute") == now.isoformat()[:16]
        ):
            return
        revision = published["revision"]
        history = self.query.history(
            deployment_id, "events", limit=50000, revision=revision
        )
        while history["next_cursor"] is not None:
            page = self.query.history(
                deployment_id,
                "events",
                cursor=history["next_cursor"],
                limit=50000,
                revision=revision,
            )
            history["rows"].extend(page["rows"])
            history["next_cursor"] = page["next_cursor"]
        first = not state.get("initialized")
        events = []
        view = None
        for row in history["rows"]:
            run = row["source_run_id"]
            sequence = row["source_sequence"]
            if sequence <= state["watermarks"].get(run, -1):
                continue
            key = order_key(instance.strategy_id, row)
            real_fill = control["state"] == "active" and row["kind"] == "execution"
            if not first and (ordinary or real_fill) and key:
                view = view or self.query.view(
                    deployment_id, include_report=False, revision=revision
                )
                report = self.query.report(
                    deployment_id,
                    "event",
                    event=row,
                    view=view,
                    details_url=self.url(deployment_id),
                )
                report = concise_order(report, row)
                at = datetime.fromisoformat(
                    row.get("broker_at") or row.get("decision_at") or row["recorded_at"]
                )
                events.append(
                    report_event(
                        report,
                        key=f"{deployment_id}:{key}",
                        category="order",
                        environment=instance.environment,
                        metadata={
                            "deployment_name": instance.name,
                            "lifecycle": control["state"],
                            "order": row,
                            "instrument": report_instrument(view, row),
                            "broker_at": at.isoformat(),
                            **(
                                {
                                    "sync_delay_minutes": round(
                                        (now - at).total_seconds() / 60, 1
                                    )
                                }
                                if (now - at).total_seconds() > 600
                                else {}
                            ),
                        },
                        created_at=at,
                        expires_at=now + timedelta(hours=24),
                    )
                )
        for row in history["rows"]:
            run = row["source_run_id"]
            state["watermarks"][run] = max(
                state["watermarks"].get(run, -1), row["source_sequence"]
            )
        if control["state"] == "active":
            view = view or self.query.view(
                deployment_id, include_report=False, revision=revision
            )
            for session, kind, opened, end in due_periods(view, now):
                key = f"{deployment_id}:{session}:{kind}"
                if key not in state["periodic"]:
                    report = self.query.report(
                        deployment_id,
                        kind,
                        session=session,
                        details_url=self.url(deployment_id),
                        view=view,
                    )
                    if not ordinary:
                        report.completeness = "incomplete"
                    report = self._concise(report, view, session)
                    if kind == "premarket":
                        gate = status["execution_gate"]["state"]
                        for metric in report.metrics:
                            if metric["label"] == "下单权限":
                                metric["value"] = {
                                    "armed": "已授权，仍受风控约束",
                                    "disarmed": "关闭",
                                    "blocked": "受限",
                                }.get(gate, "待核实")
                        report = refresh_report_identity(report)
                    events.append(
                        report_event(
                            report,
                            key=key,
                            category="periodic_report",
                            environment=instance.environment,
                            metadata={
                                "deployment_name": instance.name,
                                "lifecycle": control["state"],
                                "opening_at": opened.isoformat(),
                            },
                            created_at=now,
                            expires_at=end,
                        )
                    )
                    state["periodic"].append(key)
        if not ordinary:
            NotificationStore(
                self.settings.storage_root / "notifications.db"
            ).cancel_deployment(
                deployment_id, all_categories=control["state"] in {"paused", "ended"}
            )
        state.update(
            initialized=True,
            revision=published["revision"],
            minute=now.isoformat()[:16],
            pending=[event.model_dump(mode="json") for event in events],
        )
        atomic_json(path, state)
        for event in events:
            emit_notification(event, settings=self.settings)
        state["pending"] = []
        state["error"] = None
        state["updated_at"] = now.isoformat()
        atomic_json(path, state)

    def url(self, deployment_id: str) -> str:
        """使用统一部署地址，不把内部运行编号暴露为导航。"""
        return "http://localhost:16888/deployments/" + deployment_id

    def _concise(self, report: TradingReport, view: Any, session: str) -> TradingReport:
        """补充可核对的当日成交与资产变化，缺少前收盘时明确保留未知。"""
        performance = self.query.performance(
            view.deployment_id,
            session=session,
            include_allocations=False,
            include_estimate=False,
        )
        previous_session = (
            xcals.get_calendar(view.calendar)
            .previous_session(pd.Timestamp(session))
            .date()
            .isoformat()
        )
        points = [
            row
            for row in performance["daily_points"]
            if row["date"] == previous_session and row.get("equity") is not None
        ]
        previous = points[-1]["equity"] if points else None
        if performance["session_date"] != session:
            previous = None
        delta = performance["equity"] - previous if previous is not None else None
        trades = self.query.history(
            view.deployment_id, "events", start=session, end=session, limit=50000
        )
        if trades["next_cursor"] is not None:
            raise ValueError("当日成交流水未完整读取")
        count = len(
            {row["exec_id"] for row in trades["rows"] if row["kind"] == "execution"}
        )
        currency = performance["currency"]
        pnl = f"{delta:+,.2f} {currency}" if delta is not None else "待核对前收盘权益"
        report.source_refs.append(
            {
                "scope": "notification_basis",
                "original_summary": report.summary,
                "original_metrics": report.metrics,
                "cash_balances": performance["cash_by_currency"],
                "daily_change_basis": "与最近已观测前收盘权益比较，未扣除外部资金进出",
            }
        )
        report.metrics = [
            *[row for row in report.metrics if row["label"] == "账户权益"],
            {"label": "今日净资产变化", "value": pnl},
            *[
                row
                for row in report.metrics
                if row["label"] in {"累计收益率", "净资产增减", "累计损益"}
            ][:1],
            {"label": "当前持仓", "value": performance["position_count"]},
            {"label": "今日成交", "value": count},
        ]
        report.summary = (
            f"{session} 收盘：今日净资产变化 {pnl}，"
            f"当前持仓 {performance['position_count']} 个，今日成交 {count} 笔。"
            if report.kind == "close"
            else f"{session} 盘前账户观察已发布。"
            + (
                "检查存在缺项，请打开部署详情核对。"
                if report.completeness == "incomplete"
                else "盘前检查已通过，等待开盘观察。"
            )
        )
        if report.kind == "close" and report.completeness == "incomplete":
            report.summary += "收盘快照不完整，数字截至最近已保存事实。"
        if report.kind == "premarket":
            report.metrics = [
                row
                for row in report.metrics
                if row["label"] in {"账户权益", "当前持仓"}
            ]
            report.metrics.append(
                {
                    "label": "下单权限",
                    "value": "开启，仍需执行时核验"
                    if view.health["execute"]
                    else "关闭",
                }
            )
            report.metrics.append(
                {
                    "label": "检查结论",
                    "value": "待检查"
                    if report.completeness == "incomplete"
                    else "已就绪",
                }
            )
        if report.tables and len(report.tables[0]["columns"]) >= 5:
            table = report.tables[0]
            report.tables.insert(
                0,
                {
                    "title": "当前持仓",
                    "columns": [table["columns"][i] for i in (0, 1, 4)],
                    "rows": [[row[i] for i in (0, 1, 4)] for row in table["rows"]],
                },
            )
        return refresh_report_identity(report)


def publish_deployment_events(settings: Settings, deployment_id: str) -> None:
    """通知失败发布独立错误并写日志，账户观察可继续如实发布。"""
    try:
        DeploymentEventProducer(settings).tick(deployment_id)
        atomic_json(
            settings.storage_root / "health_probes" / f"producer-{deployment_id}.json",
            {"state": "healthy", "updated_at": datetime.now(UTC).isoformat()},
        )
    except Exception as exc:
        logging.getLogger(__name__).exception("部署通知事件发布失败：%s", deployment_id)
        atomic_json(
            settings.storage_root / "health_probes" / f"producer-{deployment_id}.json",
            {
                "state": "failed",
                "updated_at": datetime.now(UTC).isoformat(),
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
        )
