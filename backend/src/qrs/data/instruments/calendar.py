"""按交易所日历和本地时区定位交易日及开闭市边界。"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd


def session_date(
    at: str, calendar: str = "XNYS", timezone: str = "America/New_York"
) -> str:
    """取事实所属交易日，保留美股既有自然日，跨夜市场按最近开盘场次归档。"""
    value = datetime.fromisoformat(at)
    if value.tzinfo is None:
        raise ValueError("观察历史时间缺少时区")
    if calendar == "XNYS":
        return value.astimezone(ZoneInfo(timezone)).date().isoformat()
    exchange = xcals.get_calendar(calendar)
    minute = pd.Timestamp(value).tz_convert("UTC").floor("min")
    session = exchange.minute_to_session(minute, direction="previous")
    return session.date().isoformat()


def session_dates(
    timestamps: list[str],
    calendar: str = "XNYS",
    timezone: str = "America/New_York",
) -> list[str]:
    """批量定位交易日；保持逐条函数的时区、前场归属和日历边界合同。"""
    if not timestamps:
        return []
    values = [datetime.fromisoformat(value) for value in timestamps]
    if any(value.tzinfo is None for value in values):
        raise ValueError("观察历史时间缺少时区")
    if calendar == "XNYS":
        zone = ZoneInfo(timezone)
        return [value.astimezone(zone).date().isoformat() for value in values]
    exchange = xcals.get_calendar(calendar)
    minutes = pd.to_datetime(values, utc=True).floor("min")
    exchange.minute_to_session(minutes.min(), direction="previous")
    exchange.minute_to_session(minutes.max(), direction="previous")
    positions = exchange.first_minutes.searchsorted(minutes, side="right") - 1
    return exchange.sessions.take(positions).strftime("%Y-%m-%d").tolist()


def session_clock(at: datetime, calendar: str, timezone: str) -> dict[str, Any]:
    """投影当前交易日与收盘边界，标明结果可直接使用至哪一时刻。"""
    if at.tzinfo is None:
        raise ValueError("观察时钟缺少时区")
    exchange = xcals.get_calendar(calendar)
    day = session_date(at.isoformat(), calendar, timezone)
    label = pd.Timestamp(day)
    after_close = bool(
        exchange.is_session(label) and exchange.session_close(label) <= at
    )
    if calendar == "XNYS":
        local = at.astimezone(ZoneInfo(timezone))
        until = datetime.combine(
            local.date() + timedelta(days=1), time(), ZoneInfo(timezone)
        )
        if exchange.is_session(label) and not after_close:
            until = min(until, exchange.session_close(label).to_pydatetime())
    elif not after_close:
        until = exchange.session_close(label).to_pydatetime()
    else:
        until = exchange.session_open(exchange.next_session(label)).to_pydatetime()
    return dict(
        at=at.isoformat(),
        until=until.astimezone(UTC).isoformat(),
        value=[day, after_close],
    )
