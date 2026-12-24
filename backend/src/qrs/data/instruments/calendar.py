"""按交易所日历和本地时区定位交易日及开闭市边界。"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd


def calendar_for_range(name, start, end):
    """仅对已知日历范围增加缓冲；请求超出节假日证据时明确拒绝。"""
    first, last = pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()
    return _bounded_calendar(name, first, last, xcals.get_calendar)


@lru_cache(maxsize=128)
def _bounded_calendar(name, first, last, build):
    """复用相同范围的已核验日历，避免日历库的默认与定制缓存反复替换。"""
    probe = build(name)
    minimum, maximum = probe.bound_min(), probe.bound_max()
    if (
        first > last
        or minimum is not None
        and first < minimum
        or maximum is not None
        and last > maximum
    ):
        raise ValueError(
            f"交易日历 {name} 未覆盖请求范围 {first.date()} 至 {last.date()}"
        )
    left, right = first - pd.Timedelta(days=7), last + pd.Timedelta(days=7)
    if minimum is not None:
        left = max(left, minimum)
    if maximum is not None:
        right = min(right, maximum)
    return build(name, start=left, end=right)


def calendar_from(calendar: str, first: str):
    """同一市场共用至少一年的查询窗口，显式更早起点和默认结束边界保留。"""
    today = datetime.now(UTC).date()
    first_day = min(datetime.fromisoformat(first).date(), today - timedelta(days=370))
    return _calendar_window(calendar, first_day.isoformat(), today)


@lru_cache(maxsize=32)
def _calendar_window(calendar: str, first: str, built_on):
    """构造日参与缓存身份，避免日历库的默认结束日期长期停留在旧日。"""
    value = xcals.get_calendar(calendar, start=first)
    if datetime.now(UTC).date() != built_on:
        raise ValueError("日历构造期间日期发生变化，请重新查询")
    return value


def _check_minutes(exchange, first: pd.Timestamp, last: pd.Timestamp) -> None:
    """有效分钟只核对场次端点，越界时由原入口给出原有异常。"""
    if first < exchange.first_minutes.iloc[0] or last > exchange.last_minutes.iloc[-1]:
        exchange.minute_to_session(first, direction="previous")
        exchange.minute_to_session(last, direction="previous")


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
    _check_minutes(exchange, minute, minute)
    index = exchange.first_minutes.searchsorted(minute, side="right") - 1
    session = exchange.sessions[index]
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
    _check_minutes(exchange, minutes.min(), minutes.max())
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


@lru_cache(maxsize=1024)
def arca_bounds(day, segment: str) -> tuple[datetime, datetime]:
    """按纽约交易日取得 NYSE Arca 延长时段的半开区间，含假日和提前收盘。"""
    zone = ZoneInfo("America/New_York")
    exchange = calendar_from("XNYS", day.isoformat())
    label = pd.Timestamp(day)
    if day.isoformat() < "2026-12-07" or not exchange.is_session(label):
        raise ValueError("arca_session_unavailable")
    opened = exchange.session_open(label).to_pydatetime().astimezone(zone)
    closed = exchange.session_close(label).to_pydatetime().astimezone(zone)
    early = datetime.combine(day, time(4), zone)
    overnight = datetime.combine(day - timedelta(days=1), time(21), zone)
    late = closed + timedelta(hours=4)
    return {
        "overnight": (overnight, early),
        "early": (early, opened),
        "core": (opened, closed),
        "late": (closed, late),
    }[segment]


def arca_trade_date(at: datetime):
    """纽约晚九点进入下一个有效交易日，暂停、周末和节假日沿用已开始的最近交易日。"""
    if at.utcoffset() is None:
        raise ValueError("arca_time_missing_timezone")
    local = at.astimezone(ZoneInfo("America/New_York"))
    day = local.date() + timedelta(days=int(local.hour >= 21))
    exchange = calendar_from("XNYS", (day - timedelta(days=7)).isoformat())
    return exchange.date_to_session(pd.Timestamp(day), direction="previous").date()
