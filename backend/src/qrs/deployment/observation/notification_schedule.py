"""按实际交易时段独立生成账户报告，完整性不足时保留等待和漏报事实。"""

from datetime import datetime, timedelta

import exchange_calendars as xcals
import pandas as pd

from qrs.notifications.reports import refresh_report_identity
from qrs.storage.atomic import atomic_json

from .account_report import account_event
from .report_extensions import append_extension
from .reports import report_session_bounds


def report_windows(instance, now, view=None):
    """查询附近场次并使用具体开收盘时刻，覆盖休市、提前收盘及跨午夜。"""
    calendar = xcals.get_calendar(instance.calendar)
    days = calendar.sessions_in_range(
        pd.Timestamp((now - timedelta(days=7)).date()),
        pd.Timestamp((now + timedelta(days=2)).date()),
    )
    for day in days:
        session = day.date().isoformat()
        opened, closed = (
            report_session_bounds(view, session)
            if view
            else (
                calendar.session_open(day).to_pydatetime(),
                calendar.session_close(day).to_pydatetime(),
            )
        )
        yield session, "premarket", opened - timedelta(minutes=30), opened
        deadline = closed + timedelta(minutes=20)
        if instance.metadata.get("observation_source") == "statement":
            from .statement_sync import next_release

            deadline = datetime.fromisoformat(next_release(closed))
        yield session, "close", closed + timedelta(minutes=5), deadline


def _concise(report, view, performance, kind, status):
    """摘要复用标准绩效值，今日收益由相邻已验证累计收益计算。"""
    report.metrics = [
        row
        for row in report.metrics
        if row["label"]
        in {"账户权益", "累计收益率", "累计收益率（手工估算）", "持仓标的数"}
    ]
    for metric in report.metrics:
        metric["label"] = metric["label"].replace("证券", "标的")
    if kind == "premarket":
        issues = status["health"]["active_issues"]
        if issues:
            report.completeness = "incomplete"
        needs_check = report.completeness != "complete"
        gate = status["execution_gate"]["state"]
        report.metrics.extend(
            [
                dict(
                    label="下单权限",
                    value={
                        "armed": "已授权，仍受账户风控检查",
                        "disarmed": "未授权",
                        "blocked": "下单受限",
                    }.get(gate, gate),
                ),
                dict(
                    label="盘前检查",
                    value="；".join(row["message"] for row in issues)
                    if issues
                    else "报告字段仍待核验"
                    if needs_check
                    else "观察与账户事实正常",
                ),
            ]
        )
        report.summary = (
            "盘前待检查。" if needs_check else "盘前已就绪。"
        ) + report.summary
    else:
        points = performance.get("daily_points", [])
        day = report.session_date
        prior = [row for row in points if row["date"] < day]
        current = next((row for row in points if row["date"] == day), None)
        previous = prior[-1] if prior else None
        today = None
        if performance["return_verified"] and current and previous:
            before, after = (
                previous.get("return_percent"),
                current.get("return_percent"),
            )
            if before is not None and after is not None and before > -100:
                today = ((1 + after / 100) / (1 + before / 100) - 1) * 100
        report.metrics.insert(1, dict(label="今日收益率", value=today, unit="%"))
    report.tables = [
        dict(table, rows=table.get("rows", [])[:5]) for table in report.tables[:1]
    ]
    return report


def produce_periods(
    producer, instance, state, path, now, config, subscription, published, revision
):
    """无成交也调度；官方报告按到达补报，实时账户只声明可核验的完整收盘。"""
    from qrs.deployment.query.trading_status import TradingStatusQuery

    boundary = datetime.fromisoformat(state["activation_at"])
    view = (
        producer.query.view(instance.deployment_id, include_report=False)
        if published
        else None
    )
    windows = list(report_windows(instance, now, view))
    statement = instance.metadata.get("observation_source") == "statement"
    # 当前与下一窗口按各自用途独立判断，旧场次保留在 periods。
    state["next_reports"] = {}
    latest = {}
    for session, kind, start, end in windows:
        if (
            not getattr(subscription, kind)
            or (statement and kind == "premarket")
            or end <= boundary
        ):
            continue
        if (
            end > now
            and state["periods"].get(f"{session}:{kind}", {}).get("state") != "emitted"
        ):
            state["next_reports"].setdefault(
                kind,
                dict(
                    session=session,
                    start=start.isoformat(),
                    deadline=end.isoformat(),
                    seconds_until_start=max(0, (start - now).total_seconds()),
                    remaining_seconds=(end - now).total_seconds(),
                ),
            )
        if start <= now:
            latest[kind] = f"{session}:{kind}"
    for session, kind, start, end in windows:
        key = f"{session}:{kind}"
        if (
            end <= boundary
            or now < start
            or state["periods"].get(key, {}).get("state")
            in {"emitted", "disabled", "missed"}
        ):
            continue
        if not getattr(subscription, kind):
            state["periods"][key] = dict(state="disabled", at=now.isoformat())
            continue
        if statement and kind == "premarket":
            state["periods"][key] = dict(
                state="disabled",
                reason="official_statement_has_no_realtime_preopen",
                at=now.isoformat(),
            )
            continue
        if statement and (
            view is None or view.as_of is None or view.as_of[:10] < session
        ):
            state["periods"][key] = dict(
                state="awaiting_statement", deadline=end.isoformat(), late=now >= end
            )
            continue
        if not statement and now >= end:
            state["periods"][key] = dict(
                state="missed", deadline=end.isoformat(), reason="report_window_missed"
            )
            continue
        if view is None:
            state["periods"][key] = dict(
                state="waiting_account", deadline=end.isoformat()
            )
            continue
        report = producer.query.report(
            instance.deployment_id,
            kind,
            session,
            details_url=config.link("deployments/" + instance.deployment_id),
            view=view,
        )
        if kind == "close" and (
            view.as_of is None
            or datetime.fromisoformat(view.as_of) < start - timedelta(minutes=5)
        ):
            state["periods"][key] = dict(
                state="waiting_complete",
                deadline=end.isoformat(),
                reason=report.summary,
            )
            continue
        performance = producer.query.performance(
            instance.deployment_id,
            session,
            include_allocations=False,
            include_estimated_allocations=False,
        )
        status = TradingStatusQuery(producer.settings).status(
            instance.deployment_id, include_probe=False
        )
        _concise(report, view, performance, kind, status)
        append_extension(
            producer.settings, report, subscription.report_extension, state
        )
        refresh_report_identity(report)
        event = account_event(
            report,
            key=f"period:{instance.deployment_id}:{key}",
            category="periodic_report",
            environment=instance.environment,
            created_at=now,
            expires_at=now + timedelta(hours=24) if statement else end,
            metadata=dict(
                lifecycle="active",
                control_revision=revision,
                deployment_name=instance.name,
                notification_options=instance.metadata.get("notifications", {}),
                late=now >= end,
                display_timezone=config.display_timezone,
            ),
        )
        state["pending"] = [event.model_dump(mode="json")]
        state["periods"][key] = dict(
            state="emitted",
            event_id=event.event_id,
            late=now >= end,
            at=now.isoformat(),
        )
        atomic_json(path, state)
        producer._flush(state, path, subscription)
    state["late_reports"] = [
        key
        for key in latest.values()
        if state["periods"].get(key, {}).get("state")
        in {"missed", "awaiting_statement"}
        and (
            state["periods"][key].get("late")
            or state["periods"][key]["state"] == "missed"
        )
    ]
    atomic_json(path, state)
