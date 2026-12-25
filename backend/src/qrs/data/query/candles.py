"""按冻结数据版本读取单资产行情，按交易会话向上聚合并保留真实缺口。

查询只读取标准数据池或已核验的部署原始分钟；每次仅保留请求标的和窗口的列，不复制行情。
聚合以会话或休市分段的开盘为锚点，缺少原生柱的桶不生成完整 K 线。
"""

import math
import re
from bisect import bisect_right
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from qrs.data.assets.feed_evidence import read_projection
from qrs.data.assets.feed_index import visible_selection
from qrs.data.assets.feed_merge import feed_root
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.index import ReadonlyDataIndex
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.research.input import frozen_feed_contract, research_calendar

INTERVALS = ("1m", "5m", "10m", "15m", "1h", "4h", "1d")


def daily_market_reference(
    settings, *, calendar, timezone, currency, adjustment, through
):
    """为美股原价浏览选定观察截止前已发布的日线。与策略消费的分钟版本分开。"""
    if (calendar, timezone, currency) != (
        "XNYS",
        "America/New_York",
        "USD",
    ) or adjustment not in {"none", "raw"}:
        return None
    feed_id = "alpaca.us_equity.1d.raw"
    condition, permitted = visible_selection(settings, [feed_id])
    rows = ReadonlyDataIndex(settings)._rows(
        "SELECT revision FROM feed_revisions WHERE feed_id=? AND audit_state='passed' "
        f"AND created_at<=? AND ({condition}) "
        "ORDER BY created_at DESC, revision DESC LIMIT 1",
        (feed_id, pd.Timestamp(through).tz_convert("UTC").isoformat(), *permitted),
    )
    return f"{feed_id}@{rows[0]['revision']}" if rows else None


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
    return list(_exchange_segments(contract.calendar, first, last))


@lru_cache(maxsize=8)
def _year_calendar(name, first, last):
    """相邻页面复用同一年度的交易日历。"""
    return research_calendar(name, first + "-01-01", last + "-12-31")


@lru_cache(maxsize=32)
def _exchange_segments(name, first, last):
    """同一市场和日期范围的多个标的共享不可变会话分段，不缓存行情或校验结果。"""
    calendar = _year_calendar(name, str(first)[:4], str(last)[:4])
    rows = []
    sessions = calendar.sessions_in_range(first, last)
    schedule = calendar.schedule.loc[
        sessions, ["open", "break_start", "break_end", "close"]
    ]
    for day, opened, break_start, break_end, closed in schedule.itertuples(name=None):
        parts = (
            [(opened, break_start), (break_end, closed)]
            if pd.notna(break_start)
            else [(opened, closed)]
        )
        rows.extend((day.date().isoformat(), left, right) for left, right in parts)
    return tuple(rows)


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
    native_delta = timedelta(seconds=native)
    target_delta = timedelta(seconds=target)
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
                else raw.timestamp - native_delta
            )
            index = bisect_right(segment_opens, point) - 1
            if index < 0 or point >= segments[index][2]:
                raise ValueError("原生 K 线超出冻结交易会话，须声明对应时段合同")
            day, left, right = segments[index]
            elapsed = (point - left).total_seconds()
            if elapsed % native:
                raise ValueError("原生 K 线未对齐冻结会话网格")
            if interval == "1d":
                parts = by_day[day]
                opened, closed = parts[0][0], parts[-1][1]
                expected = sum(
                    math.ceil((b - a).total_seconds() / native) for a, b in parts
                )
            else:
                opened = left + timedelta(seconds=int(elapsed // target) * target)
                closed = min(opened + target_delta, right)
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
            close = closed if native == 86400 else min(point + native_delta, right)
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


def _minute_buckets(frame, contract, interval):
    """按冻结会话向量化定位分钟桶，元信息与实际柱共用完整性判定。"""
    duration = interval_seconds(interval)
    if interval not in allowed_intervals("1m"):
        raise ValueError("不支持的分钟聚合周期")
    if frame.empty:
        return pd.DataFrame(), 0
    frame = frame.sort_values("timestamp")
    times = frame.timestamp
    if times.dt.tz is None or times.isna().any() or times.duplicated().any():
        raise ValueError("原生分钟时间缺失、无时区或重复")
    first = times.iloc[0].tz_convert(contract.timezone).date() - timedelta(days=2)
    last = times.iloc[-1].tz_convert(contract.timezone).date() + timedelta(days=2)
    segments = session_segments(contract, first, last)
    if not segments:
        raise ValueError("分钟行情不在交易会话中")
    days, opens, ends = zip(*segments, strict=True)
    stamps = pd.DatetimeIndex(times).as_unit("ns").asi8
    starts = pd.DatetimeIndex(opens).as_unit("ns").asi8
    stops = pd.DatetimeIndex(ends).as_unit("ns").asi8
    idx = starts.searchsorted(stamps, side="right") - 1
    left, right = starts[idx], stops[idx]
    minute = 60_000_000_000
    if (idx < 0).any() or (stamps >= right).any() or ((stamps - left) % minute).any():
        raise ValueError("原生 K 线未对齐冻结会话网格")
    span = duration * 1_000_000_000
    opened = left + (stamps - left) // span * span
    closed = np.minimum(opened + span, right)
    expected = (closed - opened + minute - 1) // minute
    sessions = np.asarray(days)
    final = np.r_[sessions[1:] != sessions[:-1], True]
    if interval == "1d":
        firsts = np.flatnonzero(np.r_[True, final[:-1]])
        groups = np.cumsum(np.r_[True, final[:-1]]) - 1
        opened = starts[firsts][groups[idx]]
        closed = stops[final][groups[idx]]
        expected = np.add.reduceat((stops - starts + minute - 1) // minute, firsts)[
            groups[idx]
        ]
    rows = np.flatnonzero(np.r_[True, opened[1:] != opened[:-1]])
    counts = np.diff(np.r_[rows, len(opened)])
    full = counts == expected[rows]
    begin = rows[full]
    end = begin + counts[full] - 1
    result = pd.DataFrame(
        dict(
            opened=opened[begin],
            closed=closed[begin],
            session=sessions[idx[begin]],
            final=final[idx[end]]
            & (closed[end] == right[end])
            & (contract.calendar != "24/7"),
        )
    )
    if "open" in frame:
        op, hi, lo, cl, vol = (
            frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float).T
        )
        if not (
            np.isfinite([op, hi, lo, cl, vol]).all()
            and (lo > 0).all()
            and (vol >= 0).all()
            and (lo <= np.minimum(op, cl)).all()
            and (hi >= np.maximum(op, cl)).all()
        ):
            raise ValueError("同源行情的开高低收或成交量无效")
        result["open"] = op[begin]
        result["high"] = np.maximum.reduceat(hi, rows)[full]
        result["low"] = np.minimum.reduceat(lo, rows)[full]
        result["close"] = cl[end]
        result["volume"] = np.add.reduceat(vol, rows)[full]
    return result, int((~full).sum())


def _minute_candles(frame, contract, interval):
    """跨频冻结表以分钟开盘标时，完整桶结束时可知。"""
    result, missing = _minute_buckets(frame, contract, interval)
    bars = []
    for r in result.itertuples(index=False):
        close_at = datetime.fromtimestamp(r.closed // 1_000_000_000, UTC).isoformat()
        bars.append(
            dict(
                open_at=datetime.fromtimestamp(
                    r.opened // 1_000_000_000, UTC
                ).isoformat(),
                close_at=close_at,
                session_date=r.session,
                open=r.open,
                high=r.high,
                low=r.low,
                close=r.close,
                volume=r.volume,
                session_close=r.final,
                available_at=close_at,
            )
        )
    return bars, missing


def minute_observations(source, symbols, interval, start, end):
    """一次读取所选标的的分钟时间列。只把会话内齐全的桶计入共同基点。"""
    from types import SimpleNamespace

    scope = source["minute_scope"]
    lower, upper = pd.Timestamp(source["start"]), pd.Timestamp(source["end"])
    left = max(lower, pd.Timestamp(start)) if start else lower
    right = min(upper, pd.Timestamp(end)) if end else upper
    if left >= right:
        raise ValueError("统计窗口不在行情区间内")
    # 长区间按标的拆分读取，避免多年的分钟时间列同时驻留在内存中。
    batch = max(1, min(5, 600 // max(1, (right - left).days)))
    if len(symbols) > batch:
        for offset in range(0, len(symbols), batch):
            yield from minute_observations(
                source, symbols[offset : offset + batch], interval, start, end
            )
        return
    contract = SimpleNamespace(calendar=source["calendar"], timezone=source["timezone"])
    with open_verified_dataset_file(
        scope["root"], "one_minute_bars.parquet", scope["sha256"], reuse_digest=True
    ) as handle:
        frame = pq.read_table(
            handle,
            columns=["source_symbol", "bar_start", "session_open", "session_close"],
            filters=[
                ("source_symbol", "in", symbols),
                ("bar_start", ">=", left.tz_convert("UTC") - timedelta(days=2)),
                ("bar_start", "<", right.tz_convert("UTC") + timedelta(days=2)),
            ],
            use_threads=False,
        ).to_pandas()
    active = frame.loc[
        (frame.bar_start >= frame.session_open)
        & (frame.bar_start < frame.session_close)
    ]
    parts = active.groupby("source_symbol", observed=True)
    for symbol in symbols:
        if symbol not in parts.indices:
            continue
        part = parts.get_group(symbol)
        data = part.loc[part.bar_start >= scope["starts"][symbol]].rename(
            columns={"bar_start": "timestamp"}
        )
        if data.empty:
            continue
        try:
            buckets, _ = _minute_buckets(data, contract, interval)
        except ValueError as error:
            # 分区摘要已整体核对。单个标的的异常网格只阻止它自己参与比较。
            yield symbol, None, 0, str(error)
            continue
        keep = buckets.loc[
            (buckets.opened >= left.value) & (buckets.opened < right.value)
        ]
        if keep.empty:
            continue
        # 缺口同样占用画布。按实际首末桶之间的会话网格预算，午休与休市不计。
        first, last = keep.opened.iloc[0], keep.opened.iloc[-1]
        span = interval_seconds(interval) * 1_000_000_000
        size = 0
        sessions = set()
        for day, lo, hi in session_segments(
            contract, keep.session.iloc[0], keep.session.iloc[-1]
        ):
            if interval == "1d" and day in sessions:
                continue
            sessions.add(day)
            begin = max(0, (first - lo.value + span - 1) // span)
            finish = (min(last, hi.value - 1) - lo.value) // span
            size += max(0, finish - begin + 1)
        yield symbol, keep.closed.to_numpy() // 1_000_000_000, size, None


def _scope_frames(scope, symbols, scan_first, scan_last):
    """动态范围只读取正式分钟表中所选标的已进入回放的常规时段，不合成稀疏分钟。"""
    start = max(scan_first, min(scope["starts"][s] for s in symbols))
    if start >= scan_last:
        return {s: pd.DataFrame() for s in symbols}
    with open_verified_dataset_file(
        scope["root"], "one_minute_bars.parquet", scope["sha256"], reuse_digest=True
    ) as handle:
        frame = pq.read_table(
            handle,
            columns=[
                "source_symbol",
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
                ("source_symbol", "in", symbols),
                ("bar_start", ">=", start),
                ("bar_start", "<", scan_last),
            ],
            use_threads=False,
        ).to_pandas()
    frame = frame.loc[
        (frame.bar_start >= frame.session_open)
        & (frame.bar_start < frame.session_close)
    ]
    groups = frame.groupby("source_symbol", observed=True)
    frames = {}
    for symbol in symbols:
        if symbol not in groups.indices:
            frames[symbol] = pd.DataFrame()
            continue
        part = groups.get_group(symbol)
        frames[symbol] = (
            part.loc[part.bar_start >= scope["starts"][symbol]]
            .drop(columns="source_symbol")
            .rename(columns={"bar_start": "timestamp"})
        )
    return frames


def _scope_minutes(scope, symbol, scan_first, scan_last):
    """单标的分页与批量读取共用回放起点与常规交易时段。"""
    return _scope_frames(scope, [symbol], scan_first, scan_last)[symbol]


def _scan_window(left, right, timezone):
    """补足两端会话，保留跨午夜及夏令时边界。"""
    local_first = (left.tz_convert(timezone) - pd.Timedelta(days=2)).date()
    local_last = (right.tz_convert(timezone) + pd.Timedelta(days=2)).date()
    return (
        pd.Timestamp(local_first, tz=timezone).tz_convert("UTC"),
        pd.Timestamp(local_last + timedelta(days=1), tz=timezone).tz_convert("UTC"),
    )


def minute_price_caches(source, symbols, start, end):
    """只合并同一窗口，跨度过大时沿用逐只分页，限制同时驻留的原生分钟数。"""
    if len(symbols) < 2 or not source.get("minute_scope"):
        return {}
    if any(t and pd.Timestamp(t).tzinfo is None for t in (start, end)):
        raise ValueError("比较区间须带时区")
    left, right = pd.Timestamp(source["start"]), pd.Timestamp(source["end"])
    first, last = _scan_window(
        max(left, pd.Timestamp(start)) if start else left,
        min(right, pd.Timestamp(end)) if end else right,
        source["timezone"],
    )
    if first >= last or (last - first) * len(symbols) > pd.Timedelta(days=600):
        return {}
    frames = _scope_frames(source["minute_scope"], symbols, first, last)
    return {
        symbol: dict(start=first, end=last, frame=frame)
        for symbol, frame in frames.items()
    }


_BAR_COLUMNS = (
    "symbol",
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "available_at",
)


@read_projection
def feed_candles(
    settings,
    source,
    *,
    interval,
    start=None,
    end=None,
    limit=1000,
    direction="backward",
    _minute_cache=None,
    _daily_cache=None,
):
    """读取有界视窗及同一聚合桶所需原生柱，返回可继续向两侧读取的边界。"""
    if not 1 <= limit <= 2000:
        raise ValueError("K 线页大小须为 1 至 2000")
    if direction not in {"backward", "forward"}:
        raise ValueError("K 线读取方向须为 backward 或 forward")
    scope = source.get("minute_scope")
    journal = source.get("journal_contracts", {})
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
    elif versions[0] in journal:
        contract = journal[versions[0]]
    else:
        contract, manifest = frozen_feed_contract(
            settings,
            versions[0],
            require_research=False,
            symbols=[source["instrument_id"]],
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
    scan_first, scan_last = _scan_window(left, right, contract.timezone)
    local_first = scan_first.tz_convert(contract.timezone).date()
    local_last = scan_last.tz_convert(contract.timezone).date() - timedelta(days=1)
    bars = []
    incomplete = count = 0
    active = {v[1] for t, v in (evidence or {}).items() if scan_first <= t < scan_last}
    for version in versions:
        if evidence is not None:
            if version not in active:
                continue
            if version in journal:
                contract = journal[version]
            else:
                contract, manifest = frozen_feed_contract(
                    settings,
                    version,
                    require_research=False,
                    symbols=[source["instrument_id"]],
                )
        if version in journal:
            frame = pd.DataFrame.from_records(
                [
                    (t, *actual[t], claim[3])
                    for t, claim in evidence.items()
                    if claim[1] == version and scan_first <= t < scan_last
                ],
                columns=[
                    "timestamp",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "available_at",
                ],
            )
        elif scope is not None:
            # 同一次走势请求的后续页可能完全落在上一页已校验的扫描区间。
            # 只暂存当前请求、当前标的的一批原始分钟，不跨请求缓存价格。
            if (
                _minute_cache
                and _minute_cache["start"] <= scan_first
                and scan_last <= _minute_cache["end"]
            ):
                frame = _minute_cache["frame"]
                if not frame.empty:
                    frame = frame.loc[
                        (frame.timestamp >= scan_first) & (frame.timestamp < scan_last)
                    ]
            else:
                frame = _scope_minutes(
                    scope, source["instrument_id"], scan_first, scan_last
                )
                if _minute_cache is not None:
                    _minute_cache.update(start=scan_first, end=scan_last, frame=frame)
            if len(frame) > 1_000_000:
                raise ValueError("K 线原生输入超过一百万条，请缩小查询窗口")
        elif contract.frequency == "1d" and manifest.get("fact_batches"):
            # 批次中的修订可能和原值共存，必须由数据池选择有效键和真实可知时刻。
            cache = _daily_cache if _daily_cache is not None else {}
            symbol = source["instrument_id"]
            window = (version, local_first, local_last)
            if cache.get("window") != window:
                frame = read_feed_frame(
                    ReadonlyDataIndex(settings),
                    *version.split("@"),
                    symbols=cache.get("symbols", [symbol]),
                    start=local_first.isoformat(),
                    end_exclusive=(local_last + timedelta(days=1)).isoformat(),
                    fixed_membership=False,
                    allow_missing_symbols=True,
                    display_columns=_BAR_COLUMNS,
                )
                cache.update(window=window, frame=frame)
            frame = cache["frame"]
            if not frame.empty:
                frame = frame.loc[frame.symbol.eq(symbol)]
            if not frame.empty and source.get("through"):
                frame = frame.loc[
                    pd.to_datetime(frame.available_at, utc=True)
                    <= pd.Timestamp(source["through"])
                ]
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
                    reuse_digest=True,
                ) as handle:
                    frame = pq.read_table(
                        handle,
                        columns=list(_BAR_COLUMNS),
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
        if scope is not None:
            batch, missing = _minute_candles(frame, contract, interval)
        else:
            batch, missing = aggregate_candles(
                frame,
                contract,
                interval,
                evidence=evidence,
                version=version,
                actual=actual,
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
            if interval == "1d":
                # 一个交易日只有一个开盘点，午休和夏令时切换都不增加日线桶。
                if day in gap_days:
                    continue
                gap_days.add(day)
                points = (segment_start,)
            else:
                points = pd.date_range(
                    segment_start,
                    segment_end,
                    freq=pd.Timedelta(seconds=duration),
                    inclusive="left",
                )
            for point in points:
                if first_at <= point <= last_at and point not in known:
                    gaps.append(point.isoformat())
                    if len(gaps) > 10000:
                        raise ValueError("窗口内缺失行情超过一万根，请缩小查询窗口")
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
