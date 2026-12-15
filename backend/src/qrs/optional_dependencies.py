"""在明确使用可选能力时报告安装指引，不在核心启动时加载交易或模型依赖。"""

import shlex
import sys
from importlib.util import find_spec

MODULE_EXTRAS = {
    "vnpy": "vnpy",
    "vnpy_portfoliostrategy": "vnpy",
    "vnpy_ib": "ibkr",
    "ibapi": "ibkr",
    "polars": "research",
    "alphalens": "research",
    "lightgbm": "ml",
}


class MissingOptionalDependency(ImportError):
    """保留缺失模块和能力身份，给命令行输出明确安装方式。"""

    def __init__(self, module: str, extra: str):
        """提示正式分发名，并保留官方 IBKR SDK 的独立安装边界。"""
        self.module, self.extra = module, extra
        python = shlex.quote(sys.executable)
        detail = (
            f"缺少可选依赖 {module}（qrs-sven[{extra}]）。在仓库根目录运行 "
            f"uv pip install --python {python} './backend[{extra}]'"
        )
        if module == "ibapi":
            detail += "；官方 IBKR Python SDK 还需按项目安装说明单独安装"
        super().__init__(detail, name=module)


def optional_import_error(error: ModuleNotFoundError, extra: str | None = None):
    """只转换已登记可选模块的缺失，程序中的其他导入错误保持原样。"""
    module = (error.name or "").split(".")[0]
    if module not in MODULE_EXTRAS:
        return error
    return MissingOptionalDependency(module, extra or MODULE_EXTRAS[module])


def require_optional(extra: str, *modules: str) -> None:
    """只检查顶层模块是否安装，不触发包入口及其副作用。"""
    for module in modules:
        if find_spec(module) is None:
            raise MissingOptionalDependency(module, extra)
