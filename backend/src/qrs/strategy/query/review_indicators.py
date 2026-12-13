"""只读图层。策略使用值、已发布因子与有界纯计算参考分别读取，失败不污染其他图层。"""

import hashlib
import json

import pandas as pd

from qrs.data.query.candles import feed_candles
from qrs.strategy.query.market_review import review_symbol, select_instrument

BUILTINS = ("MA", "EMA", "BOLL", "RSI", "MACD", "VOL")


def reference_values(frame, kind, period):
    """按连续观测计算。EMA 用首值递推，布林带用总体标准差，RSI 用 Wilder 平滑。"""
    if kind not in BUILTINS or not 2 <= period <= 500:
        raise ValueError("指标或周期超出受控列表")
    close = frame.close
    if kind == "MA":
        return {"MA": close.rolling(period).mean()}
    if kind == "VOL":
        return {"成交量均线": frame.volume.rolling(period).mean()}
    if kind == "EMA":
        return {"EMA": close.ewm(span=period, adjust=False, min_periods=period).mean()}
    if kind == "BOLL":
        mid = close.rolling(period).mean()
        width = 2 * close.rolling(period).std(ddof=0)
        return {"上轨": mid + width, "中轨": mid, "下轨": mid - width}
    if kind == "RSI":
        change = close.diff()

        def smooth(values):
            """首个均值以完整窗口为种子。"""
            values = values.copy()
            if len(values) > period:
                values.iloc[period] = values.iloc[1 : period + 1].mean()
            values.iloc[:period] = float("nan")
            return values.ewm(alpha=1 / period, adjust=False).mean()

        gain = smooth(change.clip(lower=0))
        loss = smooth((-change).clip(lower=0))
        return {"RSI": 100 * gain / (gain + loss)}
    diff = (
        close.ewm(span=12, adjust=False, min_periods=12).mean()
        - close.ewm(span=26, adjust=False, min_periods=26).mean()
    )
    signal = diff.ewm(span=period, adjust=False, min_periods=period).mean()
    return {"DIF": diff, "DEA": signal, "MACD": 2 * (diff - signal)}


def reference_lines(settings, source, interval, kind, period, start, end):
    """从冻结起点预热，再截取请求窗口。缺口分段重启，不按视窗初始化递推。"""
    if (
        kind not in BUILTINS
        or not 2 <= period <= 500
        or interval not in source["intervals"]
    ):
        raise ValueError("指标、参数或周期不受支持")
    if any(pd.Timestamp(t).tzinfo is None for t in (start, end)) or pd.Timestamp(
        start
    ) >= pd.Timestamp(end):
        raise ValueError("图层窗口应为带时区的有效区间")
    bars = []
    left = None
    for _ in range(10):
        page = feed_candles(
            settings,
            source,
            interval=interval,
            start=left,
            end=end,
            limit=2000,
            direction="forward",
        )
        bars.extend(page["bars"])
        if not page["has_more_after"]:
            break
        left = page["bars"][-1]["close_at"] if page["bars"] else page["window_end"]
    else:
        raise ValueError("参考线预热超过两万根，请选择更粗周期")
    if not bars:
        raise ValueError("没有可用于该周期的完整价格")
    from types import SimpleNamespace

    from qrs.data.query.candles import interval_seconds, session_segments

    segments = session_segments(
        SimpleNamespace(**source), bars[0]["session_date"], bars[-1]["session_date"]
    )
    starts = {}
    for day, a, b in segments:
        if interval == "1d":
            starts.setdefault(day, len(starts))
        else:
            for t in pd.date_range(
                a,
                b,
                freq=pd.Timedelta(seconds=interval_seconds(interval)),
                inclusive="left",
            ):
                starts[t] = len(starts)
    frame = pd.DataFrame(bars)
    grid = pd.Series(
        [
            starts[
                b["session_date"] if interval == "1d" else pd.Timestamp(b["open_at"])
            ]
            for b in bars
        ]
    )
    result = {}
    boundaries = grid.diff().ne(1)
    if "release_id" in frame:
        for field in ("release_id", "input_version"):
            boundaries |= frame[field].ne(frame[field].shift())
    for _, part in frame.groupby(boundaries.cumsum()):
        for name, values in reference_values(part, kind, period).items():
            line = result.setdefault(
                name,
                dict(
                    key=kind + ":" + name,
                    name=f"{name} {period}",
                    pane="overlay" if kind in {"MA", "EMA", "BOLL"} else "subpane",
                    unit="price" if kind in {"MA", "EMA", "BOLL"} else kind,
                    points=[],
                ),
            )
            for i, value in values.items():
                bar = bars[i]
                if pd.Timestamp(start) <= pd.Timestamp(bar["open_at"]) and pd.Timestamp(
                    bar["close_at"]
                ) <= pd.Timestamp(end):
                    line["points"].append(
                        dict(
                            at=bar["close_at"],
                            available_at=bar["available_at"],
                            value=float(value) if pd.notna(value) else None,
                        )
                    )
    if any(len(v["points"]) > 5000 for v in result.values()):
        raise ValueError("图层超过五千点，请缩短窗口")
    return list(result.values())


def frozen_lines(records, source, interval, start, end):
    """核对完整序列身份，同柱多次使用保留明细，跨周期不把末值倒填。"""
    lines = {}
    seen = {}
    for r in records:
        if (
            review_symbol(r["instrument_id"], source["symbols"])
            != source["instrument_id"]
        ):
            continue
        if "evidence" in source:
            evidence = source["evidence"].get(
                (source["instrument_id"], pd.Timestamp(r["open_at"]))
            )
            if not evidence or evidence[:3] != (
                r["release_id"],
                r["input_version"],
                pd.Timestamp(r["close_at"]),
            ):
                continue
        elif r["input_version"] != f"{source['feed_id']}@{source['feed_revision']}":
            raise ValueError("指标输入版本与本次复盘不一致")
        if (
            r["source_id"] != source["source_id"]
            or str(r["revision"]) != source["revision"]
            or r["price_adjustment"] != source["price_adjustment"]
        ):
            raise ValueError("指标身份或输入版本与本次复盘不一致")
        if r["interval"] != interval:
            raise ValueError(f"策略实际使用值请切回原生 {r['interval']} 查看")
        if not pd.Timestamp(start) <= pd.Timestamp(r["open_at"]) < pd.Timestamp(end):
            continue
        if pd.Timestamp(r["available_at"]) > pd.Timestamp(r["used_at"]):
            raise ValueError("指标可知时间晚于实际使用时间")
        identity = (r["release_id"], r["decision_id"], r["key"])
        if identity in seen:
            if seen[identity] != r:
                raise ValueError("重复的策略指标值冲突")
            continue
        seen[identity] = r
        definition = [
            r[k]
            for k in (
                "source_id",
                "revision",
                "release_id",
                "input_version",
                "instrument_id",
                "interval",
                "price_adjustment",
                "key",
                "unit",
                "pane",
            )
        ]
        definition.append(r.get("definition", r["name"]))
        key = (
            r["key"]
            + ":"
            + hashlib.sha256(json.dumps(definition).encode()).hexdigest()[:20]
        )
        line = lines.setdefault(
            key,
            dict(key=key, name=r["name"], unit=r["unit"], pane=r["pane"], points=[]),
        )
        line["points"].append({**r, "at": r["close_at"]})
    if len(seen) > 20000:
        raise ValueError("策略指标超过两万点，请缩小窗口")
    result = list(lines.values())
    for line in result:
        line["points"].sort(
            key=lambda p: (
                pd.Timestamp(p["at"]),
                pd.Timestamp(p["used_at"]),
                p["decision_id"],
            )
        )
        first = line["points"][0]
        if first["release_id"]:
            line["name"] += f" · {first['release_id']} · {first['input_version']}"
    return result


def review_indicators(
    settings,
    source,
    instrument_id,
    interval,
    kind,
    period,
    start,
    end,
    read_frozen,
    read_factor=None,
):
    """只接受本次交易标的和有界参数。工作区只读已冻结的同源结果。"""
    if not source:
        raise ValueError("不能核对图层所需行情版本")
    source = select_instrument(source, instrument_id)
    if (
        interval not in source["intervals"]
        or any(pd.Timestamp(v).tzinfo is None for v in (start, end))
        or not pd.Timestamp(source["start"])
        <= pd.Timestamp(start)
        < pd.Timestamp(end)
        <= pd.Timestamp(source["end"])
    ):
        raise ValueError("指标窗口或周期与冻结来源不一致")
    if kind == "strategy":
        lines = frozen_lines(read_frozen(), source, interval, start, end)
    elif kind == "factor":
        if not read_factor or interval != source["native_interval"]:
            raise ValueError("没有当前周期获准读取的同源因子结果")
        lines = read_factor(source, start, end)
    else:
        lines = reference_lines(settings, source, interval, kind, period, start, end)
    return dict(
        kind=kind,
        interval=interval,
        source_id=source["source_id"],
        revision=source["revision"],
        input_version=" · ".join(source.get("input_versions", []))
        or f"{source['feed_id']}@{source['feed_revision']}",
        lines=lines,
    )
