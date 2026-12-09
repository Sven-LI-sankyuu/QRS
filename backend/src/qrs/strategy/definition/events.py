"""定义策略可接收的已知行情和账户事件。"""

from datetime import datetime
from typing import Any, Literal

from pydantic import Field, field_validator

from qrs.contracts import StrictModel


class StrategyRuntimeEvent(StrictModel):
    """承载已经标准化并具有稳定身份的策略输入事件。"""

    event_id: str = Field(min_length=1)
    kind: Literal[
        "completed_bar",
        "session_open",
        "session_close",
        "timer",
        "order_maintenance",
        "broker_order",
        "broker_execution",
        "broker_fee",
        "stock_cash_activity",
        "account_snapshot",
        "futures_settlement",
        "futures_margin",
        "futures_position_basis",
        "contract_roll",
        "input_revision",
        "market_recovery",
        "market_health",
        "resume",
    ]
    observed_at: datetime
    payload: dict[str, Any]

    @field_validator("observed_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        """要求事件观察时刻包含时区。"""
        if value.tzinfo is None:
            raise ValueError("observed_at 必须包含时区")
        return value
