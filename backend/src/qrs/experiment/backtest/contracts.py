"""保存回测执行器交付的账户、委托、成交与决策结果。"""

from dataclasses import dataclass, field
from typing import Any

import pandas as pd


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
