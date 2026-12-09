"""提供版本化来源公式的纯计算入口，保持旧 expression 模块的数学合同。"""

from .syntax import Formula, compile_formula

__all__ = ["Formula", "compile_formula"]
