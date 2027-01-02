"""从同一份已导入的 MT5 证据读取报价、成交和日账。保留服务器钟面。"""

from bisect import bisect_left
from datetime import datetime, timedelta
from functools import lru_cache
from itertools import groupby

import pandas as pd

from qrs.experiment.artifacts.bundle_facts import daily_notionals, turnover_metrics
from qrs.experiment.backtest.engines.mt5.to_bundle import (
    BAR_FIELDS,
    DEAL_FIELDS,
    MT5_FREQUENCIES,
    RAW_NAMES,
    SIDE,
    safe_csv,
    stamp,
    validate_prices,
)
from qrs.io import read_json
from qrs.strategy.query.review_models import CandleBar, ReviewCandles, ReviewEquity
from qrs.strategy.query.review_positions import project_positions


def _bundle(read):
    """补录后只认已发布的观察包，禁止将两次运行的材料拼在一起。"""
    root = "external-view/observation-bundle"
    meta = read(f"{root}/bundle_meta.json")
    if meta is None:
        root = "external-bundle"
        meta = read(f"{root}/bundle_meta.json")
    if not meta:
        raise ValueError("缺少已登记的外部回测包")
    spec = read_json(meta)
    if spec["engine_id"] != "mt5" or spec["time_basis"] != "server_clock":
        raise ValueError("MT5 运行来源或时钟口径不符")
    files = {}
    for item in spec["raw_files"]:
        role = item["role"]
        if role in RAW_NAMES:
            if role in files or item["path"] != "raw/" + RAW_NAMES[role]:
                raise ValueError("MT5 原件身份不唯一")
            files[role] = f"{root}/{item['path']}"
    return spec, files, root


def _duration(interval):
    """MT5 当前支持固定长度的分钟、小时和日柱。"""
    return timedelta(
        seconds=int(interval[:-1]) * {"m": 60, "h": 3600, "d": 86400}[interval[-1]]
    )


def _clock(value):
    """只接受同一服务器钟面，禁止将绝对时刻与未知偏移的时间比较。"""
    result = datetime.fromisoformat(value)
    if result.tzinfo is not None:
        raise ValueError("MT5 复盘窗口须使用服务器钟面")
    return result


@lru_cache(maxsize=8)
def _bars(path, digest, symbol, interval, start, end):
    """每页先验证当前清单与原件，命中同一摘要后仅复用解码。"""
    data = safe_csv(path.read_bytes(), BAR_FIELDS)
    if not data or not {"high", "low"} <= data[0].keys():
        return ()
    bars = []
    step = _duration(interval)
    for row in data:
        if row["eligible"] == "0":
            continue
        at = stamp(row["time"])
        if (
            row["eligible"] != "1"
            or row.get("symbol", symbol) != symbol
            or ("period" in row and MT5_FREQUENCIES.get(row["period"]) != interval)
            or not start <= at < end
            or (bars and at < bars[-1][1])
        ):
            raise ValueError("MT5 行情身份、时段或顺序异常")
        validate_prices(row)
        bars.append(
            (
                at,
                min(at + step, end),
                *(float(row[k]) for k in ("open", "high", "low", "close")),
            )
        )
    return tuple(bars)


def market(read, caps, account):
    """行情、权益和实仓各自声明能力，日账独立于是否有完整 OHLC。"""
    meta, files, _ = _bundle(read)
    if caps.symbols != [meta["symbol"]] or caps.native_interval != meta["timeframe"]:
        raise ValueError("MT5 品种或测试周期与冻结运行不符")
    caps.start, caps.end = meta["actual_start"], meta["actual_end"]
    caps.time_basis = meta["time_basis"]
    caps.currency = meta["currency"]
    caps.has_daily_equity = bool(account and account.get("points"))
    caps.has_daily_positions = bool(
        account
        and account.get("observed_allocations")
        and account.get("position_series")
    )
    caps.intraday_equity_reason = "MT5 回测未记录日内权益"
    if "mt5_bars" not in files:
        caps.reason = "本次 MT5 回测未提供原生行情"
        return caps, None
    path = read(files["mt5_bars"])
    if not path or caps.native_interval not in MT5_FREQUENCIES.values():
        raise ValueError("MT5 行情原件缺失或周期不可识别")
    digest = next(f["sha256"] for f in meta["raw_files"] if f["role"] == "mt5_bars")
    bars = _bars(
        path,
        digest,
        meta["symbol"],
        caps.native_interval,
        _clock(caps.start),
        _clock(caps.end),
    )
    if not bars:
        caps.reason = "MT5 原件缺少完整开高低收，无法绘制 K 线"
        return caps, None
    caps.intervals = [caps.native_interval]
    if caps.native_interval == "15m" and meta["parameters"].get("timeframe") == 30:
        caps.intervals.append("30m")
    caps.default_interval = caps.intervals[-1]
    caps.price_adjustment = "mt5_native"
    caps.available = True
    return caps, {
        **caps.model_dump(),
        "bars": bars,
        "observations": {
            _clock(p["as_of"]).date(): _clock(p["as_of"])
            for p in (account or {}).get("points", [])
        },
    }


def candles(
    source, *, interval, start=None, end=None, limit=1000, direction="backward"
):
    """先由完整原件聚合再分页，提前收市以最后一根实有子柱结束。"""
    if (
        interval not in source["intervals"]
        or direction not in {"forward", "backward"}
        or not 1 <= limit <= 2000
    ):
        raise ValueError("MT5 行情周期、方向或页大小无效")
    bars = source["bars"]
    missing = []
    if interval != source["native_interval"]:
        merged = []
        for at, group in groupby(
            bars, lambda b: b[0].replace(minute=b[0].minute // 30 * 30)
        ):
            parts = list(group)
            last = parts[-1][1]
            if parts[0][0] != at or (
                len(parts) == 1
                and last < at + _duration(interval)
                and not at <= source["observations"].get(at.date(), datetime.max) < last
            ):
                missing.append(at)
                continue
            merged.append(
                (
                    at,
                    last,
                    parts[0][2],
                    max(p[3] for p in parts),
                    min(p[4] for p in parts),
                    parts[-1][5],
                )
            )
        bars = merged
    left, right = _clock(start or source["start"]), _clock(end or source["end"])
    if left >= right:
        raise ValueError("MT5 行情窗口起点须早于终点")
    first = bisect_left(bars, left, key=lambda b: b[0])
    stop = bisect_left(bars, right, key=lambda b: b[0])
    if direction == "forward":
        stop = min(stop, first + limit)
    else:
        first = max(first, stop - limit)
    page = bars[first:stop]
    gaps = [t.isoformat() for t in missing if left <= t < right]
    return ReviewCandles(
        source_id=source["source_id"],
        revision=source["revision"],
        interval=interval,
        bars=[
            CandleBar(
                open_at=at.isoformat(),
                close_at=until.isoformat(),
                session_date=at.date().isoformat(),
                open=o,
                high=h,
                low=low,
                close=c,
                volume=None,
            )
            for at, until, o, h, low, c in page
        ],
        has_more_before=first > 0,
        has_more_after=stop < len(bars),
        window_start=(page[0][0] if page else left).isoformat(),
        window_end=(page[-1][1] if page else right).isoformat(),
        incomplete_buckets=len(gaps),
        gaps=gaps,
    )


def fills(read):
    """逐笔对回同包标准开平表。只有对应原始票据时才声明逐笔覆盖。"""
    meta, files, root = _bundle(read)
    role = "mt5_replay_deals" if "mt5_replay_deals" in files else "mt5_deals"
    if role not in files:
        return None
    path, table = read(files[role]), read(f"{root}/trades.parquet")
    if not path or not table:
        raise ValueError("MT5 成交原件或标准开平表缺失")
    legs = {}
    for trade in pd.read_parquet(table).itertuples():
        for opening in (True, False):
            legs[str(trade.trade_id), opening] = (
                trade.symbol,
                (trade.side == "long") == opening,
                float(trade.quantity),
                float(trade.entry_price if opening else trade.exit_price),
                pd.Timestamp(trade.entry_time if opening else trade.exit_time),
            )
    events, seen = [], set()
    for row in safe_csv(path.read_bytes(), DEAL_FIELDS):
        ticket, position = row["deal_id"], row["position_id"]
        opening = row["entry"] == "DEAL_ENTRY_IN"
        buy = SIDE.get(row["type"]) == "long"
        at = stamp(row["time"])
        volume, price = float(row["volume"]), float(row["price"])
        if (
            ticket in seen
            or row["type"] not in SIDE
            or row["entry"] not in ("DEAL_ENTRY_IN", "DEAL_ENTRY_OUT")
            or row["symbol"] != meta["symbol"]
            or legs.pop((position, opening), None)
            != (row["symbol"], buy, volume, price, at)
        ):
            raise ValueError("MT5 原始成交与标准开平记录不符")
        seen.add(ticket)
        events.append(
            dict(
                kind="fill",
                event_id=ticket,
                at=at.isoformat(),
                session_date=at.date().isoformat(),
                instrument_id=row["symbol"],
                side="buy" if buy else "sell",
                quantity=volume,
                price=price,
                position_effect=(
                    ("开多" if buy else "开空")
                    if opening
                    else ("平空" if buy else "平多")
                ),
                time_precision="event",
            )
        )
    if legs:
        raise ValueError("MT5 原件未覆盖全部开平记录")
    return events


def _daily(account):
    """显式日末快照决定实仓。缺测与有证据的零手分列。"""
    if not account or not account["points"]:
        raise ValueError("本次 MT5 回测没有账户日账")
    allocations = {p["date"]: p for p in account.get("observed_allocations", [])}
    series = account.get("position_series", [])
    lots = (
        {p["date"]: p["value"] for p in series[0]["points"]} if len(series) == 1 else {}
    )
    for p in account["points"]:
        day = p["date"]
        observation = allocations.get(day)
        weights = observation["weights"] if observation else []
        complete = bool(
            observation
            and observation["complete"]
            and observation["at"] == p["as_of"]
            and lots.get(day) is not None
            and len(weights) == 1
            and weights[0]["symbol"] == series[0]["name"]
        )
        yield p, (lots[day] if complete else None), (weights[0] if complete else None)


def positions(account, **filters):
    """以已核对的带符号手数和清算侧敞口复用标准持仓投影。"""
    rows = []
    for p, lots, weight in _daily(account):
        weights = (
            []
            if weight is None
            else [
                {
                    **weight,
                    "quantity": lots,
                    "market_value": weight["weight"] * p["balance"],
                }
            ]
        )
        rows.append(
            dict(
                date=p["date"],
                at=p["as_of"],
                complete=weight is not None,
                reason=None if weights else "缺少同一时刻的 MT5 实仓快照",
                weights=weights,
                turnover_ratio_percent=p.get("turnover_ratio_percent"),
            )
        )
    return project_positions(rows, **filters)


def equity(read, run_id, account, resolution, *, start=None, end=None, limit=5000):
    """日终值直接来自冻结账户，窗口不得改变历史收益和回撤基准。"""
    result = ReviewEquity(
        source_id=run_id, revision=run_id, resolution=resolution, available=False
    )
    if resolution == "intraday" or not account:
        result.reason = "本次 MT5 回测没有该粒度的权益观测"
        return result
    if resolution != "day" or not 4 <= limit <= 10000:
        raise ValueError("MT5 日账粒度或窗口上限无效")
    left = _clock(start) if start else datetime.min
    right = _clock(end) if end else datetime.max
    points = [
        dict(
            at=p["as_of"],
            session_date=p["date"],
            equity=p["balance"],
            cash=p["cash"],
            pnl=p["net_pnl"],
            net_position=lots,
            return_pct=p["net_index"] - 100,
            drawdown_pct=p["net_drawdown_percent"],
        )
        for p, lots, _ in _daily(account)
        if left <= _clock(p["as_of"]) < right
    ]
    if len(points) > limit:
        raise ValueError("日终权益超出返回上限，请缩小查询窗口")
    dd = min((p["drawdown_pct"] for p in points), default=None)
    meta, files, root = _bundle(read)
    totals = {}
    if "mt5_account" in files:
        path = read(files["mt5_account"])
        trades = read(f"{root}/trades.parquet")
        if not path or not trades:
            raise ValueError("缺少 MT5 名义额对账原件")
        notionals = daily_notionals(meta, pd.read_parquet(trades), path)
        daily = pd.DataFrame(
            {"session_date": p["date"], "equity": p["balance"]}
            for p in account["points"]
        )
        totals, _ = turnover_metrics(notionals, daily, meta["initial_capital"])
    return ReviewEquity(
        source_id=run_id,
        revision=run_id,
        resolution="day",
        available=True,
        points=points,
        observed_count=len(points),
        daily_endpoints_covered=bool(points),
        max_drawdown_pct=dd,
        daily_max_drawdown_pct=dd,
        **totals,
    )
