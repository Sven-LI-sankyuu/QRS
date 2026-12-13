"""按冻结数据版本读取单资产行情，按交易会话向上聚合并保留真实缺口。

查询只读取标准数据池的已验账对象；每次仅保留请求标的和窗口的列，不复制行情。
聚合以会话或休市分段的开盘为锚点，缺少原生柱的桶不生成完整 K 线。
"""

import math
import re
from bisect import bisect_right
from datetime import timedelta

import pandas as pd
import pyarrow.parquet as pq

from qrs.data.assets.feed_merge import feed_root
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.research.input import frozen_feed_contract, research_calendar

INTERVALS = ("1m", "5m", "10m", "15m", "1h", "4h", "1d")


def interval_seconds(value):
    """解析固定原生周期，禁止把未知频率补成日线。"""
    match = re.fullmatch(r"([1-9]\d*)(m|h|d)", value)
    if match is None:
        raise ValueError(f"K 线不支持该原生周期: {value}")
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def allowed_intervals(native):
    """只开放原生周期及其整数倍，日线聚合按完整交易会话处理。"""
    size = interval_seconds(native)
    return [
        value
        for value in dict.fromkeys((native, *INTERVALS))
        if interval_seconds(value) >= size and interval_seconds(value) % size == 0
    ]


def session_segments(contract, first, last):
    """取得真实交易日和休市分段；连续市场以其冻结时区的午夜分日。"""
    if contract.calendar == "24/7":
        days = pd.date_range(first, last, freq="D", tz=contract.timezone)
        return [
            (
                day.date().isoformat(),
                day.tz_convert("UTC"),
                (day + pd.DateOffset(days=1)).tz_convert("UTC"),
            )
            for day in days
        ]
    calendar = research_calendar(contract.calendar, first, last)
    rows = []
    for day in calendar.sessions_in_range(first, last):
        opened, closed = calendar.session_open(day), calendar.session_close(day)
        break_start, break_end = (
            calendar.session_break_start(day),
            calendar.session_break_end(day),
        )
        parts = (
            [(opened, break_start), (break_end, closed)]
            if pd.notna(break_start)
            else [(opened, closed)]
        )
        rows.extend((day.date().isoformat(), left, right) for left, right in parts)
    return rows


def aggregate_candles(
    frame, contract, interval, *, evidence=None, version=None, actual=None
):
    """独立按 OHLCV 聚合，缺失桶丢出画布并报告数量，不补价或补量。"""
    native = interval_seconds(contract.frequency)
    target = interval_seconds(interval)
    if interval not in allowed_intervals(contract.frequency):
        raise ValueError("展示周期必须为原生周期的整数倍，禁止细分或不对齐聚合")
    if frame.empty:
        return [], 0
    data = frame.copy()
    if any(pd.Timestamp(value).tzinfo is None for value in data.timestamp):
        raise ValueError("原生 K 线时刻缺少时区")
    data["timestamp"] = pd.to_datetime(data.timestamp, utc=True)
    first = (
        (data.timestamp.min().tz_convert(contract.timezone) - pd.Timedelta(days=2))
        .date()
        .isoformat()
    )
    last = (
        (data.timestamp.max().tz_convert(contract.timezone) + pd.Timedelta(days=2))
        .date()
        .isoformat()
    )
    segments = session_segments(contract, first, last)
    segment_opens = [left for _, left, _ in segments]
    by_day = {}
    for day, left, right in segments:
        by_day.setdefault(day, []).append((left, right))
    buckets = {}
    origins = {}
    seen = set()
    for raw in data.itertuples():
        values = [raw.open, raw.high, raw.low, raw.close, raw.volume]
        if (
            not all(math.isfinite(float(value)) for value in values)
            or (contract.data_kind != "futures_bars" and min(values[:4]) <= 0)
            or raw.volume < 0
            or not raw.low
            <= min(raw.open, raw.close)
            <= max(raw.open, raw.close)
            <= raw.high
        ):
            raise ValueError("同源行情的开高低收或成交量无效")
        if native == 86400:
            day = raw.timestamp.tz_convert(contract.timezone).date().isoformat()
            parts = by_day.get(day, [])
            if not parts:
                raise ValueError("日线时间落在冻结日历的非交易日")
            opened, closed = parts[0][0], parts[-1][1]
            bucket = (day, opened, closed, 1)
            point = opened
        else:
            if contract.time_basis not in {"bar_start", "bar_end", "bar_close"}:
                raise ValueError("盘中 K 线缺少明确的原生起止时间口径")
            point = (
                raw.timestamp
                if contract.time_basis == "bar_start"
                else raw.timestamp - pd.Timedelta(seconds=native)
            )
            index = bisect_right(segment_opens, point) - 1
            if index < 0 or point >= segments[index][2]:
                raise ValueError("原生 K 线超出冻结交易会话，须声明对应时段合同")
            day, left, right = segments[index]
            if (point - left).total_seconds() % native:
                raise ValueError("原生 K 线未对齐冻结会话网格")
            if interval == "1d":
                parts = by_day[day]
                opened, closed = parts[0][0], parts[-1][1]
                expected = sum(
                    math.ceil((b - a).total_seconds() / native) for a, b in parts
                )
            else:
                opened = left + pd.Timedelta(
                    seconds=int((point - left).total_seconds() // target) * target
                )
                closed = min(opened + pd.Timedelta(seconds=target), right)
                expected = math.ceil((closed - opened).total_seconds() / native)
            bucket = (day, opened, closed, expected)
        if evidence is not None:
            claim = evidence.get(point)
            if (
                not claim
                or claim[1] != version
                or (actual and point in actual and tuple(values) != actual[point])
            ):
                continue
            close = (
                closed
                if native == 86400
                else min(point + pd.Timedelta(seconds=native), right)
            )
            if (
                close != claim[2]
                or pd.isna(raw.available_at)
                or pd.Timestamp(raw.available_at) > claim[3]
            ):
                continue
            origins.setdefault(bucket, set()).add(claim[0])
        if point in seen:
            raise ValueError("同一原生 K 线时刻重复")
        seen.add(point)
        buckets.setdefault(bucket, []).append(
            (point, *values, getattr(raw, "available_at", None))
        )
    bars, incomplete = [], 0
    for (day, opened, closed, expected), rows in sorted(
        buckets.items(), key=lambda item: item[0][1]
    ):
        releases = origins.get((day, opened, closed, expected), set())
        if len(rows) != expected or len(releases) > 1:
            incomplete += 1
            continue
        rows.sort()
        bars.append(
            dict(
                **(
                    dict(input_version=version, release_id=next(iter(releases)))
                    if releases
                    else {}
                ),
                open_at=opened.isoformat(),
                close_at=closed.isoformat(),
                session_date=day,
                open=float(rows[0][1]),
                high=max(float(row[2]) for row in rows),
                low=min(float(row[3]) for row in rows),
                close=float(rows[-1][4]),
                volume=sum(float(row[5]) for row in rows),
                session_close=contract.calendar != "24/7"
                and closed == by_day[day][-1][1],
                available_at=max(
                    [
                        closed,
                        *(pd.Timestamp(row[6]) for row in rows if pd.notna(row[6])),
                    ]
                ).isoformat(),
            )
        )
    return bars, incomplete


def _scope_minutes(scope, symbol, scan_first, scan_last):
    """动态范围只读取正式分钟表中该标的已进入回放的常规时段，不合成稀疏分钟。"""
    start = max(scan_first, scope["starts"][symbol])
    if start >= scan_last:
        return pd.DataFrame()
    with open_verified_dataset_file(
        scope["root"], "one_minute_bars.parquet", scope["sha256"]
    ) as handle:
        frame = pq.read_table(
            handle,
            columns=[
                "bar_start",
                "session_open",
                "session_close",
                "open",
                "high",
                "low",
                "close",
                "volume",
            ],
            filters=[
                ("source_symbol", "=", symbol),
                ("bar_start", ">=", start),
                ("bar_start", "<", scan_last),
            ],
            use_threads=False,
        ).to_pandas()
    frame = frame.loc[
        (frame.bar_start >= frame.session_open)
        & (frame.bar_start < frame.session_close)
    ]
    if len(frame) > 1_000_000:
        raise ValueError("K 线原生输入超过一百万条，请缩小查询窗口")
    return frame.rename(columns={"bar_start": "timestamp"})


def feed_candles(
    settings,
    source,
    *,
    interval,
    start=None,
    end=None,
    limit=1000,
    direction="backward",
):
    """读取有界视窗及同一聚合桶所需原生柱，返回可继续向两侧读取的边界。"""
    if not 1 <= limit <= 2000:
        raise ValueError("K 线页大小须为 1 至 2000")
    if direction not in {"backward", "forward"}:
        raise ValueError("K 线读取方向须为 backward 或 forward")
    scope = source.get("minute_scope")
    actual = {}
    evidence = None
    if "evidence" in source:
        evidence = {
            t: v
            for (sym, t), v in source["evidence"].items()
            if sym == source["instrument_id"]
        }
        actual = {
            t: v
            for (sym, t), v in source.get("actual_bars", {}).items()
            if sym == source["instrument_id"]
        }
        versions = source["input_versions"]
    else:
        versions = [f"{source.get('feed_id')}@{source.get('feed_revision')}"]
    if scope is not None:
        from types import SimpleNamespace

        contract = SimpleNamespace(
            frequency="1m",
            time_basis="bar_start",
            calendar=source["calendar"],
            timezone=source["timezone"],
            data_kind="cross_frequency_bars",
        )
    else:
        contract, manifest = frozen_feed_contract(
            settings,
            versions[0],
            require_research=False,
        )
    if interval not in allowed_intervals(contract.frequency):
        raise ValueError("展示周期必须为原生周期的整数倍，禁止细分或不对齐聚合")
    lower = pd.Timestamp(source["start"])
    upper = pd.Timestamp(source["end"])
    if (start and pd.Timestamp(start).tzinfo is None) or (
        end and pd.Timestamp(end).tzinfo is None
    ):
        raise ValueError("K 线窗口边界须包含时区")
    bound_right = min(pd.Timestamp(end), upper) if end else upper
    bound_left = max(pd.Timestamp(start), lower) if start else lower
    right = bound_right
    if right.tzinfo is None:
        raise ValueError("K 线窗口边界须包含时区")
    duration = interval_seconds(interval)
    days = (
        math.ceil(limit * duration / (86400 if contract.calendar == "24/7" else 23400))
        * 2
        + 7
    )
    left = (
        max(bound_left, right - pd.Timedelta(days=days))
        if direction == "backward"
        else bound_left
    )
    if direction == "forward":
        right = min(bound_right, left + pd.Timedelta(days=days))
    if left.tzinfo is None or left >= right:
        raise ValueError("K 线窗口须为有效带时区半开区间")
    local_first = (left.tz_convert(contract.timezone) - pd.Timedelta(days=2)).date()
    local_last = (right.tz_convert(contract.timezone) + pd.Timedelta(days=2)).date()
    scan_first = pd.Timestamp(local_first, tz=contract.timezone).tz_convert("UTC")
    scan_last = pd.Timestamp(
        local_last + timedelta(days=1), tz=contract.timezone
    ).tz_convert("UTC")
    bars = []
    incomplete = count = 0
    active = {v[1] for t, v in (evidence or {}).items() if scan_first <= t < scan_last}
    for version in versions:
        if evidence is not None:
            if version not in active:
                continue
            contract, manifest = frozen_feed_contract(
                settings, version, require_research=False
            )
        if scope is not None:
            frame = _scope_minutes(
                scope, source["instrument_id"], scan_first, scan_last
            )
        else:
            tables = []
            for entry in manifest["partitions"]:
                if (
                    source["instrument_id"] not in entry["symbols"]
                    or pd.Timestamp(entry["last"]) < scan_first
                    or pd.Timestamp(entry["start"]) >= scan_last
                ):
                    continue
                with open_verified_dataset_file(
                    feed_root(settings, version.split("@")[0]),
                    entry["file"],
                    entry["sha256"],
                ) as handle:
                    columns = [
                        "symbol",
                        "timestamp",
                        "open",
                        "high",
                        "low",
                        "close",
                        "volume",
                        "available_at",
                    ]
                    frame = pq.read_table(
                        handle,
                        columns=columns,
                        filters=[
                            ("symbol", "=", source["instrument_id"]),
                            ("timestamp", ">=", scan_first),
                            ("timestamp", "<", scan_last),
                        ],
                    ).to_pandas()
                if source.get("through"):
                    frame = frame.loc[
                        pd.to_datetime(frame.available_at, utc=True)
                        <= pd.Timestamp(source["through"])
                    ]
                count += len(frame)
                if count > 1_000_000:
                    raise ValueError("K 线原生输入超过一百万条，请缩小查询窗口")
                tables.append(frame)
            frame = pd.concat(tables, ignore_index=True) if tables else pd.DataFrame()
        if not frame.empty and source.get("availability_policy") == "session_close":
            frame = frame.drop(columns=["available_at"])
        batch, missing = aggregate_candles(
            frame, contract, interval, evidence=evidence, version=version, actual=actual
        )
        bars.extend(batch)
        incomplete += missing
    bars.sort(key=lambda bar: pd.Timestamp(bar["open_at"]))
    bars = [
        bar
        for bar in bars
        if lower <= pd.Timestamp(bar["open_at"]) < upper
        and left <= pd.Timestamp(bar["open_at"]) < right
        and (
            not source.get("through")
            or pd.Timestamp(bar["close_at"]) <= pd.Timestamp(source["through"])
        )
    ]
    selected = bars[-limit:] if direction == "backward" else bars[:limit]
    gaps = []
    if selected:
        known = {pd.Timestamp(bar["open_at"]) for bar in selected}
        first_at, last_at = min(known), max(known)
        gap_days = set()
        for day, segment_start, segment_end in session_segments(
            contract, local_first, local_last
        ):
            if interval == "1d" and day in gap_days:
                continue
            gap_days.add(day)
            for point in pd.date_range(
                segment_start,
                segment_end,
                freq=pd.Timedelta(seconds=duration),
                inclusive="left",
            ):
                if first_at <= point <= last_at and point not in known:
                    gaps.append(point.isoformat())
                    if len(gaps) > 10000:
                        raise ValueError("窗口内缺失行情超过一万根，请缩小查询窗口")
        # 日线跨午休仍只对应同一个交易日。
        if interval == "1d":
            gaps = list(dict.fromkeys(gaps))
    return dict(
        source_id=source["source_id"],
        revision=source["revision"],
        interval=interval,
        bars=selected,
        incomplete_buckets=incomplete,
        gaps=gaps,
        has_more_before=bool(
            left > bound_left or (direction == "backward" and len(bars) > limit)
        ),
        has_more_after=bool(
            right < bound_right or (direction == "forward" and len(bars) > limit)
        ),
        window_start=left.isoformat(),
        window_end=right.isoformat(),
    )
