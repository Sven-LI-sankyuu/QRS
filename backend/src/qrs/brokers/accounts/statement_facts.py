"""账户来源提供的标准成交事实；保留原件定位和可匹配的身份层级。"""

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StatementExecution(BaseModel):
    """报告日级成交，原始方向、合约格式和费用符号已由来源转换。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    day: date
    execution_id: str
    instrument: str = Field(min_length=1)
    native_contract: str | None = None
    side: Literal["buy", "sell"]
    quantity: Decimal = Field(gt=0)
    price: Decimal = Field(gt=0)
    currency: str
    notional_base: Decimal | None = Field(default=None, ge=0)
    commission: Decimal
    fee_currency: str
    source_ref: str = Field(min_length=1)
