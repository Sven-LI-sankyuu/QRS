"""券商原生委托的操作、方向、时效、价格及可追溯身份。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    Field,
    model_validator,
)

from qrs.contracts import StrictModel


class TradingIntentAction(StrEnum):
    """定义运行时支持的券商写入动作。"""

    SUBMIT = "submit"
    CANCEL = "cancel"
    REPLACE = "replace"


class TradingIntentSide(StrEnum):
    """定义订单方向。"""

    BUY = "buy"
    SELL = "sell"


class TradingOrderType(StrEnum):
    """定义首期券商执行支持的订单类型。"""

    MARKET = "market"
    LIMIT = "limit"
    STOP = "stop"


class TradingIntent(StrictModel):
    """描述策略提出、风险层裁决并由券商执行的稳定订单意图。"""

    intent_id: str = Field(min_length=16, max_length=64, pattern=r"^[0-9a-f]+$")
    run_id: str = Field(min_length=1)
    strategy_id: str = Field(min_length=1)
    decision_event_id: str = Field(min_length=1)
    sequence: int = Field(ge=0)
    action: TradingIntentAction = TradingIntentAction.SUBMIT
    purpose: Literal[
        "entry", "exit", "protective_stop", "cancel", "replace", "cash_allocation"
    ]
    instrument_id: str = Field(min_length=1)
    con_id: int = Field(gt=0)
    side: TradingIntentSide
    order_type: TradingOrderType
    quantity: float = Field(gt=0)
    limit_price: float | None = Field(default=None, gt=0)
    stop_price: float | None = Field(default=None, gt=0)
    decision_at: datetime
    effective_at: datetime
    expires_at: datetime
    reason: str = Field(min_length=1)
    replaces_intent_id: str | None = None
    outside_regular_hours: bool = False
    after_intent_ids: list[str] = Field(default_factory=list)
    time_in_force: Literal["DAY", "GTC"] | None = None

    @model_validator(mode="after")
    def validate_order_semantics(self) -> TradingIntent:
        """检查时间、价格字段和稳定身份是否完整一致。"""
        for value in (self.decision_at, self.effective_at, self.expires_at):
            if value.tzinfo is None:
                raise ValueError("交易意图时刻必须包含时区")
        if not self.decision_at <= self.effective_at < self.expires_at:
            raise ValueError("交易意图时间顺序无效")
        if self.order_type is TradingOrderType.LIMIT and self.limit_price is None:
            raise ValueError("限价单必须提供 limit_price")
        if self.order_type is TradingOrderType.STOP and self.stop_price is None:
            raise ValueError("止损单必须提供 stop_price")
        if (
            self.action is not TradingIntentAction.SUBMIT
            and not self.replaces_intent_id
        ):
            raise ValueError("修改和撤销必须引用原交易意图")
        expected = stable_intent_id(
            self.run_id,
            self.strategy_id,
            self.decision_event_id,
            self.instrument_id,
            self.action,
            self.sequence,
        )
        if self.intent_id != expected:
            raise ValueError("intent_id 与稳定身份字段不一致")
        return self


def stable_intent_id(
    run_id: str,
    strategy_id: str,
    decision_event_id: str,
    instrument_id: str,
    action: TradingIntentAction,
    sequence: int,
) -> str:
    """由业务身份生成可跨进程重放的订单意图摘要。"""
    value = json.dumps(
        [run_id, strategy_id, decision_event_id, instrument_id, action.value, sequence],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(value.encode()).hexdigest()


def create_trading_intent(**values: Any) -> TradingIntent:
    """先计算稳定身份，再严格创建订单意图。"""
    action = TradingIntentAction(values.get("action", TradingIntentAction.SUBMIT))
    values["action"] = action
    values["intent_id"] = stable_intent_id(
        str(values["run_id"]),
        str(values["strategy_id"]),
        str(values["decision_event_id"]),
        str(values["instrument_id"]),
        action,
        int(values["sequence"]),
    )
    return TradingIntent.model_validate(values)
