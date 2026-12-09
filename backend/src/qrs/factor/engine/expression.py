"""安全求值声明式因子表达式，逐节点解释语法并推导完整历史预热。

输入为日期乘标的的已对齐宽表；仅允许白名单纯计算，时间窗口始终向过去。
指数平滑依赖完整历史前缀，预热长度只表示首个有效输出所需观测。
"""

from __future__ import annotations

import ast
import hashlib
import operator
import re
from typing import Protocol

import numpy as np
import pandas as pd

WINDOW_CALLS = {
    "Delay": 2,
    "Delta": 2,
    "TsMean": 2,
    "TsStd": 2,
    "TsMin": 2,
    "TsMax": 2,
    "TsSum": 2,
    "TsRank": 2,
    "TsCorr": 3,
    "Ewma": 2,
    "TsSlope": 2,
    "TsRsquare": 2,
    "TsResi": 2,
    "TsArgMax": 2,
    "TsArgMin": 2,
    "TsMad": 2,
    "TsWma": 2,
    "TsVar": 2,
    "TsMed": 2,
    "TsCov": 3,
}
CALLS = {
    **WINDOW_CALLS,
    "CsRank": 1,
    "CsZScore": 1,
    "Log": 1,
    "Abs": 1,
    "Sign": 1,
    "Clip": 3,
    "Power": 2,
    "Greater": 2,
    "Less": 2,
    "IfElse": 3,
}
ARITHMETIC = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
SEMANTICS_VERSION = "panel-expression-1.0"
_COMMON = {
    "Ref": "Delay",
    "Mean": "TsMean",
    "Std": "TsStd",
    "Min": "TsMin",
    "Max": "TsMax",
    "Sum": "TsSum",
    "Corr": "TsCorr",
    "EMA": "Ewma",
    "WMA": "TsWma",
    "Mad": "TsMad",
    "Delta": "Delta",
    "Log": "Log",
    "Abs": "Abs",
    "Greater": "Greater",
    "Less": "Less",
}
DIALECTS = {
    "qrs_expression": {key: key for key in CALLS},
    "qlib_expression": {
        **_COMMON,
        "Rank": "TsRank",
        "Slope": "TsSlope",
        "Rsquare": "TsRsquare",
        "Resi": "TsResi",
        "IdxMax": "TsArgMax",
        "IdxMin": "TsArgMin",
        "Power": "Power",
        "Sign": "Sign",
    },
    "alphagen_expression": {
        **_COMMON,
        "Var": "TsVar",
        "Med": "TsMed",
        "Cov": "TsCov",
        "CSRank": "CsRank",
    },
}

ALPHA158_PRESETS = {
    "roc5": "close / Delay(close, 5) - 1",
    "roc20": "close / Delay(close, 20) - 1",
    "mean5": "TsMean(close, 5) / close - 1",
    "mean20": "TsMean(close, 20) / close - 1",
    "std20": "TsStd(close, 20) / close",
    "max20": "TsMax(high, 20) / close - 1",
    "min20": "TsMin(low, 20) / close - 1",
    "rank20": "TsRank(close, 20)",
    "corr20": "TsCorr(close, Log(volume + 1), 20)",
    "volume_mean5": "volume / TsMean(volume, 5)",
    "volume_mean20": "volume / TsMean(volume, 20)",
    "volume_std20": "TsStd(volume, 20) / TsMean(volume, 20)",
    "intraday": "close / open - 1",
    "range": "(high - low) / open",
    "upper_shadow": "(high - close) / open",
    "lower_shadow": "(close - low) / open",
    "close_location": "(2 * close - high - low) / (high - low)",
    "delta5": "Delta(close, 5) / close",
    "ewma20": "Ewma(close, 20) / close - 1",
    "relative_momentum": "CsRank(close / Delay(close, 20) - 1)",
}
NESTED_PRESETS = {"nested_cs_momentum": "Mean(CSRank(Delta($close, 1)), 5)"}


def _parse(expr: str, dialect: str = "qrs_expression") -> ast.expr:
    """限制表达式复杂度并把解析错误统一为可定位的配置错误。"""
    if not isinstance(expr, str) or not expr.strip() or len(expr) > 8192:
        raise ValueError("表达式必须为非空且不超过8192字符")
    if dialect not in DIALECTS:
        raise ValueError(f"未知表达式方言: {dialect}")
    if dialect != "qrs_expression":
        expr = re.sub(r"\$([a-zA-Z][a-zA-Z0-9_]*)", r"\1", expr)
    try:
        root = ast.parse(expr, mode="eval").body
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("表达式语法无效") from exc
    if sum(1 for _ in ast.walk(root)) > 512:
        raise ValueError("表达式超过512个语法节点")
    for node in ast.walk(root):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id not in DIALECTS[dialect]:
                raise ValueError(f"方言{dialect}不支持算子: {node.func.id}")
            node.func.id = DIALECTS[dialect][node.func.id]
    return root


def _window(node: ast.Call) -> int:
    """窗口只接受整数字面量，拒绝负偏移、布尔值和动态窗口。"""
    arg = node.args[-1]
    if not isinstance(arg, ast.Constant) or type(arg.value) is not int:
        raise ValueError("时序窗口必须为正整数字面量，Delay 允许0")
    value = arg.value
    lower = 0 if node.func.id == "Delay" else 1
    if value < lower or value > 100000:
        raise ValueError("时序窗口超出有效范围")
    return value


def _warmup(node: ast.expr) -> int:
    """验证每一个节点并计算第一个有效值前需要跳过的观测数。"""
    if isinstance(node, ast.Name):
        if node.id.startswith("_"):
            raise ValueError("字段名禁止以下划线开头")
        return 0
    if isinstance(node, ast.Constant):
        if type(node.value) not in (int, float) or not np.isfinite(node.value):
            raise ValueError("仅支持有限数值常量")
        return 0
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return _warmup(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
        return max(_warmup(node.left), _warmup(node.right))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        name = node.func.id
        if name not in CALLS or node.keywords or len(node.args) != CALLS[name]:
            raise ValueError(f"未知函数或参数数量无效: {name}")
        if name in WINDOW_CALLS:
            window = _window(node)
            prior = max(_warmup(arg) for arg in node.args[:-1])
            return prior + (window if name in {"Delay", "Delta"} else window - 1)
        return max(_warmup(arg) for arg in node.args)
    raise ValueError(f"禁止的表达式节点: {type(node).__name__}")


def expression_warmup(expr: str, dialect: str = "qrs_expression") -> int:
    """返回最小预热观测数，同时完整验证表达式白名单。"""
    return _warmup(_parse(expr, dialect))


def expression_fields(expr: str, dialect: str = "qrs_expression") -> set[str]:
    """返回输入字段名，供注册参数和输入合同核查。"""
    root = _parse(expr, dialect)
    _warmup(root)
    functions = {id(node.func) for node in ast.walk(root) if isinstance(node, ast.Call)}
    return {
        node.id
        for node in ast.walk(root)
        if isinstance(node, ast.Name) and id(node) not in functions
    }


def canonical_expression_hash(expr: str, dialect: str = "qrs_expression") -> str:
    """对规范AST和语义版本取SHA256；等价方言公式共享同一数学身份。"""
    root = _parse(expr, dialect)
    _warmup(root)
    return hashlib.sha256((SEMANTICS_VERSION + ast.dump(root)).encode()).hexdigest()


class ExpressionBackend(Protocol):
    """执行已校验规范AST的窄协议，未来张量实现沿用相同上层合同。"""

    execution_backend: str

    def evaluate(
        self, root: ast.expr, panel_data: dict[str, pd.DataFrame]
    ) -> pd.DataFrame:
        """执行规范二维面板计算。"""
        ...


class PanelNumpyBackend:
    """使用NumPy与Pandas float64执行规范AST，无重型模型依赖。"""

    execution_backend = "panel_numpy_f64"

    def evaluate(
        self, root: ast.expr, panel_data: dict[str, pd.DataFrame]
    ) -> pd.DataFrame:
        """以标准数学定义执行全部中间面板。"""
        return _compute(root, panel_data)


def _stable_pair(
    x: pd.DataFrame, y: pd.DataFrame, n: int, *, covariance: bool = False
) -> pd.DataFrame:
    """显式中心化完整窗口，避免低方差的相减消去误差与相关系数越界。"""
    result = pd.DataFrame(np.nan, index=x.index, columns=x.columns)
    if len(x) < n or n < 2:
        return result
    left = np.lib.stride_tricks.sliding_window_view(x.to_numpy(), n, axis=0)
    right = np.lib.stride_tricks.sliding_window_view(y.to_numpy(), n, axis=0)
    left = left - left.mean(axis=2, keepdims=True)
    right = right - right.mean(axis=2, keepdims=True)
    numerator = np.sum(left * right, axis=2)
    if covariance:
        values = numerator / (n - 1)
    else:
        denominator = np.sqrt(
            np.sum(left * left, axis=2) * np.sum(right * right, axis=2)
        )
        values = np.clip(
            numerator / np.where(denominator > 0, denominator, np.nan), -1, 1
        )
    result.iloc[n - 1 :] = values
    return result


def _rolling_regression(values: np.ndarray, mode: str) -> float:
    """用局部带截距线性回归计算斜率、决定系数或末端残差。"""
    if len(values) < 2:
        return np.nan
    time = np.arange(len(values), dtype=float)
    centered_time = time - time.mean()
    centered_value = values - values.mean()
    slope = float(
        np.dot(centered_time, centered_value) / np.dot(centered_time, centered_time)
    )
    if mode == "TsSlope":
        return slope
    if mode == "TsResi":
        return float(centered_value[-1] - slope * centered_time[-1])
    variance = np.dot(centered_value, centered_value)
    return (
        float(np.clip(slope**2 * np.dot(centered_time, centered_time) / variance, 0, 1))
        if variance > 0
        else np.nan
    )


def _compute(node: ast.expr, data: dict[str, pd.DataFrame]):
    """解释已验证的节点，所有滚动计算保持原网格与完整窗口。"""
    if isinstance(node, ast.Name):
        if node.id not in data:
            raise ValueError(f"表达式缺少字段: {node.id}")
        return data[node.id]
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp):
        value = _compute(node.operand, data)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        return ARITHMETIC[type(node.op)](
            _compute(node.left, data), _compute(node.right, data)
        )
    name = node.func.id
    args = [_compute(arg, data) for arg in node.args]
    x = args[0]
    if not isinstance(x, pd.DataFrame):
        template = next(iter(data.values()))
        x = pd.DataFrame(x, index=template.index, columns=template.columns, dtype=float)
    if name in WINDOW_CALLS:
        n = args[-1]
        if name == "Delay":
            return x.shift(n)
        if name == "Delta":
            return x.diff(n)
        if name == "Ewma":
            return x.ewm(span=n, adjust=False, min_periods=n).mean().where(x.notna())
        rolling = x.rolling(n, min_periods=n)
        methods = {
            "TsMean": "mean",
            "TsStd": "std",
            "TsMin": "min",
            "TsMax": "max",
            "TsSum": "sum",
            "TsVar": "var",
            "TsMed": "median",
        }
        if name in methods:
            return getattr(rolling, methods[name])()
        if name == "TsRank":
            return rolling.rank(pct=True)
        if name in {"TsSlope", "TsRsquare", "TsResi"}:
            return rolling.apply(_rolling_regression, raw=True, args=(name,))
        if name == "TsArgMax":
            return rolling.apply(lambda values: np.argmax(values) + 1, raw=True)
        if name == "TsArgMin":
            return rolling.apply(lambda values: np.argmin(values) + 1, raw=True)
        if name == "TsMad":
            return rolling.apply(
                lambda values: np.mean(np.abs(values - values.mean())), raw=True
            )
        if name == "TsWma":
            weights = np.arange(1, n + 1, dtype=float)
            return rolling.apply(
                lambda values: np.dot(values, weights) / weights.sum(), raw=True
            )
        if not isinstance(args[1], pd.DataFrame):
            raise ValueError("TsCorr 第二个参数必须为面板")
        return _stable_pair(x, args[1], n, covariance=name == "TsCov")
    if name == "CsRank":
        return x.rank(axis=1, pct=True)
    if name == "CsZScore":
        return x.sub(x.mean(axis=1), axis=0).div(
            x.std(axis=1, ddof=0).replace(0, np.nan), axis=0
        )
    if name == "Log":
        return np.log(x.where(x > 0))
    if name == "Abs":
        return x.abs()
    if name == "Sign":
        return np.sign(x)
    if name == "Clip":
        return x.clip(args[1], args[2])
    if name == "Greater":
        return np.maximum(x, args[1])
    if name == "Less":
        return np.minimum(x, args[1])
    if name == "IfElse":
        return pd.DataFrame(
            np.where(x.ne(0), args[1], args[2]), index=x.index, columns=x.columns
        ).where(x.notna())
    return x.pow(args[1])


def evaluate_expression(
    expr: str,
    panel_data: dict[str, pd.DataFrame],
    dialect: str = "qrs_expression",
    *,
    backend: ExpressionBackend | None = None,
) -> pd.DataFrame:
    """在同一严格有序网格求值；无定义除法保留缺失，不传播无穷值。"""
    root = _parse(expr, dialect)
    _warmup(root)
    if not panel_data:
        raise ValueError("表达式输入面板为空")
    first = next(iter(panel_data.values()))
    missing = expression_fields(expr, dialect) - set(panel_data)
    if missing:
        raise ValueError(f"表达式缺少字段: {sorted(missing)}")
    numeric_data = {}
    for name, frame in panel_data.items():
        if (
            not isinstance(frame, pd.DataFrame)
            or not frame.index.equals(first.index)
            or not frame.columns.equals(first.columns)
        ):
            raise ValueError(f"表达式输入网格未对齐: {name}")
        if (
            not frame.index.is_unique
            or not frame.columns.is_unique
            or not frame.index.is_monotonic_increasing
        ):
            raise ValueError("表达式输入日期须唯一且递增，标的列须唯一")
        if (
            not all(pd.api.types.is_numeric_dtype(dtype) for dtype in frame.dtypes)
            or np.isinf(frame.to_numpy(dtype=float)).any()
        ):
            raise ValueError("表达式输入必须为有限数值或缺失值")
        numeric_data[name] = frame.astype("float64")
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        result = (backend or PanelNumpyBackend()).evaluate(root, numeric_data)
    if not isinstance(result, pd.DataFrame):
        raise ValueError("表达式输出必须为日期乘标的面板")
    if not result.index.equals(first.index) or not result.columns.equals(first.columns):
        raise ValueError("表达式后端改变了输入网格")
    result = result.astype("float64").replace([np.inf, -np.inf], np.nan)
    result.attrs.update(
        {
            "factor_language": dialect,
            "semantics_version": SEMANTICS_VERSION,
            "execution_backend": (backend or PanelNumpyBackend()).execution_backend,
            "canonical_expression_hash": canonical_expression_hash(expr, dialect),
        }
    )
    return result
