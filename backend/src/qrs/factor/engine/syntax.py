"""把来源公式编译为不可变计算节点，验证类型、窗口和完整历史依赖。

Qlib 和 FactorMiner 使用受限 Python 语法；Alpha101 的条件运算先经过独立
递归下降解析器。编译过程不执行输入代码，也不访问数据或外部服务。
"""

from __future__ import annotations

import ast
import hashlib
import math
import re
from dataclasses import dataclass
from functools import cached_property

SEMANTICS = {
    "qlib_alpha158": "qlib-alpha158-8a165037-v1",
    "worldquant_alpha101": "formulaic-alphas-1601.00991v3-v2",
    "factorminer": "factorminer-2602.14670v1-paper-v2",
}
UNARY = {"Neg", "Abs", "Log", "Sign", "Sqrt", "Square", "Exp", "Tanh", "Inv"}
BINARY = {
    "Add",
    "Sub",
    "Mul",
    "Div",
    "Power",
    "SignedPower",
    "Max2",
    "Min2",
    "Gt",
    "Lt",
    "Ge",
    "Le",
    "Eq",
    "Ne",
    "And",
    "Or",
}
ROLLING = {
    "Mean",
    "Std",
    "Var",
    "Min",
    "Max",
    "Sum",
    "Product",
    "Med",
    "Skew",
    "Kurt",
    "TsRank",
    "TsArgMax",
    "TsArgMin",
    "Decay",
    "Slope",
    "Rsquare",
    "Resi",
    "EMA",
}
PAIRS = {"Corr", "Cov"}
COMPARISONS = {
    ast.Gt: "Gt",
    ast.Lt: "Lt",
    ast.GtE: "Ge",
    ast.LtE: "Le",
    ast.Eq: "Eq",
    ast.NotEq: "Ne",
}
ARITHMETIC = {
    ast.Add: "Add",
    ast.Sub: "Sub",
    ast.Mult: "Mul",
    ast.Div: "Div",
    ast.Pow: "Power",
}
ALIASES = {
    "Ref": "Delay",
    "Rank": "TsRank",
    "IdxMax": "TsArgMax",
    "IdxMin": "TsArgMin",
    "Quantile": "Quantile",
    "SMA": "Mean",
    "WMA": "Decay",
    "TsDecay": "Decay",
    "TsMax": "Max",
    "TsMin": "Min",
    "GreaterEqual": "Ge",
    "LessEqual": "Le",
}
ALPHA_ALIASES = {
    "rank": "CsRank",
    "delay": "Delay",
    "delta": "Delta",
    "sum": "Sum",
    "stddev": "Std",
    "product": "Product",
    "correlation": "Corr",
    "covariance": "Cov",
    "ts_rank": "TsRank",
    "ts_min": "Min",
    "ts_max": "Max",
    "ts_argmax": "TsArgMax",
    "ts_argmin": "TsArgMin",
    "signedpower": "SignedPower",
    "decay_linear": "Decay",
    "indneutralize": "IndNeutralize",
    "scale": "Scale",
    "abs": "Abs",
    "log": "Log",
    "sign": "Sign",
    "min": "Min",
    "max": "Max",
    "where": "IfElse",
}
FIELDS = {
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vwap",
    "amt",
    "market_cap",
    "sector",
    "industry",
    "subindustry",
}


@dataclass(frozen=True)
class Node:
    """保存纯计算节点；结构相同且语义相同的节点可以共享。"""

    op: str
    args: tuple[Node, ...] = ()
    value: float | int | str | None = None

    @cached_property
    def kind(self) -> str:
        """保留数值、条件与分组键三种中间类型。"""
        if self.op == "Field" and self.value in {"sector", "industry", "subindustry"}:
            return "group"
        return (
            "boolean"
            if self.op in {"Gt", "Lt", "Ge", "Le", "Eq", "Ne", "And", "Or"}
            else "number"
        )

    @cached_property
    def fields(self) -> frozenset[str]:
        """递归列出真实输入字段，不把派生字段当作外部事实。"""
        return (
            frozenset([str(self.value)])
            if self.op == "Field"
            else frozenset().union(*(arg.fields for arg in self.args))
        )

    @cached_property
    def history(self) -> int:
        """返回全部所需过去 bar 数；递归状态另由 recursive 声明。"""
        prior = max((arg.history for arg in self.args), default=0)
        if self.op in {"Delay", "Delta"}:
            return prior + int(self.args[-1].value)
        if self.op in ROLLING | PAIRS | {"Quantile"}:
            window = int(self.args[2 if self.op in PAIRS else 1].value)
            return prior + max(window - 1, 0)
        return prior

    @cached_property
    def recursive(self) -> bool:
        """识别依赖完整前缀的平滑与首值引用。"""
        return (
            self.op == "EMA"
            or (self.op == "Delay" and self.args[-1].value == 0)
            or any(arg.recursive for arg in self.args)
        )


@dataclass(frozen=True)
class Formula:
    """把公式的数值身份、来源语义和输入依赖绑定在一起。"""

    source: str
    original: str
    root: Node

    @property
    def semantics_version(self) -> str:
        """返回稳定的来源语义版本。"""
        return SEMANTICS[self.source]

    @property
    def canonical_hash(self) -> str:
        """来源语义进入数学身份，防止跨来源误用缓存。"""
        return hashlib.sha256(
            (self.semantics_version + repr(self.root)).encode()
        ).hexdigest()


def _constant(node: Node, *, window: bool = False) -> float | int:
    """要求参数为有限数值常量。"""
    if node.op != "Constant" or type(node.value) not in (int, float):
        raise ValueError("窗口和分位数必须为有限数值字面量")
    if window and node.value < 0:
        raise ValueError("禁止未来位移或负窗口")
    return node.value


def _binary_node(name, left, right):
    """限制算术和比较的输入类型，禁止将行业编码参与数值运算。"""
    if left.kind == "group" or right.kind == "group":
        raise ValueError("分组键不能参与算术或逻辑比较")
    return Node(name, (left, right))


def _compile(node: ast.expr, source: str) -> Node:
    """只解释明确支持的节点，拒绝属性、索引和任意代码调用。"""
    if (
        isinstance(node, ast.Constant)
        and type(node.value) in (int, float)
        and math.isfinite(node.value)
    ):
        return Node("Constant", value=node.value)
    if isinstance(node, ast.Name):
        name = node.id
        if name in FIELDS:
            return Node("Field", value=name)
        if name == "cap" and source == "worldquant_alpha101":
            return Node("Field", value="market_cap")
        if name == "returns":
            close = Node("Field", value="close")
            return Node(
                "Sub",
                (
                    Node(
                        "Div",
                        (close, Node("Delay", (close, Node("Constant", value=1)))),
                    ),
                    Node("Constant", value=1),
                ),
            )
        if source == "worldquant_alpha101" and re.fullmatch(r"adv[1-9][0-9]*", name):
            return Node(
                "Mean",
                (Node("Field", value="amt"), Node("Constant", value=int(name[3:]))),
            )
        raise ValueError(f"未知来源输入: {name}")
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        child = _compile(node.operand, source)
        if child.op == "Constant":
            return Node(
                "Constant",
                value=-child.value if isinstance(node.op, ast.USub) else child.value,
            )
        return Node("Neg", (child,)) if isinstance(node.op, ast.USub) else child
    if isinstance(node, ast.BinOp) and type(node.op) in ARITHMETIC:
        return _binary_node(
            ARITHMETIC[type(node.op)],
            _compile(node.left, source),
            _compile(node.right, source),
        )
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and type(node.ops[0]) in COMPARISONS
    ):
        return _binary_node(
            COMPARISONS[type(node.ops[0])],
            _compile(node.left, source),
            _compile(node.comparators[0], source),
        )
    if (
        not isinstance(node, ast.Call)
        or not isinstance(node.func, ast.Name)
        or node.keywords
    ):
        raise ValueError(f"禁止的来源语法: {type(node).__name__}")
    name = node.func.id
    if source == "worldquant_alpha101":
        name = ALPHA_ALIASES.get(name.lower(), name)
    else:
        name = ALIASES.get(name, name)
    if name in {"Greater", "Less"}:
        name = (
            {"Greater": "Max2", "Less": "Min2"}[name]
            if source == "qlib_alpha158"
            else {"Greater": "Gt", "Less": "Lt"}[name]
        )
    args = tuple(_compile(arg, source) for arg in node.args)
    if (
        source == "worldquant_alpha101"
        and name in {"Min", "Max"}
        and len(args) == 2
        and args[1].op != "Constant"
    ):
        name += "2"
    arity = (
        1
        if name in UNARY | {"CsRank", "Scale"}
        else 2
        if name in BINARY | ROLLING | {"Delay", "Delta", "IndNeutralize"}
        else 3
        if name in PAIRS | {"IfElse", "Quantile"}
        else None
    )
    if name == "Scale" and len(args) == 2:
        arity = 2
    if arity is None or len(args) != arity:
        raise ValueError(f"未知算子或参数数量错误: {name}")
    if any(
        arg.kind == "group"
        for position, arg in enumerate(args)
        if name != "IndNeutralize" or position != 1
    ):
        raise ValueError("分组键只能作为行业去均值的第二个参数")
    if name in {"And", "Or"} and any(arg.kind != "boolean" for arg in args):
        raise ValueError("逻辑运算要求布尔条件")
    if name == "IfElse" and args[0].kind != "boolean":
        raise ValueError("条件分支要求布尔条件")
    if name == "Scale" and len(args) == 2:
        _constant(args[1])
    if name in ROLLING | PAIRS | {"Delay", "Delta", "Quantile"}:
        position = 2 if name in PAIRS else 1
        value = _constant(args[position], window=True)
        if source == "worldquant_alpha101":
            value = math.floor(value)
        if (
            type(value) is not int
            or value > 100000
            or value < (0 if name == "Delay" else 1)
        ):
            raise ValueError(f"{name} 窗口须为有效正整数；Delay允许0")
        args = (*args[:position], Node("Constant", value=value), *args[position + 1 :])
    if name == "Quantile" and not 0 <= _constant(args[2]) <= 1:
        raise ValueError("分位数须位于[0,1]")
    if name == "IndNeutralize" and not (
        args[1].op == "Field" and args[1].value in {"sector", "industry", "subindustry"}
    ):
        raise ValueError("行业去均值必须声明真实行业层级字段")
    return Node(name, args)


def compile_formula(expression: str, source: str) -> Formula:
    """编译已冻结的来源表达式，返回可用于批量共享的纯节点。"""
    if source not in SEMANTICS or not expression.strip() or len(expression) > 8192:
        raise ValueError("未知来源或表达式长度无效")
    text = re.sub(r"\$([a-zA-Z][a-zA-Z0-9_]*)", r"\1", expression)
    if source == "worldquant_alpha101":
        from .worldquant_syntax import translate

        text = translate(text)
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("来源公式语法无效") from exc
    if sum(1 for _ in ast.walk(tree)) > 1024:
        raise ValueError("来源公式超过1024个语法节点")
    root = _compile(tree.body, source)
    if root.kind == "group":
        raise ValueError("来源公式输出必须为数值或布尔值")
    return Formula(source, expression, root)
