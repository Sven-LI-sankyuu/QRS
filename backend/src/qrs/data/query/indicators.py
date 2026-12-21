"""复盘和看盘共享的连续行情指标公式。调用方负责分段与预热窗口。"""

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


def compute_layers(rows, layers, offset, *, prefix_gaps=0, prefix_missing_volume=False):
    """只返回变化区间。缺量和分段数仍计入调用方省略的已核实历史。"""
    import numpy as np
    import pandas as pd

    frame = pd.DataFrame(rows, columns=["time", "close", "volume", "gap"])
    if (
        not frame.time.is_monotonic_increasing
        or not frame.time.is_unique
        or offset >= len(frame)
    ):
        raise ValueError
    parts = (
        list(frame.groupby(frame.gap.cumsum()))
        if prefix_gaps + frame.gap.sum() <= 255
        else []
    )
    output = []
    for layer in layers:
        kind, period = layer.kind, layer.period
        state = "ready"
        lines = {}
        if kind == "VOL" and (prefix_missing_volume or frame.volume.isna().any()):
            state = "missing"
        elif not parts:
            state = "gaps"
        else:
            try:
                for _, part in parts:
                    for key, values in reference_values(part, kind, period).items():
                        if key not in lines:
                            lines[key] = []
                        lines[key].extend(
                            float(x) if np.isfinite(x) else None
                            for x in values.loc[offset:]
                        )
                if not any(line[-1] is not None for line in lines.values()):
                    state = "warming"
            except (ArithmeticError, TypeError, ValueError):
                state = "error"
                lines = {}
        output.append(
            dict(
                kind=kind,
                period=period,
                state=state,
                lines=[dict(key=key, values=values) for key, values in lines.items()],
            )
        )
    return output


def donchian_bounds(highs, lows):
    """从已完成的窗口取上下轨，调用方负责在纳入当前柱之前取值。"""
    return max(highs), min(lows)
