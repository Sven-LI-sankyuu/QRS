"""按交易日历或固定本地时间投影最近与下一调度窗口，不读取行情明细。"""

from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from qrs.data.instruments.calendar import calendar_from


@lru_cache(maxsize=256)
def schedule_slots(
    rule: str, timezone: str, day: date
) -> tuple[tuple[datetime, str], ...]:
    """盘前提前六小时，盘后使用明确延迟；月内不存在的日期不执行。"""
    validate_schedule_rule(rule)
    if rule == "manual":
        return ()
    parts = rule.split(":")
    first, last = day - timedelta(days=70), day + timedelta(days=70)
    zone = ZoneInfo(timezone)
    slots = []
    if parts[0] in {"daily_pre_open", "daily_post_close"}:
        delay = int(parts[2]) if len(parts) == 3 else 20
        if parts[1] == "24/7":
            if parts[0] != "daily_post_close":
                raise ValueError("全天日历只支持自然日结束后更新")
            for offset in range(141):
                session = first + timedelta(days=offset)
                due = datetime.combine(session + timedelta(days=1), time(), zone)
                due += timedelta(minutes=delay)
                slots.append((due.astimezone(UTC), session.isoformat()))
        else:
            calendar = calendar_from(parts[1], (first - timedelta(days=15)).isoformat())
            first = max(first, calendar.first_session.date())
            last = min(last, calendar.last_session.date())
            if first > last:
                raise ValueError(f"交易日历尚未覆盖调度窗口：{parts[1]}")
            for session in calendar.sessions_in_range(str(first), str(last)):
                if parts[0] == "daily_pre_open":
                    due = calendar.session_open(session) - pd.Timedelta(hours=6)
                    target = calendar.previous_session(session)
                else:
                    due = calendar.session_close(session) + pd.Timedelta(minutes=delay)
                    target = session
                slots.append((due.to_pydatetime(), target.date().isoformat()))
    elif parts[0] in {"weekly", "monthly"} and len(parts) == 4:
        selector, hour, minute = map(int, parts[1:])
        clock = time(hour, minute)
        if not (0 <= selector <= 6 if parts[0] == "weekly" else 1 <= selector <= 31):
            raise ValueError("周序号须为 0 至 6，月日期须为 1 至 31")
        for offset in range(141):
            current = first + timedelta(days=offset)
            matches = (
                current.weekday() == selector
                if parts[0] == "weekly"
                else current.day == selector
            )
            if matches:
                due = datetime.combine(current, clock, zone).astimezone(UTC)
                slots.append((due, (current - timedelta(days=1)).isoformat()))
    else:
        raise ValueError(f"无效调度规则：{rule}")
    return tuple(sorted(slots))


def schedule_window(
    rule: str, timezone: str, now: datetime | None = None
) -> dict[str, Any]:
    """返回已经到期的目标日期及下一执行时刻，全部由后端统一计算。"""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("调度时刻必须含时区")
    slots = schedule_slots(rule, timezone, now.astimezone(ZoneInfo(timezone)).date())
    before = [slot for slot in slots if slot[0] <= now]
    after = [slot for slot in slots if slot[0] > now]
    return {
        "due_at": before[-1][0].isoformat() if before else None,
        "target_date": before[-1][1] if before else None,
        "next_run_at": after[0][0].isoformat() if after else None,
    }


def validate_schedule_rule(rule: str) -> None:
    """只校验语法和已登记日历，导入模型时不查询任何未来交易日。"""
    if rule == "manual":
        return
    parts = rule.split(":")
    daily = len(parts) == 2 and parts[0] in {"daily_pre_open", "daily_post_close"}
    delayed_close = (
        len(parts) == 3
        and parts[0] == "daily_post_close"
        and parts[2].isdigit()
        and 0 <= int(parts[2]) < 24 * 60
    )
    if daily or delayed_close:
        if parts[1] == "24/7" and parts[0] == "daily_post_close":
            return
        if parts[1] in xcals.get_calendar_names():
            return
    elif len(parts) == 4 and parts[0] in {"weekly", "monthly"}:
        selector, hour, minute = map(int, parts[1:])
        time(hour, minute)
        if 0 <= selector <= 6 if parts[0] == "weekly" else 1 <= selector <= 31:
            return
    raise ValueError(f"无效调度规则：{rule}")


def schedule_label(rule: str, timezone: str) -> str:
    """用业务文字展示调度规则，具体下一时刻单独按北京时间输出。"""
    if rule == "manual":
        return "手工"
    parts = rule.split(":")
    zones = {
        "America/New_York": "纽约",
        "America/Chicago": "芝加哥",
        "Asia/Shanghai": "上海",
        "UTC": "协调世界时",
    }
    if parts[0] in {"daily_pre_open", "daily_post_close"}:
        calendar = {
            "XNYS": "美股交易日",
            "XSHG": "A 股交易日",
            "CMES": "期货交易日",
            "24/7": "每日",
        }.get(parts[1], parts[1])
        if parts[0] == "daily_pre_open":
            return calendar + "盘前"
        minutes = int(parts[2]) if len(parts) == 3 else 20
        return f"{calendar}结束后 {minutes} 分钟"
    day = (
        "周" + "一二三四五六日"[int(parts[1])]
        if parts[0] == "weekly"
        else "每月 " + parts[1] + " 日"
    )
    return f"{day} {parts[2]}:{parts[3]}（{zones.get(timezone, timezone)}）"
