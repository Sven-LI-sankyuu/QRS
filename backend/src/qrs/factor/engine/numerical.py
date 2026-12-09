"""在 NumPy 或显式 CUDA 张量上执行来源算子，节点之间保持二维数组。

滚动算子按时间块消费完整窗口，横截面算子始终看到完整成员集合。
GPU 模块在选择后端后才导入；设备错误直接向调用者暴露。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from qrs.factor.engine.array_statistics import last_axis_quantiles

from .syntax import Node


class ArrayBackend:
    """实现两个设备共用的来源运算合同，采用 float64。"""

    def __init__(self, backend: str = "numpy_f64", *, chunk_rows: int = 256):
        """核对后端、设备和分块参数，显式 GPU 请求禁止回退。"""
        if type(chunk_rows) is not int or chunk_rows < 1:
            raise ValueError("chunk_rows 必须为正整数")
        self.chunk_rows = chunk_rows
        self.backend = backend
        self.torch = None
        if backend == "numpy_f64":
            self.xp = np
            self.device = "cpu"
        elif backend == "torch_cuda_f64":
            try:
                import torch
            except ImportError as exc:
                raise RuntimeError("GPU 后端缺少 Torch，请安装 qrs-sven[gpu]") from exc
            if not torch.cuda.is_available():
                raise RuntimeError("显式 GPU 请求失败：CUDA 设备不可用")
            self.torch = torch
            self.xp = torch
            self.device = "cuda:0"
        else:
            raise ValueError(f"未知计算后端: {backend}")

    def array(self, values):
        """仅在输入边界搬运数据并转换为双精度。"""
        if self.torch:
            return self.torch.as_tensor(
                np.asarray(values).copy(), dtype=self.torch.float64, device=self.device
            )
        return np.asarray(values, dtype=np.float64)

    def numpy(self, values):
        """仅在输出边界把已完成数值转换为 NumPy。"""
        return values.detach().cpu().numpy() if self.torch else np.asarray(values)

    def full(self, shape, value=np.nan):
        """建立指定设备的双精度缓冲区。"""
        return (
            self.xp.full(shape, value, dtype=self.torch.float64, device=self.device)
            if self.torch
            else np.full(shape, value, dtype=float)
        )

    def clean(self, value):
        """将数学无定义的无穷值统一保留为空值。"""
        if isinstance(value, (int, float)):
            return value if np.isfinite(value) else np.nan
        return self.xp.where(self.xp.isfinite(value), value, np.nan)

    def sum(self, value, axis=-1, keepdims=False):
        """执行同一维度的普通求和。"""
        return (
            value.sum(dim=axis, keepdim=keepdims)
            if self.torch
            else value.sum(axis=axis, keepdims=keepdims)
        )

    def mean(self, value, axis=-1, keepdims=False):
        """执行相同缺失规则的均值。"""
        return (
            self.xp.nanmean(value, dim=axis, keepdim=keepdims)
            if self.torch
            else np.nanmean(value, axis=axis, keepdims=keepdims)
        )

    def count(self, value, axis=-1):
        """统计有限观测。"""
        return self.sum(self.xp.isfinite(value), axis)

    def rank(self, value, axis=-1):
        """按平均并列秩返回百分比；缺失项保留缺失。"""
        if not self.torch:
            if axis == -1:
                return pd.DataFrame(value).rank(axis=1, pct=True).to_numpy()
            raise ValueError("排名只支持末轴")
        valid = self.xp.isfinite(value)
        ordered = self.xp.sort(
            self.xp.where(valid, value, float("inf")), dim=-1
        ).values.contiguous()
        query = self.xp.where(valid, value, float("inf")).contiguous()
        lower = self.xp.searchsorted(ordered, query, right=False)
        upper = self.xp.searchsorted(ordered, query, right=True)
        count = self.sum(valid, -1, True)
        numerator = (lower + upper + 1).to(self.torch.float64)
        return self.xp.where(valid & (count > 0), numerator / (2 * count), np.nan)

    def tie_values(self, value):
        """按末轴最大绝对值归一后保留12位小数，固定论文未指定的数值并列规则。"""
        absolute = self.xp.where(self.xp.isfinite(value), self.xp.abs(value), 0)
        scale = (
            absolute.amax(dim=-1, keepdim=True)
            if self.torch
            else absolute.max(axis=-1, keepdims=True)
        )
        scale = self.xp.where(scale > 0, scale, 1)
        return self.xp.round(value / scale * 1e12) / 1e12

    def extent(self, value):
        """使用原始有限值的跨度识别精确常数，避免均值舍入制造假方差。"""
        finite = self.xp.isfinite(value)
        upper = self.xp.where(finite, value, -float("inf"))
        lower = self.xp.where(finite, value, float("inf"))
        if self.torch:
            return upper.amax(dim=-1) - lower.amin(dim=-1)
        return upper.max(axis=-1) - lower.min(axis=-1)

    def shift(self, value, n: int, *, first=False):
        """沿行情网格移动；锁定 Qlib 的 Ref(0) 首值合同。"""
        if n == 0:
            return value[:1] * self.full(value.shape, 1) if first else value
        result = self.full(value.shape)
        if n < len(value):
            result[n:] = value[:-n]
        return result

    def windows(self, value, n: int):
        """左侧补缺失以保持原始时间网格，返回共享窗口视图。"""
        if self.torch:
            padded = self.xp.cat((self.full((n - 1, value.shape[1])), value), dim=0)
            return padded.unfold(0, n, 1)
        padded = np.concatenate((self.full((n - 1, value.shape[1])), value), axis=0)
        return np.lib.stride_tricks.sliding_window_view(padded, n, axis=0)

    def rolling(self, op, x, n, source, y=None, quantile=None):
        """按时间块执行滚动统计，块边界保持完整窗口及全部标的。"""
        result = self.full(x.shape)
        view = self.windows(x, n)
        other = self.windows(y, n) if y is not None else None
        partial = source == "qlib_alpha158"
        ddof = 1 if partial else 0
        for start in range(0, len(x), self.chunk_rows):
            end = min(start + self.chunk_rows, len(x))
            w = view[start:end]
            count = self.count(w)
            valid = count >= (1 if partial else n)
            if op in {"Corr", "Cov"}:
                v = other[start:end]
                pair = self.xp.isfinite(w) & self.xp.isfinite(v)
                count = self.sum(pair)
                left = self.xp.where(pair, w, np.nan)
                right = self.xp.where(pair, v, np.nan)
                a = left - self.mean(left, keepdims=True)
                b = right - self.mean(right, keepdims=True)
                numerator = self.sum(self.xp.where(pair, a * b, 0))
                va = self.sum(self.xp.where(pair, a * a, 0))
                vb = self.sum(self.xp.where(pair, b * b, 0))
                value = (
                    numerator / (count - 1)
                    if op == "Cov"
                    else numerator / self.xp.sqrt(va * vb)
                )
                valid = count >= (2 if partial else max(2, n))
                varying = (self.extent(left) > 0) & (self.extent(right) > 0)
                if op == "Cov":
                    value = self.xp.where(varying, value, 0)
                else:
                    valid = valid & varying
                if partial and op == "Corr":
                    # Qlib 官方显式屏蔽标准差接近零的窗口。
                    wx = w - self.mean(w, keepdims=True)
                    wy = v - self.mean(v, keepdims=True)
                    sx = self.sum(self.xp.where(self.xp.isfinite(w), wx * wx, 0)) / (
                        self.count(w) - 1
                    )
                    sy = self.sum(self.xp.where(self.xp.isfinite(v), wy * wy, 0)) / (
                        self.count(v) - 1
                    )
                    valid = (
                        valid & (self.xp.sqrt(sx) > 2e-5) & (self.xp.sqrt(sy) > 2e-5)
                    )
                if op == "Corr":
                    value = self.xp.clip(value, -1, 1)
                    value = self.xp.where(
                        self.xp.abs(value - 1) <= 16 * np.finfo(float).eps, 1, value
                    )
                    value = self.xp.where(
                        self.xp.abs(value + 1) <= 16 * np.finfo(float).eps, -1, value
                    )
            elif op in {"Slope", "Rsquare", "Resi"}:
                t = self.array(np.arange(n, dtype=float))
                known = self.xp.isfinite(w)
                tc = self.xp.where(known, t, np.nan)
                tc = tc - self.mean(tc, keepdims=True)
                centered = w - self.mean(w, keepdims=True)
                cross = self.sum(self.xp.where(known, tc * centered, 0))
                variance_t = self.sum(self.xp.where(known, tc * tc, 0))
                slope = cross / variance_t
                if op == "Slope":
                    value = slope
                elif op == "Resi":
                    value = centered[..., -1] - slope * tc[..., -1]
                else:
                    variance_x = self.sum(self.xp.where(known, centered * centered, 0))
                    value = self.xp.clip(
                        cross * cross / (variance_t * variance_x), 0, 1
                    )
                    if partial:
                        valid = valid & (self.xp.sqrt(variance_x / (count - 1)) > 2e-5)
                valid = valid & (count >= 2)
                constant = self.extent(w) == 0
                if op == "Rsquare":
                    valid = valid & ~constant
                else:
                    value = self.xp.where(constant, 0, value)
                    if op == "Resi":
                        valid = valid & self.xp.isfinite(w[..., -1])
            elif op == "TsRank":
                if not partial:
                    w = self.tie_values(w)
                last = w[..., -1:]
                lower = self.sum(w < last)
                equal = self.sum(w == last)
                if self.torch:
                    equal = equal.to(self.torch.float64)
                value = (lower + (equal + 1) / 2) / count
                valid = valid & self.xp.isfinite(w[..., -1])
            elif op in {"TsArgMax", "TsArgMin"}:
                if not partial:
                    w = self.tie_values(w)
                if self.torch:
                    filled = self.xp.where(
                        self.xp.isfinite(w),
                        w,
                        -float("inf") if op == "TsArgMax" else float("inf"),
                    )
                    value = (
                        filled.argmax(dim=-1)
                        if op == "TsArgMax"
                        else filled.argmin(dim=-1)
                    ) + 1
                else:
                    filled = np.where(
                        np.isfinite(w), w, -np.inf if op == "TsArgMax" else np.inf
                    )
                    value = (
                        filled.argmax(axis=-1)
                        if op == "TsArgMax"
                        else filled.argmin(axis=-1)
                    ) + 1
                if partial:
                    offset = self.array(np.maximum(n - 1 - np.arange(start, end), 0))[
                        :, None
                    ]
                    positions = self.array(np.arange(n))
                    missing = self.xp.isnan(w) & (positions >= offset[..., None])
                    first = (
                        missing.to(self.torch.int32).argmax(dim=-1)
                        if self.torch
                        else missing.argmax(axis=-1)
                    )
                    value = self.xp.where(self.sum(missing) > 0, first + 1, value)
                    value = value - offset
            elif op in {"Skew", "Kurt", "Std", "Var"}:
                centered = w - self.mean(w, keepdims=True)
                m2 = self.mean(centered * centered)
                if op in {"Std", "Var"}:
                    value = m2 * count / (count - ddof)
                    value = self.xp.where(self.extent(w) == 0, 0, value)
                    if op == "Std":
                        value = self.xp.sqrt(value)
                    valid = valid & (count > ddof)
                elif op == "Skew":
                    value = self.mean(centered**3) / m2**1.5
                else:
                    value = self.mean(centered**4) / m2**2 - 3
                if op in {"Skew", "Kurt"}:
                    valid = valid & (m2 > 0) & (self.extent(w) > 0)
            elif op in {"Med", "Quantile"}:
                q = 0.5 if op == "Med" else quantile
                value = (
                    self.xp.nanquantile(w, q, dim=-1)
                    if self.torch
                    else last_axis_quantiles(w, q)
                )
            elif op == "Decay":
                weights = self.array(np.arange(1, n + 1, dtype=float))
                known = self.xp.isfinite(w)
                value = self.sum(self.xp.where(known, w * weights, 0)) / self.sum(
                    self.xp.where(known, weights, 0)
                )
            elif op in {"Min", "Max"}:
                filled = self.xp.where(
                    self.xp.isfinite(w),
                    w,
                    float("inf") if op == "Min" else -float("inf"),
                )
                value = (
                    (filled.amin(dim=-1) if op == "Min" else filled.amax(dim=-1))
                    if self.torch
                    else (filled.min(axis=-1) if op == "Min" else filled.max(axis=-1))
                )
            elif op == "Product":
                filled = self.xp.where(self.xp.isfinite(w), w, 1)
                value = filled.prod(dim=-1) if self.torch else filled.prod(axis=-1)
            else:
                value = self.sum(self.xp.where(self.xp.isfinite(w), w, 0))
                if op == "Mean":
                    value = value / count
            result[start:end] = self.xp.where(valid, value, np.nan)
        return self.clean(result)

    def apply(self, node: Node, args, source, mask):
        """执行一个已校验节点，数学缺失和成员资格分别处理。"""
        from .syntax import PAIRS, ROLLING

        op = node.op
        x = args[0]
        xp = self.xp
        if self.torch and isinstance(x, (int, float)):
            x = self.array(x)
        if op in {"Delay", "Delta"}:
            delayed = self.shift(x, int(args[1]), first=source == "qlib_alpha158")
            return delayed if op == "Delay" else x - delayed
        if op == "EMA":
            if not self.torch:
                return (
                    pd.DataFrame(x)
                    .ewm(span=args[1], adjust=False, min_periods=args[1])
                    .mean()
                    .where(pd.DataFrame(x).notna())
                    .to_numpy()
                )
            result = self.full(x.shape)
            state = self.full((x.shape[1],))
            count = self.full((x.shape[1],), 0)
            weight = self.full((x.shape[1],), 1)
            alpha = 2 / (int(args[1]) + 1)
            for i in range(len(x)):
                finite = xp.isfinite(x[i])
                old = xp.isfinite(state)
                weight = xp.where(old, weight * (1 - alpha), weight)
                state = xp.where(
                    finite,
                    xp.where(
                        old, (weight * state + alpha * x[i]) / (weight + alpha), x[i]
                    ),
                    state,
                )
                weight = xp.where(finite, 1, weight)
                count = count + finite
                result[i] = xp.where(finite & (count >= args[1]), state, np.nan)
            return result
        if op in ROLLING | PAIRS | {"Quantile"}:
            return self.rolling(
                op,
                x,
                int(args[2 if op in PAIRS else 1]),
                source,
                y=args[1] if op in PAIRS else None,
                quantile=args[2] if op == "Quantile" else None,
            )
        if op == "CsRank":
            ranked = xp.where(mask, x, np.nan)
            return self.rank(
                self.tie_values(ranked) if source != "qlib_alpha158" else ranked
            )
        if op == "Scale":
            eligible = xp.where(mask, x, np.nan)
            total = self.sum(
                xp.where(xp.isfinite(eligible), xp.abs(eligible), 0), 1, True
            )
            return eligible / total * (args[1] if len(args) == 2 else 1)
        if op == "IndNeutralize":
            group = args[1]
            output = self.full(x.shape)
            for label in self.group_labels:
                selected = mask & (group == label) & xp.isfinite(x)
                mean = self.sum(xp.where(selected, x, 0), 1, True) / self.sum(
                    selected, 1, True
                )
                output = xp.where(selected, x - mean, output)
            return output
        if op == "IfElse":
            if self.torch:
                yes = (
                    self.array(args[1])
                    if isinstance(args[1], (int, float))
                    else args[1]
                )
                no = (
                    self.array(args[2])
                    if isinstance(args[2], (int, float))
                    else args[2]
                )
                return xp.where(xp.isfinite(x), xp.where(x != 0, yes, no), np.nan)
            return xp.where(xp.isfinite(x), xp.where(x != 0, args[1], args[2]), np.nan)
        if op in {"Neg", "Square", "Inv", "SignedPower"}:
            return (
                -x
                if op == "Neg"
                else x * x
                if op == "Square"
                else 1 / x
                if op == "Inv"
                else xp.sign(x) * xp.abs(x) ** args[1]
            )
        if op in {"Abs", "Sign", "Log", "Sqrt", "Exp", "Tanh"}:
            if op == "Sign":
                return xp.where(xp.isfinite(x), xp.sign(x), np.nan)
            return getattr(
                xp,
                {
                    "Abs": "abs",
                    "Sign": "sign",
                    "Log": "log",
                    "Sqrt": "sqrt",
                    "Exp": "exp",
                    "Tanh": "tanh",
                }[op],
            )(x)
        y = args[1]
        if self.torch and isinstance(y, (int, float)):
            y = self.array(y)
        if op in {"Add", "Sub", "Mul", "Div", "Power"}:
            return (
                x + y
                if op == "Add"
                else x - y
                if op == "Sub"
                else x * y
                if op == "Mul"
                else x / y
                if op == "Div"
                else x**y
            )
        if op in {"Min2", "Max2"}:
            if self.torch:
                return xp.minimum(x, y) if op == "Min2" else xp.maximum(x, y)
            return np.minimum(x, y) if op == "Min2" else np.maximum(x, y)
        result = (
            x > y
            if op == "Gt"
            else x < y
            if op == "Lt"
            else x >= y
            if op == "Ge"
            else x <= y
            if op == "Le"
            else x == y
            if op == "Eq"
            else x != y
            if op == "Ne"
            else (x != 0) & (y != 0)
            if op == "And"
            else (x != 0) | (y != 0)
        )
        numeric = result.to(self.torch.float64) if self.torch else result * 1.0
        if source == "qlib_alpha158":
            return numeric
        return xp.where(xp.isfinite(x) & xp.isfinite(y), numeric, np.nan)
