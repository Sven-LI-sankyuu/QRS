"""把两端既有决策和真实权益投影为 K 线复盘，保持事件和价格来源独立。"""

from bisect import bisect_right

import numpy as np
import pandas as pd

from qrs.strategy.query.activity import activity_response
from qrs.strategy.query.activity_models import ActivityPoint
from qrs.strategy.query.review_models import ReviewEquity, ReviewEquityPoint


def has_intraday_observations(times, calendar, timezone):
    """同一交易日有多个真实时刻才具备日内能力，夏令时日长变化不算日内。"""
    values = pd.to_datetime(list(times), utc=True).drop_duplicates().sort_values()
    if len(values) < 2:
        return False
    if calendar == "24/7":
        days = (values.tz_convert(timezone) - pd.Timedelta(nanoseconds=1)).date
    else:
        from qrs.data.instruments.calendar import session_dates

        days = session_dates([at.isoformat() for at in values], calendar, timezone)
    return pd.Index(days).duplicated().any().item()


def candle_activity(read_activity, bars, source_id, revision):
    """只给真实 K 线区间内的已验证事件归组，原始时刻和关联决策保留。"""
    if not bars:
        return None
    first, last = bars[0].session_date, bars[-1].session_date
    rows, cursor = [], 0
    while True:
        result = read_activity(
            start=first, end=last, detail=True, cursor=cursor, limit=500
        )
        rows.extend(item.model_dump() for item in result.items)
        if len(rows) > 20000:
            raise ValueError("当前 K 线窗口超过两万条活动，请缩小查询窗口")
        if result.next_cursor is None:
            break
        cursor = result.next_cursor
    opens = [pd.Timestamp(bar.open_at).timestamp() for bar in bars]
    grouped = {}
    for row in rows:
        at = row["at"]
        if not at:
            continue
        anchor = (
            (row.get("execution_bar_open_at") or at)
            if row.get("time_precision") == "bar"
            else at
        )
        moment = pd.Timestamp(anchor).timestamp()
        index = bisect_right(opens, moment) - 1
        if index < 0:
            continue
        bar = bars[index]
        if row.get("execution_bar_close_at") and pd.Timestamp(
            row["execution_bar_close_at"]
        ) > pd.Timestamp(bar.close_at):
            continue
        end = pd.Timestamp(bar.close_at).timestamp()
        final_close = moment == end and (
            index == len(bars) - 1 or opens[index + 1] > end
        )
        if moment < end or final_close:
            grouped.setdefault(index, []).append(row)
    evidence = {key: value.model_dump() for key, value in result.evidence.items()}
    response = activity_response(source_id, revision, "single", evidence, rows)
    points = []
    for index, items in grouped.items():
        summary = activity_response(source_id, revision, "single", evidence, items)
        if summary.days:
            values = summary.days[0].model_dump()
            values["session_date"] = bars[index].session_date
            points.append(ActivityPoint(date=bars[index].open_at, **values))
    return response.model_copy(
        update={"points": sorted(points, key=lambda item: item.date)}
    )


def observed_equity(
    source_id, revision, frame, capital, daily, *, start=None, end=None, limit=5000
):
    """用真实观测计算回撤，再按极值取样；日终覆盖不足时不声称包含关系。"""
    if not 4 <= limit <= 10000:
        raise ValueError("日内权益返回上限须为 4 至 10000")
    if frame.empty:
        return ReviewEquity(
            source_id=source_id,
            revision=revision,
            available=False,
            reason="本次来源没有真实日内权益观测",
        )
    if any(pd.Timestamp(value).tzinfo is None for value in frame["at"]):
        raise ValueError("日内权益时刻缺少时区")
    data = frame.copy()
    data["_moment"] = pd.to_datetime(data["at"], utc=True)
    data = data.sort_values("_moment").reset_index(drop=True)
    moments = pd.to_datetime(data["at"], utc=True)
    if (
        moments.duplicated().any()
        or not np.isfinite(data.equity).all()
        or (data.equity < 0).any()
        or not np.isfinite(capital)
        or capital <= 0
    ):
        raise ValueError("日内权益时刻重复或金额无效")
    base_equity = capital
    if start:
        if pd.Timestamp(start).tzinfo is None:
            raise ValueError("权益窗口须包含时区")
        previous = data.loc[moments < pd.Timestamp(start)].tail(1)
        if not previous.empty:
            base_equity = float(previous.iloc[0].equity)
        data = pd.concat(
            [previous, data.loc[moments >= pd.Timestamp(start)]], ignore_index=True
        )
    if end:
        if pd.Timestamp(end).tzinfo is None:
            raise ValueError("权益窗口须包含时区")
        data = data.loc[
            pd.to_datetime(data["at"], utc=True) < pd.Timestamp(end)
        ].reset_index(drop=True)
    if data.empty:
        return ReviewEquity(
            source_id=source_id,
            revision=revision,
            available=True,
            reason="该窗口没有真实日内权益观测",
        )
    for row in data.itertuples():
        if (
            pd.notna(getattr(row, "cash", None))
            and pd.notna(getattr(row, "market_value", None))
            and abs(row.equity - row.cash - row.market_value)
            > max(1e-6, abs(row.equity) * 1e-10)
        ):
            raise ValueError("日内权益与现金及持仓市值不符")
    values = data.equity.to_numpy(dtype=float)
    peaks = np.maximum.accumulate(np.r_[base_equity, values])[1:]
    drawdowns = (values / peaks - 1) * 100
    mapping = dict(zip(pd.to_datetime(data["at"], utc=True), values, strict=True))
    daily_points = [
        row
        for row in daily
        if pd.Timestamp(data["at"].iloc[0])
        <= pd.Timestamp(row["at"])
        <= pd.Timestamp(data["at"].iloc[-1])
    ]
    covered = bool(daily_points) and all(
        pd.Timestamp(row["at"]) in mapping
        and abs(mapping[pd.Timestamp(row["at"])] - row["equity"]) <= 1e-6
        for row in daily_points
    )
    daily_values = [row["equity"] for row in daily_points]
    daily_dd = (
        float(
            (
                (
                    np.r_[base_equity, daily_values]
                    / np.maximum.accumulate(np.r_[base_equity, daily_values])
                    - 1
                )
                * 100
            ).min()
        )
        if daily_values
        else None
    )
    maximum = float(drawdowns.min())
    if covered and daily_dd is not None and maximum > daily_dd + 1e-8:
        raise ValueError("同范围盘中回撤小于日终回撤，权益观测不一致")
    indices = set(range(len(data)))
    if len(data) > limit:
        indices = {0, len(data) - 1, int(values.argmin()), int(drawdowns.argmin())}
        daily_at = {pd.Timestamp(row["at"]) for row in daily_points}
        indices.update(
            index
            for index, at in enumerate(pd.to_datetime(data["at"], utc=True))
            if at in daily_at
        )
        if "net_position" in data:
            positions = data.net_position
            changed = positions.ne(positions.shift()) & ~(
                positions.isna() & positions.shift().isna()
            )
            for index in np.flatnonzero(changed):
                indices.update((max(0, int(index) - 1), int(index)))
        if len(indices) > limit:
            raise ValueError("窗口内实际仓位变化超过权益返回上限，请缩小查询窗口")
        remaining = limit - len(indices)
        if remaining >= 2:
            for part in np.array_split(np.arange(len(data)), remaining // 2):
                indices.update(
                    (int(part[values[part].argmin()]), int(part[values[part].argmax()]))
                )
    points = []
    for index in sorted(indices):
        row = data.iloc[index]
        points.append(
            ReviewEquityPoint(
                at=pd.Timestamp(row["at"]).isoformat(),
                session_date=row.get("session_date"),
                equity=float(row.equity),
                cash=float(row.cash) if pd.notna(row.get("cash")) else None,
                market_value=float(row.market_value)
                if pd.notna(row.get("market_value"))
                else None,
                net_position=float(row.net_position)
                if pd.notna(row.get("net_position"))
                else None,
                return_pct=(float(row.equity) / capital - 1) * 100,
                drawdown_pct=float(drawdowns[index]),
            )
        )
    return ReviewEquity(
        source_id=source_id,
        revision=revision,
        available=True,
        points=points,
        observed_count=len(data),
        sampled=len(points) < len(data),
        max_drawdown_pct=maximum,
        daily_max_drawdown_pct=daily_dd,
        daily_endpoints_covered=covered,
        reason=None
        if covered
        else "日内观测未完整包含同范围日终端点，分别报告已观测回撤",
    )
