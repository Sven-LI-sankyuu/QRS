"""保存回测执行器交付的账户、委托、成交与决策结果。"""

from dataclasses import dataclass, field
from typing import Any, Literal

import pandas as pd


def vnpy_order_side(direction: object) -> Literal["buy", "sell"]:
    """解析原生委托和逐笔成交的买卖方向，开平效果由 offset 单独表达。"""
    value = direction.casefold() if isinstance(direction, str) else None
    if value in {"多", "long"}:
        return "buy"
    if value in {"空", "short"}:
        return "sell"
    raise ValueError(f"原生逐笔事实包含未知方向 {direction!r}")


class BudgetError(RuntimeError):
    """保留整股换算或日终现金核对失败的原始诊断。"""

    def __init__(self, diagnostic: dict[str, Any]) -> None:
        """只携带已核实的失败数据。"""
        if diagnostic["reason"] == "insufficient_budget":
            message = "全部目标分配资金均不足以购买一股"
        elif diagnostic["reason"] == "unauthorized_negative_cash":
            message = (
                f"首次日终未授权负现金 {diagnostic['first_negative_cash']:.2f}"
                f"（{diagnostic['first_negative_date']}），"
                f"最低现金 {diagnostic['minimum_cash']:.2f}"
                f"（{diagnostic['minimum_cash_date']}），"
                f"资金基数 {diagnostic['sizing_basis']}，"
                f"融资未授权，限额 {diagnostic['financing_limit']:.2f}，"
                f"gap_budget_policy={diagnostic['gap_budget_policy']}"
            )
        else:
            raise ValueError(f"未知资金诊断 {diagnostic['reason']}")
        super().__init__(f"VN.py 策略执行失败：{message}")
        self.diagnostic = diagnostic


@dataclass
class BacktestResult:
    """汇集引擎回测产生的标准结果。"""

    metrics: dict[str, Any]
    equity: pd.DataFrame
    trades: pd.DataFrame
    orders: pd.DataFrame
    positions: pd.DataFrame
    signals: pd.DataFrame
    weights: pd.DataFrame
    optimizer_diagnostics: pd.DataFrame
    strategy_targets: pd.DataFrame
    logs: list[str]
    extra_artifacts: dict[str, pd.DataFrame] = field(default_factory=dict)
