"""定义带因果时间边界的中性订单意图。"""

from datetime import datetime

from pydantic import AwareDatetime, model_validator

from qrs.brokers.contracts import BrokerOrderRequest


class OrderIntent(BrokerOrderRequest):
    """券商中性意图；订单字段与 BrokerOrderRequest 一一对应，时间由运行时执行。"""

    effective_at: AwareDatetime
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def valid_activation(self):
        """禁止空有效区间。"""
        if self.expires_at <= self.effective_at:
            raise ValueError("订单有效期必须晚于激活时间")
        return self

    def to_broker_request(self, now: datetime):
        """在有效时间内无损转换，时间门禁仍保留于审计记录。"""
        if now.utcoffset() is None or not self.effective_at <= now < self.expires_at:
            raise ValueError("order_outside_effective_interval")
        return BrokerOrderRequest.model_validate(
            self.model_dump(exclude={"effective_at", "expires_at"})
        )
