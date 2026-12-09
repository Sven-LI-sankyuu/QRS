"""QRS 与 VN.py 之间的唯一运行适配边界。"""

from qrs.optional_dependencies import optional_import_error

try:
    from .adapter import (
        run_portfolio_backtest,
        standard_bar_to_vnpy,
        vnpy_bar_values,
    )
except ModuleNotFoundError as error:
    raise optional_import_error(error, "vnpy") from None

__all__ = [
    "run_portfolio_backtest",
    "standard_bar_to_vnpy",
    "vnpy_bar_values",
]
