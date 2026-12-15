"""QRS 与 VN.py 之间的唯一运行适配边界。"""

from qrs.optional_dependencies import optional_import_error

__all__ = [
    "order_frame",
    "position_frame",
    "enrich_daily_ledger",
    "empty_daily_result",
    "run_portfolio_backtest",
    "standard_bar_to_vnpy",
    "vnpy_bar_values",
]


def __getattr__(name: str):
    """仅在执行回测时加载交易扩展，离线读取和标准包转换不需要引擎。"""
    if name not in __all__:
        raise AttributeError(name)
    try:
        from . import adapter
    except ModuleNotFoundError as error:
        raise optional_import_error(error, "vnpy") from None
    return getattr(adapter, name)
