"""解析券商具体月份交易时段，供分钟监督和维护间歇判断使用。

通用交易所日历提供逐场观察日标签，券商返回的具体合约时段决定实际开放分钟。
已支持产品的官方常规时段提供每日维护边界；通用日历的提前收盘不覆盖产品事实。
观察日标签不推定券商委托交易日期或清算日期，后两者必须读取各自来源。
超出已核验时段覆盖范围会明确失败，运行器须重新资格查询并冻结新的来源事实。
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd

from qrs.data.instruments.subscription import InstrumentSubscription


class FuturesContractSchedule:
    """在既有日历接口上使用具体月份的券商开放区间。"""

    def __init__(
        self, instruments: list[InstrumentSubscription], calendar: str, timezone: str
    ) -> None:
        """将券商时区解析为 UTC，核对交易日及共同观察时段；展示时区可独立选择。"""
        self.name = calendar
        self.base = xcals.get_calendar(calendar)
        self.timezone = timezone
        if not instruments:
            raise ValueError("期货时段必须绑定已核验月份合约")
        for instrument in instruments:
            self._validate_product(instrument, calendar)
        schedules = [self._parse(row, timezone) for row in instruments]
        if any(rows != schedules[0] for rows in schedules[1:]):
            raise ValueError("多个期货月份的实际时段不同，需要分别声明观察窗口")
        self.intervals = schedules[0]
        self.sessions: dict[pd.Timestamp, tuple[pd.Timestamp, pd.Timestamp]] = {}
        for opened, closed in self.intervals:
            label = self._observation_session(opened)
            last_minute = closed - pd.Timedelta(minutes=1)
            if self._observation_session(last_minute) != label:
                raise ValueError("连续合约开放区间跨越冻结交易日，必须保留维护停盘")
            regular_close = pd.Timestamp(
                datetime.combine(label.date(), time(16), ZoneInfo("America/Chicago"))
            ).tz_convert("UTC")
            if opened >= regular_close or closed > regular_close:
                raise ValueError("连续合约开放区间跨越每日维护停盘，必须拆分实际时段")
            previous = self.sessions.get(label)
            self.sessions[label] = (
                (min(previous[0], opened), max(previous[1], closed))
                if previous
                else (opened, closed)
            )

    @staticmethod
    def _validate_product(spec: InstrumentSubscription, calendar: str) -> None:
        """只对已核对官方常规时段的 MES、MGC 使用芝加哥每日维护边界。"""
        root = spec.instrument_id.split(".", 1)[0]
        supported = {("MES", "CME"): 5, ("MGC", "COMEX"): 10}
        if (
            calendar != "CMES"
            or spec.sec_type != "FUT"
            or (root, spec.exchange) not in supported
            or spec.multiplier != supported[(root, spec.exchange)]
        ):
            raise ValueError("该品种、场所、乘数或日历缺少已支持的期货时段定义")
        expected = f"{root}.{spec.exchange}.{spec.contract_month}.{spec.con_id}"
        if spec.instrument_id != expected:
            raise ValueError("期货时段的月份合约身份不一致")
        datetime.strptime(
            spec.contract_month, "%Y%m%d" if len(spec.contract_month) == 8 else "%Y%m"
        )

    def _observation_session(self, minute: pd.Timestamp) -> pd.Timestamp:
        """按参考日历的开盘边界归属观察场次，产品收盘仍以资格原文为准。"""
        opens = self.base.schedule["open"]
        index = opens.searchsorted(minute, side="right") - 1
        if index < 0:
            raise ValueError("期货日期超出冻结交易日历")
        label = self.base.schedule.index[index]
        local_open = opens.iloc[index].tz_convert("America/Chicago")
        if local_open.time() != time(17):
            raise ValueError("参考日历开盘与已支持的期货常规时段不一致")
        return label

    @staticmethod
    def _parse(
        spec: InstrumentSubscription, timezone: str
    ) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        """解析 IBKR 日期加开放区间格式，保留节假日及维护间歇。"""
        if spec.time_zone is None or spec.trading_hours is None:
            raise ValueError("期货合约缺少已核验时区或交易时段")
        source_zone = ZoneInfo(spec.time_zone)
        ZoneInfo(timezone)
        intervals = []
        for day in spec.trading_hours.split(";"):
            if not day:
                continue
            date, hours = day.split(":", 1)
            if hours == "CLOSED":
                continue
            for period in hours.split(","):
                begin, end = period.split("-")
                begin = f"{date}:{begin}" if ":" not in begin else begin
                end = f"{date}:{end}" if ":" not in end else end
                opened = datetime.strptime(begin, "%Y%m%d:%H%M").replace(
                    tzinfo=source_zone
                )
                closed = datetime.strptime(end, "%Y%m%d:%H%M").replace(
                    tzinfo=source_zone
                )
                if closed <= opened:
                    raise ValueError("IBKR 时段跨日必须提供显式结束日期")
                intervals.append(
                    (
                        pd.Timestamp(opened).tz_convert("UTC"),
                        pd.Timestamp(closed).tz_convert("UTC"),
                    )
                )
        if not intervals or intervals != sorted(intervals):
            raise ValueError("月份合约缺少有序开放时段")
        if any(
            previous[1] > current[0]
            for previous, current in zip(intervals, intervals[1:], strict=False)
        ):
            raise ValueError("月份合约开放时段重叠")
        return intervals

    def is_trading_minute(self, minute: Any) -> bool:
        """判断实际合约分钟，核验覆盖之外直接失败。"""
        at = pd.Timestamp(minute)
        if at.tzinfo is None:
            raise ValueError("交易分钟缺少时区")
        if at > self.intervals[-1][1]:
            raise ValueError("期货交易时段核验已过期，需要更新资格工件")
        return any(opened <= at < closed for opened, closed in self.intervals)

    def minute_to_session(self, minute: Any, direction: str = "next") -> pd.Timestamp:
        """将实际开放分钟或维护间歇关联到冻结日历的交易日。"""
        at = pd.Timestamp(minute)
        for label, (opened, closed) in self.sessions.items():
            if opened <= at < closed or (direction == "next" and at < opened):
                return label
        raise ValueError("期货日期超出已核验的交易时段")

    def session_open(self, session: Any) -> pd.Timestamp:
        """返回实际交易日最早开放时刻。"""
        return self.sessions[pd.Timestamp(session)][0]

    def session_close(self, session: Any) -> pd.Timestamp:
        """返回实际交易日最后关闭时刻。"""
        return self.sessions[pd.Timestamp(session)][1]
