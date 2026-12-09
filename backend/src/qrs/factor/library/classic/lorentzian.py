"""核对并计算 jdehorty Lorentzian Classification v6 的默认数值及进出提示。

依据 MPL-2.0 的 jdehorty 主脚本、MLExtensions/2、KernelFunctions/2。
保留源码的反向过去四根标签、非最近邻队列和默认过滤器，不能称为标准近邻预测。
原脚本用最终 Bar 位置限制计算起点；这里只接受最多2000根输入，使该起点恒为零，
超过此长度正确失败，避免追加未来行情改写过去状态。
"""

from __future__ import annotations

from typing import cast

import numpy as np

from .technical import TechnicalState


class LorentzianState(TechnicalState):
    """在共同技术状态上逐根复现固定五特征、八邻居及四根退出规则。"""

    def __init__(self, assets: int) -> None:
        """初始化历史特征、持久邻居队列及 ML 默认过滤状态。"""
        super().__init__(assets)
        self.feature_history: list[np.ndarray] = []
        self.label_history: list[np.ndarray] = []
        self.distance_queue = np.zeros((assets, 8))
        self.label_queue = np.zeros((assets, 8))
        self.queue_count = np.zeros(assets, int)
        self.ml: dict[str, np.ndarray] = {}

    def normalize(self, key: str, values: np.ndarray) -> np.ndarray:
        """只用此前及当前极值缩放，匹配库中的扩展历史归一化。"""
        minimum = np.fmin(self.ml.get(key + "_min", np.full(self.n, 1e11)), values)
        maximum = np.fmax(self.ml.get(key + "_max", np.full(self.n, -1e11)), values)
        self.ml[key + "_min"], self.ml[key + "_max"] = minimum, maximum
        return cast(
            np.ndarray, (values - minimum) / np.maximum(maximum - minimum, 1e-9)
        )

    def update(
        self, opening: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray
    ) -> dict[str, np.ndarray]:
        """更新五特征、源码队列及过滤器，仅使用当前已完成 Bar。"""
        if self.count >= 2000:
            raise ValueError(
                "原版 Lorentzian 超过2000根会依赖最终Bar位置，拒绝回写历史"
            )
        prev = self.state.get("close")
        ph = self.state.get("high", np.zeros(self.n))
        pl = self.state.get("low", np.zeros(self.n))
        f = super().update(opening, high, low, close)
        nan = np.full(self.n, np.nan)
        zero = np.zeros(self.n)
        c = np.asarray(self.history["close"])
        rsi = {}
        for length in [14, 9]:
            if prev is None:
                rsi[length] = nan
                continue
            gain = self.rma(f"rsi_gain{length}", np.maximum(close - prev, 0), length)
            loss = self.rma(f"rsi_loss{length}", np.maximum(prev - close, 0), length)
            rsi[length] = np.divide(
                gain, gain + loss, out=nan.copy(), where=gain + loss > 0
            )
        typical = (high + low + close) / 3
        esa = self.smooth["wt_esa"]
        deviation = self.smooth["wt_dev"]
        ci = np.divide(
            typical - esa, 0.015 * deviation, out=nan.copy(), where=deviation > 0
        )
        wave = self.ema("ml_wt", ci, 11)
        waves = self.push("ml_waves", wave, 4)
        wave_feature = self.normalize(
            "wave", wave - waves.mean(axis=0) if len(waves) == 4 else nan
        )
        if len(c) >= 20:
            center = c[-20:].mean(axis=0)
            mean_dev = abs(c[-20:] - center).mean(axis=0)
            cci = np.divide(
                close - center, 0.015 * mean_dev, out=nan.copy(), where=mean_dev > 0
            )
        else:
            cci = nan
        cci_feature = self.normalize("cci", cci)
        tr = np.maximum(
            high - low,
            np.maximum(
                abs(high - (prev if prev is not None else zero)),
                abs(low - (prev if prev is not None else zero)),
            ),
        )
        plus = np.where(high - ph > pl - low, np.maximum(high - ph, 0), 0)
        minus = np.where(pl - low > high - ph, np.maximum(pl - low, 0), 0)
        for key, val in [("adx_tr", tr), ("adx_plus", plus), ("adx_minus", minus)]:
            self.ml[key] = self.ml.get(key, zero) * 0.95 + val
        numerator = abs(self.ml["adx_plus"] - self.ml["adx_minus"])
        denominator = self.ml["adx_plus"] + self.ml["adx_minus"]
        dx = np.divide(numerator, denominator, out=zero.copy(), where=denominator > 0)
        adx = self.rma("ml_adx", dx, 20)
        feature = np.stack([rsi[14], wave_feature, cci_feature, adx, rsi[9]], axis=1)
        self.feature_history.append(feature)
        label = -np.sign(close - c[-5]) if len(c) >= 5 else zero.copy()
        self.label_history.append(label)
        history = np.asarray(self.feature_history)
        distances = np.log1p(abs(history - feature)).sum(axis=2)
        threshold = np.full(self.n, -1.0)
        for i in range(len(history)):
            if i % 4 == 0:
                continue
            accepted = np.flatnonzero(distances[i] >= threshold)
            if not len(accepted):
                continue
            full = accepted[self.queue_count[accepted] == 8]
            space = accepted[self.queue_count[accepted] < 8]
            threshold[accepted] = distances[i, accepted]
            if len(full):
                threshold[full] = self.distance_queue[full, 6]
                self.distance_queue[full, :-1] = self.distance_queue[full, 1:]
                self.label_queue[full, :-1] = self.label_queue[full, 1:]
                self.distance_queue[full, -1] = distances[i, full]
                self.label_queue[full, -1] = self.label_history[i][full]
            if len(space):
                col = self.queue_count[space]
                self.distance_queue[space, col] = distances[i, space]
                self.label_queue[space, col] = self.label_history[i][space]
                self.queue_count[space] += 1
        prediction = self.label_queue.sum(axis=1)

        # 默认 regime_filter 按库中自适应曲线和200根指数平滑计算。
        source = (opening + high + low + close) / 4
        v1 = 0.2 * (source - self.ml.get("source", nan)) + 0.8 * np.nan_to_num(
            self.ml.get("v1", zero)
        )
        v2 = 0.1 * (high - low) + 0.8 * self.ml.get("v2", zero)
        omega = np.divide(abs(v1), v2, out=nan.copy(), where=v2 > 0)
        alpha = (-(omega**2) + np.sqrt(omega**4 + 16 * omega**2)) / 8
        curve = alpha * source + (1 - alpha) * np.nan_to_num(self.ml.get("curve", zero))
        slope = abs(curve - self.ml.get("curve", nan))
        average = self.ema("regime_slope", slope, 200)
        regime = (
            np.divide(slope - average, average, out=nan.copy(), where=average > 0)
            >= -0.1
        )
        volatility = self.history["tr"][-1] > self.smooth.get("atr10", nan)
        old_signal = self.ml.get("signal", zero)
        signal = np.where(
            (prediction > 0) & regime & volatility,
            1,
            np.where((prediction < 0) & regime & volatility, -1, old_signal),
        )
        changed = signal != old_signal
        held = np.where(changed, 0, self.ml.get("bars_held", zero) + 1)
        if len(c) >= 27:
            weights = (1 + np.arange(27) ** 2 / (8**2 * 2 * 8)) ** -8
            kernel = weights @ c[-27:][::-1] / weights.sum()
        else:
            kernel = nan
        start_long = (signal == 1) & changed & (kernel > self.ml.get("kernel", nan))
        start_short = (signal == -1) & changed & (kernel < self.ml.get("kernel", nan))
        signals = self.push("ml_signals", signal, 5)
        entries = self.push("ml_entries", start_long, 5)
        exit_long = np.zeros(self.n, bool)
        if len(signals) == 5:
            exit_long = (
                ((held == 4) | ((held > 0) & (held < 4) & changed & (signal == -1)))
                & (signals[0] == 1)
                & entries[0]
            )
        self.ml.update(
            {
                "source": source,
                "v1": v1,
                "v2": v2,
                "curve": curve,
                "signal": signal,
                "bars_held": held,
                "kernel": kernel,
            }
        )
        f.update(
            {
                "lorentzian": prediction,
                "ml_enter": start_long,
                "ml_exit": exit_long | start_short,
            }
        )
        return f
