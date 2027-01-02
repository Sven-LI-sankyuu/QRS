"""把两端既有决策和真实权益投影为 K 线复盘，保持事件和价格来源独立。"""

from bisect import bisect_right
from functools import partial

import numpy as np
import pandas as pd

from qrs.data.assets.feed_evidence import read_operation
from qrs.strategy.query.activity import activity_response, review_symbol
from qrs.strategy.query.activity_models import ActivityPoint
from qrs.strategy.query.review_models import (
    CandleBar,
    ReviewEquity,
    ReviewEquityPoint,
    ReviewPricePath,
)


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


def select_instrument(source, instrument):
    """仅允许查询原运行的明确交易标的。"""
    instrument = instrument or source["instrument_id"]
    if not instrument or instrument not in source["symbols"]:
        raise ValueError("请指定冻结交易范围内的单个标的")
    return {**source, "instrument_id": instrument}


def _window_rows(read_activity, first, last, instrument, symbols, *, fills_only=False):
    """先按交易日取完整分页，再按冻结标的身份筛选。"""
    rows, cursor = [], 0
    while True:
        result = read_activity(
            start=first,
            end=last,
            detail=True,
            fills_only=fills_only,
            cursor=cursor,
            limit=500,
        )
        rows.extend(
            item.model_dump()
            for item in result.items
            if instrument is None
            or review_symbol(item.instrument_id, symbols) == instrument
        )
        if len(rows) > 20000:
            raise ValueError("当前 K 线窗口超过两万条活动，请缩小查询窗口")
        if result.next_cursor is None:
            break
        cursor = result.next_cursor
    return rows, result.evidence


def _bar_groups(bars, rows):
    """走势图和 K 线共用半开区间、会话收盘与柱级精度规则。"""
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
        final_close = (
            moment == end
            and bar.session_close
            and row["session_date"] == bar.session_date
        )
        if moment < end or final_close:
            grouped.setdefault(index, []).append(row)
    return grouped


def candle_activity(
    read_activity,
    bars,
    source_id,
    revision,
    instrument=None,
    symbols=(),
    *,
    fills_only=False,
):
    """只给真实 K 线区间内的已验证事件归组，原始时刻和关联决策保留。"""
    if not bars:
        return None
    rows, evidence = _window_rows(
        read_activity,
        bars[0].session_date,
        bars[-1].session_date,
        instrument,
        symbols,
        fills_only=fills_only,
    )
    grouped = _bar_groups(bars, rows)
    evidence = {key: value.model_dump() for key, value in evidence.items()}
    response = activity_response(
        source_id,
        revision,
        "single",
        evidence,
        [item for group in grouped.values() for item in group],
    )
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
    # 批量选行，避免每个观测都构造混合类型的 Series。
    ordered = sorted(indices)
    for index, row in zip(ordered, data.iloc[ordered].itertuples(), strict=True):
        points.append(
            ReviewEquityPoint(
                at=pd.Timestamp(row.at).isoformat(),
                session_date=getattr(row, "session_date", None),
                equity=float(row.equity),
                pnl=float(row.equity - (values[index - 1] if index else base_equity))
                if index or not start
                else None,
                cash=float(row.cash) if pd.notna(getattr(row, "cash", None)) else None,
                market_value=float(row.market_value)
                if pd.notna(getattr(row, "market_value", None))
                else None,
                net_position=float(row.net_position)
                if pd.notna(getattr(row, "net_position", None))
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


def _price_trades(path, source, read_activity, bars=None, quotes=None):
    """只给有价格的时点附带策略实际成交笔数，日终原价按已核对交易日匹配。"""
    if not read_activity or not path["prices"]:
        return path
    if quotes is None:
        quotes = [p for p in path["prices"] if p["close"] is not None]
    if not quotes:
        return path
    first = bars[0].session_date if bars else quotes[0]["date"]
    last = bars[-1].session_date if bars else quotes[-1]["date"]
    try:
        rows, evidence = _window_rows(
            read_activity,
            first,
            last,
            source["instrument_id"],
            source["symbols"],
            fills_only=True,
        )
    except (ValueError, OSError) as error:
        return {**path, "trade_reason": str(error)}
    fills = evidence.get("fills")
    if fills and fills.state == "observed":
        if fills.reason:
            path["trade_note"] = fills.reason
    elif fills and fills.state != "complete":
        path["trade_reason"] = fills.reason or "成交记录覆盖范围不完整"
    trades = [
        r
        for r in rows
        if r["kind"] == "fill" and r["scope"] == "strategy" and r["side"]
    ]
    if bars:
        groups = _bar_groups(bars, trades)
    else:
        index = {q["date"]: i for i, q in enumerate(quotes)}
        groups = {}
        for row in trades:
            if row["session_date"] in index:
                groups.setdefault(index[row["session_date"]], []).append(row)
    for i, items in groups.items():
        for side in ("buy", "sell"):
            field = side + "_count"
            quotes[i][field] = quotes[i].get(field, 0) + sum(
                item["side"] == side for item in items
            )
    return path


def _full_price_window(source, start, end):
    """用户窗口覆盖全部已消费区间时，与原生完整走势采用相同边界。"""
    if any(value and pd.Timestamp(value).tzinfo is None for value in (start, end)):
        raise ValueError("行情窗口须带时区")
    if start and end and pd.Timestamp(start) >= pd.Timestamp(end):
        raise ValueError("行情窗口须为有效半开区间")
    return (start is None or pd.Timestamp(start) <= pd.Timestamp(source["start"])) and (
        end is None or pd.Timestamp(end) >= pd.Timestamp(source["end"])
    )


def review_prices(
    settings,
    source,
    instrument_id,
    interval,
    start=None,
    end=None,
    *,
    read_activity=None,
    base=None,
    minute_cache=None,
):
    """只对明确选择的标的读取同一版本价格，按原生会话分页，空桶保留断点。"""
    from qrs.data.query.candles import feed_candles, interval_seconds

    if not source:
        raise ValueError("缺少可核对的价格版本")
    source = select_instrument(source, instrument_id)
    if source.get("price_adjustment") in (None, "unknown", "per_record"):
        raise ValueError("无法确认价格调整口径")
    if "read_closes" in source:
        if interval != "1d":
            raise ValueError("本次运行只有日终收盘价")
        path = source["read_closes"](instrument_id, start, end)
        return _price_trades(_check_base(path, base), source, read_activity)
    if (
        "read_price_path" in source
        and interval == source["native_interval"]
        and _full_price_window(source, start, end)
    ):
        path, bars, quotes = source["read_price_path"](
            instrument_id, trades=bool(read_activity)
        )
        return _price_trades(
            _check_base(path, base), source, read_activity, bars, quotes
        )
    values = {}
    bars, quotes = [], []
    if minute_cache is None:
        minute_cache = {}
    while True:
        if "read_price_page" in source:
            page = source["read_price_page"](instrument_id, interval, start, end)
        else:
            page = feed_candles(
                settings,
                source,
                interval=interval,
                start=start,
                end=end,
                direction="forward",
                limit=2000,
                _minute_cache=minute_cache,
            )
        for b in page["bars"]:
            at = b["close_at"]
            if b["available_at"] and pd.Timestamp(b["available_at"]) > pd.Timestamp(at):
                at = b["available_at"]
            if interval == "1d" and "read_price_page" in source:
                # 部署以交易日对齐日线，at 仍是当时真正可知的时刻。
                key = b["session_date"]
                if key in values and values[key]["close"] is not None:
                    raise ValueError("同一交易日有多条收盘价，无法对齐")
                values[key] = dict(date=key, at=at, close=b["close"])
            elif b.get("input_version") in source.get("journal_contracts", {}):
                # 网关补发的多根分钟可能同时可知。走势以秒末最新收盘价展示，
                # 同一批共用成交计数，K 线仍逐根保留原始时钟。
                at = key = pd.Timestamp(at).ceil("s").isoformat()
                values.setdefault(key, dict(date=key, at=at))["close"] = b["close"]
            else:
                key = (
                    b["session_date"]
                    if interval == "1d" and at == b["close_at"]
                    else at
                )
                if key in values:
                    raise ValueError("同一时刻有多条收盘价，无法对齐")
                values[key] = dict(date=key, at=at, close=b["close"])
            if read_activity:
                # 行情可知时间可能晚于后续柱。按开盘顺序关联成交，再按可知时间展示。
                bars.append(CandleBar.model_validate(b))
                quotes.append(values[key])
        for gap in page["gaps"]:
            at = pd.Timestamp(gap)
            key = (
                at.tz_convert(source["timezone"]).date().isoformat()
                if interval == "1d"
                else (at + pd.Timedelta(seconds=interval_seconds(interval))).isoformat()
            )
            values.setdefault(key, dict(date=key, at=key, close=None))
        if len(values) > 20000:
            raise ValueError("单条走势超过两万个观测，请缩短统计区间或增大周期")
        if not page["has_more_after"]:
            break
        start = page["bars"][-1]["close_at"] if page["bars"] else page["window_end"]
    path = dict(
        symbol=instrument_id,
        currency=source["price_currency"] or "计价币未知",
        # 日线修订的可知时刻可能晚于后续交易日，图面仍须按交易日排列。
        prices=sorted(
            values.values(),
            key=lambda p: (
                p["date"]
                if interval == "1d" and "read_price_page" in source
                else p["at"]
            ),
        ),
    )
    return _price_trades(_check_base(path, base), source, read_activity, bars, quotes)


@read_operation
def review_price_batch(
    settings,
    source,
    symbols,
    interval,
    start=None,
    end=None,
    *,
    read_activity=None,
    base=None,
):
    """共用冻结原件，业务错误按标的返回。文件核验失败中止整批。"""
    from qrs.data.assets.paths import DatasetIntegrityError
    from qrs.data.query.candles import minute_price_caches

    if (
        not source
        or not isinstance(symbols, list)
        or not 1 <= len(symbols) <= 4
        or not all(isinstance(s, str) and s for s in symbols)
        or len(set(symbols)) != len(symbols)
    ):
        raise ValueError("每批须选择一至四个不同标的")
    valid = [s for s in symbols if s in source["symbols"]]
    caches = minute_price_caches(source, valid, start, end)
    paths, errors = {}, {}
    for symbol in symbols:
        try:
            paths[symbol] = review_prices(
                settings,
                source,
                symbol,
                interval,
                start,
                end,
                read_activity=read_activity,
                base=base,
                minute_cache=caches.pop(symbol, None),
            )
        except DatasetIntegrityError:
            raise
        except ValueError as error:
            errors[symbol] = str(error)
    return dict(paths=paths, errors=errors)


def _check_base(path, base):
    """参考时刻按原精度回查。临时加入的晚上市标的使用自己的首个观测。"""
    if base is not None:
        at = pd.Timestamp(base)
        path["base_close"] = next(
            (
                p["close"]
                for p in path["prices"]
                if (pd.Timestamp(p["date"]) == at or pd.Timestamp(p["at"]) == at)
                and p["close"] is not None
            ),
            None,
        )
    return path


@read_operation
def comparison_capabilities(settings, caps, source, instruments, interval, start, end):
    """只对显式选择的集合核对可知时刻。取有效交集，不能用最晚的首价代替。"""
    import json
    from datetime import UTC, datetime

    from qrs.data.query.candles import minute_observations

    if not instruments:
        return caps
    symbols = json.loads(instruments)
    if (
        not isinstance(symbols, list)
        or not symbols
        or not all(isinstance(s, str) and s in caps.symbols for s in symbols)
        or len(set(symbols)) != len(symbols)
        or not source
        or interval not in caps.intervals
    ):
        raise ValueError("比较标的或周期不在冻结范围内")
    if any(t and pd.Timestamp(t).tzinfo is None for t in (start, end)):
        raise ValueError("比较区间须带时区")
    daily = interval == "1d" and (
        "read_price_page" in source
        or (caps.native_interval == "1d" and "evidence" not in source)
    )
    first = dict.fromkeys(symbols)
    errors = {}
    timeline = set()
    shared = None
    remaining = 60000
    # 日线的取价和共同基点用同一批原件，同一次响应交回，避免逐证券重读整份清单。
    pooled = interval == "1d" and caps.daily_reference is not None
    daily_paths = [] if pooled else None

    def register(symbol, times, size):
        """同一时刻只进入一次时间轴，保留自身起点和公共起点。"""
        nonlocal shared, remaining
        if size > 20000:
            errors[symbol] = "单条走势超过两万个观测，请缩短统计区间或增大周期"
            return
        if size > remaining:
            errors[symbol] = "所选走势超过六万个观测，请减少标的、缩短区间或增大周期"
            return
        remaining -= size
        if times:
            first[symbol] = min(times)
        shared = times if shared is None else shared & times
        timeline.update(times)

    if (
        "read_observation_times" in source
        and interval == source["native_interval"]
        and _full_price_window(source, start, end)
    ):
        for symbol in symbols:
            try:
                times, size = source["read_observation_times"](symbol)
            except (ValueError, OSError) as error:
                errors[symbol] = str(error)
                continue
            register(symbol, set(times), size)
    elif "minute_scope" in source:
        for symbol, times, size, error in minute_observations(
            source, symbols, interval, start, end
        ):
            if error:
                errors[symbol] = error
                continue
            register(
                symbol,
                set(times.tolist()) if size <= min(remaining, 20000) else set(),
                size,
            )
    else:
        batch = source
        for index, symbol in enumerate(symbols):
            if pooled and index % 16 == 0:
                page = partial(
                    source["read_price_page"],
                    daily_cache={"symbols": symbols[index : index + 16]},
                )
                batch = {**source, "read_price_page": page}
            try:
                path = review_prices(
                    settings,
                    batch,
                    symbol,
                    interval,
                    start,
                    end,
                    read_activity=source.get("read_fills") if pooled else None,
                )
            except (ValueError, OSError) as error:
                errors[symbol] = str(error)
                continue
            register(
                symbol,
                {
                    int(pd.Timestamp(p["date" if daily else "at"]).timestamp())
                    for p in path["prices"]
                    if p["close"] is not None
                },
                len(path["prices"]),
            )
            if daily_paths is not None and symbol not in errors:
                daily_paths.append(ReviewPricePath.model_validate(path))

    def label(stamp):
        """日线按照交易日对齐，其他频率严格使用可知时刻。"""
        if stamp is None:
            return None
        value = datetime.fromtimestamp(stamp, UTC)
        return (
            value.date().isoformat()
            if daily and stamp % 86400 == 0
            else value.isoformat()
        )

    common = (
        min(shared)
        if shared and all(v is not None for k, v in first.items() if k not in errors)
        else None
    )
    return caps.model_copy(
        update=dict(
            first_observations={k: label(v) for k, v in first.items()},
            common_observation=label(common),
            comparison_errors=errors,
            comparison_timeline=sorted(timeline),
            daily_paths=daily_paths,
        )
    )
