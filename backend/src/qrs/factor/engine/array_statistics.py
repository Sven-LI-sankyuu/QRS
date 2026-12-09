"""提供完整数组上的缺失安全统计，减少逐窗口的 Python 调度。"""

from __future__ import annotations

import numpy as np


def last_axis_quantiles(values: np.ndarray, quantiles) -> np.ndarray:
    """沿末轴按有限观测做线性分位数插值，等价于 NumPy 的 linear 规则。"""
    qs = np.atleast_1d(quantiles).astype(float)
    known = np.isfinite(values)
    count = known.sum(axis=-1)
    ordered = np.sort(np.where(known, values, np.inf), axis=-1)
    positions = np.maximum(count - 1, 0)[..., None] * qs
    lower = np.floor(positions).astype(int)
    upper = np.ceil(positions).astype(int)
    left = np.take_along_axis(ordered, lower, axis=-1)
    right = np.take_along_axis(ordered, upper, axis=-1)
    weight = positions - lower
    with np.errstate(invalid="ignore"):
        difference = right - left
        value = np.where(
            weight >= 0.5, right - difference * (1 - weight), left + difference * weight
        )
    value = np.where(count[..., None] > 0, value, np.nan)
    return value[..., 0] if np.ndim(quantiles) == 0 else value
