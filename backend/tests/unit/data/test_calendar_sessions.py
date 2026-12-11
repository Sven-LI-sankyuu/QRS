"""核对批量交易日的跨夜、休市和越界行为，以及日报优先的账户事实选择。"""

import exchange_calendars as xcals
import pandas as pd
import pytest

from qrs.brokers.accounts.account_snapshots import daily_account_snapshots
from qrs.data.instruments.calendar import session_date, session_dates


@pytest.mark.parametrize("calendar", ["XNYS", "24/5", "CMES", "XHKG"])
def test_batch_sessions_preserve_scalar_contract(calendar):
    """固定日历覆盖开闭市、提前收市、节假日、乱序及重复输入。"""
    points = pd.date_range("2026-11-23", "2026-12-01", freq="37min", tz="UTC")
    stamps = [value.isoformat() for value in points][::-1]
    stamps += ["2026-12-07T23:00:00+00:00", "2026-12-08T07:00:00+08:00"]
    assert session_dates(stamps, calendar, "America/New_York") == [
        session_date(value, calendar, "America/New_York") for value in stamps
    ]


@pytest.mark.parametrize("calendar", ["24/5", "CMES", "XHKG"])
def test_batch_session_boundaries_fail_like_scalar(calendar):
    """首末分钟外保持原错误，避免搜索下标把越界日期静默映射到末场。"""
    exchange = xcals.get_calendar(calendar)
    for value in [
        exchange.first_minute - pd.Timedelta(minutes=1),
        exchange.last_minute + pd.Timedelta(minutes=1),
    ]:
        with pytest.raises(ValueError) as original:
            session_date(value.isoformat(), calendar)
        with pytest.raises(type(original.value)):
            session_dates([value.isoformat()], calendar)
    with pytest.raises(ValueError, match="缺少时区"):
        session_dates(["2026-12-07T00:00:00"], calendar)
    assert session_dates([], calendar) == []


def test_overnight_mapping_and_complete_statement_priority():
    """同刻的商品和期货分属不同交易日，完整日报优先于当天较晚快照。"""
    at = "2026-12-07T23:00:00+00:00"
    assert session_dates([at], "24/5", "UTC") == ["2026-12-07"]
    assert session_dates([at], "CMES", "UTC") == ["2026-12-08"]
    statement = dict(
        at=at,
        account=dict(
            observation_source="statement",
            report_date="2026-12-07",
            positions_complete=True,
        ),
    )
    later = dict(at="2026-12-07T23:30:00+00:00", account={})
    assert daily_account_snapshots([statement, later], "24/5", "UTC") == {
        "2026-12-07": statement
    }
