"""定义带因果时间边界的中性订单意图。"""

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, model_validator

from qrs.brokers.contracts import BrokerOrderRequest


class OrderIntent(BrokerOrderRequest):
    """券商中性意图；订单字段与 BrokerOrderRequest 一一对应，时间由运行时执行。"""

    effective_at: AwareDatetime
    expires_at: AwareDatetime
    action: Literal["submit", "cancel", "replace"] = "submit"
    target_client_order_id: str | None = None
    after_client_order_ids: tuple[str, ...] = ()

    @model_validator(mode="after")
    def valid_activation(self):
        """禁止空有效区间。"""
        if self.expires_at <= self.effective_at:
            raise ValueError("订单有效期必须晚于激活时间")
        if (self.action != "submit") != (self.target_client_order_id is not None):
            raise ValueError("撤改动作必须且只能引用原客户订单身份")
        if self.client_order_id in self.after_client_order_ids:
            raise ValueError("订单动作不能依赖自身")
        if self.target_client_order_id == self.client_order_id:
            raise ValueError("撤改动作不能引用自身")
        return self

    def to_broker_request(self, now: datetime):
        """在有效时间内无损转换，时间门禁仍保留于审计记录。"""
        if now.utcoffset() is None or not self.effective_at <= now < self.expires_at:
            raise ValueError("order_outside_effective_interval")
        return BrokerOrderRequest.model_validate(
            self.model_dump(
                exclude={
                    "effective_at",
                    "expires_at",
                    "action",
                    "target_client_order_id",
                    "after_client_order_ids",
                }
            )
        )
