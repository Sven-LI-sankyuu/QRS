"""逐根计算 TradingView 公开技术指标，供因子研究和 VN.py 决策共用。

默认公式对应已核对的公开 Pine 版本；窗口固定，交易规则另由策略定义。
每次只接收一根已完成的 Bar，数组列代表独立资产，递归状态从输入首日延续。
HalfTrend / Chandelier 的公式依据 everget（Alex Orekhov）的 GPL-3.0 源码；
ZLSMA 依据 veryfid 的 MPL-2.0 源码，其余来源和版本见研究报告。
"""

from __future__ import annotations

from collections import deque
from typing import cast

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict

from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
    validate_input_frame,
)


class FixedTechnicalParameters(BaseModel):
    """冻结作者默认计算窗口，未知或无效参数直接拒绝。"""

    model_config = ConfigDict(extra="forbid")


def technical_warmup(parameters: BaseModel) -> int:
    """固定技术指标统一保留前 199 根作为预热。"""
    return 199


def linreg_endpoint(values: np.ndarray) -> np.ndarray:
    """以最小二乘斜率计算窗口末点拟合值，窗口按时间升序排列。"""
    n = len(values)
    x = np.arange(n) - (n - 1) / 2
    return cast(np.ndarray, values.mean(axis=0) + (x @ values) / (x @ x) * (n - 1) / 2)


class TechnicalState:
    """保存跨 Bar 的真实递归状态，禁止滚动截断后重新初始化指标。"""

    def __init__(self, assets: int) -> None:
        """初始化有限滚动窗口、递归平滑器与趋势状态。"""
        self.n = assets
        self.count = 0
        self.history: dict[str, deque[np.ndarray]] = {}
        self.smooth: dict[str, np.ndarray] = {}
        self.seed: dict[str, list[np.ndarray]] = {}
        self.state: dict[str, np.ndarray] = {}

    def push(self, key: str, value: np.ndarray, size: int = 200) -> np.ndarray:
        """写入有界序列并返回按时间排序的窗口。"""
        if key not in self.history:
            self.history[key] = deque(maxlen=size)
        self.history[key].append(value.copy())
        return np.asarray(self.history[key])

    def ema(self, key: str, value: np.ndarray, length: int) -> np.ndarray:
        """按首个有效观测初始化指数移动平均，未定义输入保留旧状态。"""
        previous = self.smooth.get(key, np.full(self.n, np.nan))
        alpha = 2 / (length + 1)
        result = np.where(
            np.isnan(previous), value, alpha * value + (1 - alpha) * previous
        )
        result = np.where(np.isnan(value), previous, result)
        self.smooth[key] = result
        return result

    def rma(self, key: str, value: np.ndarray, length: int) -> np.ndarray:
        """以完整简单均值初始化 Wilder 平滑，再按 1/length 递推。"""
        if key not in self.smooth:
            self.seed.setdefault(key, []).append(value.copy())
            if len(self.seed[key]) < length:
                return np.full(self.n, np.nan)
            self.smooth[key] = np.asarray(self.seed.pop(key)).mean(axis=0)
        else:
            self.smooth[key] = self.smooth[key] * (1 - 1 / length) + value / length
        return self.smooth[key]

    def update(
        self, opening: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray
    ) -> dict[str, np.ndarray]:
        """由当根 OHLC 更新七个指标和组合所需的全部可审计数值。"""
        inputs = np.asarray([opening, high, low, close])
        if inputs.shape != (4, self.n) or not np.isfinite(inputs).all():
            raise ValueError("技术指标需要完整且有限的 OHLC 切片")
        if (
            (inputs <= 0).any()
            or (high < np.maximum(opening, close)).any()
            or (low > np.minimum(opening, close)).any()
        ):
            raise ValueError("技术指标收到非法 OHLC 价格")
        previous = self.state.get("close", close)
        previous_high = self.state.get("high", high)
        previous_low = self.state.get("low", low)
        c = self.push("close", close)
        h = self.push("high", high)
        lo = self.push("low", low)
        tr = np.maximum(
            high - low, np.maximum(abs(high - previous), abs(low - previous))
        )
        trs = self.push("tr", tr)
        atr10 = self.rma("atr10", tr, 10)
        atr22 = self.rma("atr22", tr, 22)
        atr100 = self.rma("atr100", tr, 100)
        nan = np.full(self.n, np.nan)

        # UT Bot 与 SuperTrend 的递归止损。
        stop_old = np.nan_to_num(self.state.get("ut_stop", nan), nan=0)
        stop = np.where(
            (close > stop_old) & (previous > stop_old),
            np.maximum(stop_old, close - atr10),
            np.where(
                (close < stop_old) & (previous < stop_old),
                np.minimum(stop_old, close + atr10),
                np.where(close > stop_old, close - atr10, close + atr10),
            ),
        )
        up, down = (high + low) / 2 - 3 * atr10, (high + low) / 2 + 3 * atr10
        old_up = self.state.get("st_up", up)
        old_down = self.state.get("st_down", down)
        old_up = np.where(np.isnan(old_up), up, old_up)
        old_down = np.where(np.isnan(old_down), down, old_down)
        up = np.where(previous > old_up, np.maximum(up, old_up), up)
        down = np.where(previous < old_down, np.minimum(down, old_down), down)
        st = self.state.get("st", np.ones(self.n))
        st = np.where(
            (st < 0) & (close > old_down),
            1,
            np.where((st > 0) & (close < old_up), -1, st),
        )

        # Chandelier 使用作者默认收盘极值，而非最高价和最低价。
        long_stop = c[-22:].max(axis=0) - 3 * atr22
        short_stop = c[-22:].min(axis=0) + 3 * atr22
        old_long = self.state.get("ce_long", long_stop)
        old_short = self.state.get("ce_short", short_stop)
        old_long = np.where(np.isnan(old_long), long_stop, old_long)
        old_short = np.where(np.isnan(old_short), short_stop, old_short)
        long_stop = np.where(
            previous > old_long, np.maximum(long_stop, old_long), long_stop
        )
        short_stop = np.where(
            previous < old_short, np.minimum(short_stop, old_short), short_stop
        )
        ce = np.where(
            close > old_short,
            1,
            np.where(close < old_long, -1, self.state.get("ce", np.ones(self.n))),
        )

        # HalfTrend 方向依赖 swing 状态；ATR 只影响通道和箭头位置。
        ht = self.state.get("ht", np.zeros(self.n))
        nxt = self.state.get("ht_next", np.zeros(self.n))
        max_low = self.state.get("ht_max_low", low)
        min_high = self.state.get("ht_min_high", high)
        low_price, high_price = lo[-2:].min(axis=0), h[-2:].max(axis=0)
        max_low = np.where(nxt == 1, np.maximum(max_low, low_price), max_low)
        min_high = np.where(nxt == 0, np.minimum(min_high, high_price), min_high)
        high_ma = h[-2:].mean(axis=0) if len(h) >= 2 else nan
        low_ma = lo[-2:].mean(axis=0) if len(lo) >= 2 else nan
        bear = (nxt == 1) & (high_ma < max_low) & (close < previous_low)
        bull = (nxt == 0) & (low_ma > min_high) & (close > previous_high)
        old_ht = ht.copy()
        ht = np.where(bear, 1, np.where(bull, 0, ht))
        nxt = np.where(bear, 0, np.where(bull, 1, nxt))
        min_high = np.where(bear, high_price, min_high)
        max_low = np.where(bull, low_price, max_low)
        old_hup = self.state.get("ht_up", np.zeros(self.n))
        old_hdown = self.state.get("ht_down", np.zeros(self.n))
        hup = np.where(
            ht == 0,
            np.where(old_ht != 0, old_hdown, np.maximum(max_low, old_hup)),
            old_hup,
        )
        hdown = np.where(
            ht == 1,
            np.where(old_ht != 1, old_hup, np.minimum(min_high, old_hdown)),
            old_hdown,
        )
        if self.count == 0:
            hup = max_low.copy()
        ht_line = np.where(ht == 0, hup, hdown)

        # Squeeze 原版与修正布林倍数共享同一个动量公式。
        if len(c) >= 20:
            mean = c[-20:].mean(axis=0)
            dev = c[-20:].std(axis=0, ddof=0)
            channel = 1.5 * trs[-20:].mean(axis=0)
            residual = (
                close - ((h[-20:].max(axis=0) + lo[-20:].min(axis=0)) / 2 + mean) / 2
            )
            residuals = self.push("squeeze_residual", residual, 20)
            momentum = linreg_endpoint(residuals) if len(residuals) == 20 else nan
            squeeze = 1.5 * dev < channel
            corrected = 2 * dev < channel
            off = 1.5 * dev > channel
            corrected_off = 2 * dev > channel
        else:
            momentum, squeeze, corrected = (
                nan,
                np.zeros(self.n, bool),
                np.zeros(self.n, bool),
            )
            off, corrected_off = squeeze, corrected
        release = self.state.get("squeeze", np.zeros(self.n, bool)) & off
        corrected_release = (
            self.state.get("corrected", np.zeros(self.n, bool)) & corrected_off
        )

        lsma = linreg_endpoint(c[-32:]) if len(c) >= 32 else nan
        lsmas = self.push("lsma", lsma, 32)
        zlsma = 2 * lsma - linreg_endpoint(lsmas) if len(lsmas) == 32 else nan
        typical = (high + low + close) / 3
        esa = self.ema("wt_esa", typical, 10)
        deviation = self.ema("wt_dev", abs(typical - esa), 10)
        ci = np.divide(
            typical - esa, 0.015 * deviation, out=nan.copy(), where=deviation > 0
        )
        wt = self.ema("wt", ci, 21)
        waves = self.push("wave", wt, 4)
        wt_signal = waves.mean(axis=0) if len(waves) == 4 else nan
        prior_wt = self.state.get("wt", nan)
        prior_signal = self.state.get("wt_signal", nan)
        wt_up = (wt > wt_signal) & (prior_wt <= prior_signal)
        wt_down = (wt < wt_signal) & (prior_wt >= prior_signal)

        self.state.update(
            {
                "close": close.copy(),
                "high": high.copy(),
                "low": low.copy(),
                "ut_stop": stop,
                "st_up": up,
                "st_down": down,
                "st": st,
                "ce_long": long_stop,
                "ce_short": short_stop,
                "ce": ce,
                "ht": ht,
                "ht_next": nxt,
                "ht_max_low": max_low,
                "ht_min_high": min_high,
                "ht_up": hup,
                "ht_down": hdown,
                "squeeze": squeeze,
                "corrected": corrected,
                "wt": wt,
                "wt_signal": wt_signal,
            }
        )
        self.count += 1
        with np.errstate(divide="ignore", invalid="ignore"):
            result = {
                "squeeze_momentum": momentum / atr22,
                "ut_bot": (close - stop) / atr10,
                "supertrend": (close - np.where(st > 0, up, down)) / atr10,
                "halftrend": (close - ht_line) / atr100,
                "chandelier": (close - np.where(ce > 0, long_stop, short_stop)) / atr22,
                "zlsma": close / zlsma - 1,
                "wavetrend": wt / 100,
                "st_bull": st > 0,
                "ht_bull": ht == 0,
                "ce_bull": ce > 0,
                "release": release,
                "corrected_release": corrected_release,
                "wt_up": wt_up,
                "wt_down": wt_down,
                "wt": wt,
                "wt_signal": wt_signal,
            }
        return result


def compute_technical(
    factor_id: str,
    frames: dict[str, pd.DataFrame],
    parameters: BaseModel,
    context: FactorContext,
) -> pd.DataFrame:
    """把逐 Bar 共享公式转为标准因子记录，保留199根共同预热。"""
    FixedTechnicalParameters.model_validate(parameters.model_dump())
    key = factor_id.removeprefix("tv_")
    values = {}
    normalized_frames = []
    for symbol, frame in frames.items():
        normalized = validate_input_frame(
            frame, symbol, ["date", "open", "high", "low", "close"]
        )
        normalized_frames.append(normalized)
    if not normalized_frames:
        raise ValueError("技术因子没有输入资产")
    dates = normalized_frames[0]["date"]
    if any(not dates.equals(frame["date"]) for frame in normalized_frames):
        raise ValueError("技术因子要求共同完整日历，缺失 Bar 必须显式处理")
    panel = np.stack(
        [
            frame[["open", "high", "low", "close"]].to_numpy(float)
            for frame in normalized_frames
        ],
        axis=2,
    )
    engine: TechnicalState
    if key == "lorentzian":
        from .lorentzian import LorentzianState

        engine = LorentzianState(len(frames))
    else:
        engine = TechnicalState(len(frames))
    result = []
    for row in panel:
        output = engine.update(*row)
        result.append(
            output[key] if engine.count >= 200 else np.full(len(frames), np.nan)
        )
    matrix = np.asarray(result)
    for i, (symbol, frame) in enumerate(frames.items()):
        values[instrument_id_for_frame(frame, symbol)] = pd.DataFrame(
            {"date": dates, "value": matrix[:, i]}
        )
    return build_factor_frame(factor_id, values, context)
