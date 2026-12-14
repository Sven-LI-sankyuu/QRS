"""保存回测执行器交付的账户、委托、成交与决策结果。"""

from dataclasses import dataclass, field
from typing import Any

import pandas as pd


class BudgetError(RuntimeError):
    """保留原生引擎回调失败前记录的整股预算证据。"""

    def __init__(self, diagnostic: dict[str, Any]) -> None:
        """只携带已核实的失败数据。"""
        super().__init__("VN.py 策略执行失败：全部目标分配资金均不足以购买一股")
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
