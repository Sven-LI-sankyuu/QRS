"""解析 Alpha101 的 C 风格条件表达式，输出白名单 Python 形式。

词法表只包括数值、字段、函数与公开数学符号；属性访问只在明确的行业
占位符替换中处理。原公式排版订正在来源目录中逐条留痕。
"""

from __future__ import annotations

import re

TOKEN = re.compile(
    r"\s*(\d*\.\d+(?:[eE][+-]?\d+)?|\d+\.?\d*(?:[eE][+-]?\d+)?|[a-zA-Z][a-zA-Z0-9_]*|\|\||&&|==|!=|<=|>=|[()+*/^?:,<>=-])"
)
PRECEDENCE = {
    "||": 2,
    "&&": 3,
    "==": 4,
    "!=": 4,
    "<": 5,
    ">": 5,
    "<=": 5,
    ">=": 5,
    "+": 6,
    "-": 6,
    "*": 7,
    "/": 7,
    "^": 9,
}


class _Parser:
    """按来源优先级解析运算符，不执行任何代码。"""

    def __init__(self, text: str):
        """完整消费每个字符，拒绝未在词法表定义的符号。"""
        self.tokens = []
        position = 0
        while position < len(text):
            match = TOKEN.match(text, position)
            if match is None:
                raise ValueError(f"Alpha101 非法符号，位置 {position}")
            self.tokens.append(match[1])
            position = match.end()
        self.tokens.append("END")
        self.position = 0

    def take(self, expected: str | None = None) -> str:
        """取出一个符号并核对必要的分隔符。"""
        token = self.tokens[self.position]
        if expected is not None and token != expected:
            raise ValueError(f"Alpha101 需要 {expected}，实际为 {token}")
        self.position += 1
        return token

    def expression(self, minimum: int = 0) -> str:
        """递归解析函数、幂、比较、逻辑和右结合条件运算。"""
        token = self.take()
        if token in {"+", "-"}:
            left = f"({token}{self.expression(8)})"
        elif token == "(":
            left = self.expression()
            self.take(")")
        elif re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", token):
            left = token
            if self.tokens[self.position] == "(":
                self.take("(")
                arguments = [self.expression()]
                while self.tokens[self.position] == ",":
                    self.take(",")
                    arguments.append(self.expression())
                self.take(")")
                left = f"{token}({','.join(arguments)})"
        elif re.fullmatch(r"\d*\.?\d+(?:[eE][+-]?\d+)?|\d+\.", token):
            left = token
        else:
            raise ValueError(f"Alpha101 非法表达式起始: {token}")
        while True:
            token = self.tokens[self.position]
            if token == "?" and minimum <= 1:
                self.take("?")
                yes = self.expression()
                self.take(":")
                no = self.expression(1)
                left = f"where({left},{yes},{no})"
                continue
            precedence = PRECEDENCE.get(token, -1)
            if precedence < minimum:
                return left
            self.take()
            right = self.expression(precedence if token == "^" else precedence + 1)
            if token in {"||", "&&"}:
                left = f"{'Or' if token == '||' else 'And'}({left},{right})"
            else:
                left = f"({left}{'**' if token == '^' else token}{right})"


def translate(text: str) -> str:
    """把限定行业占位符和来源运算符翻译为可验证形式。"""
    text = re.sub(
        r"IndClass\.(sector|industry|subindustry)\b", r"\1", text, flags=re.I
    ).strip()
    parser = _Parser(text)
    result = parser.expression()
    parser.take("END")
    return result
