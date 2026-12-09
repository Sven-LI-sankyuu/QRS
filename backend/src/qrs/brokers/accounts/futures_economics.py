"""定义线性期货的真实金额、保证金及结算证据合同。

乘数来自具体月份的券商资格查询；保证金和现金结算来自带账户身份的券商事实。
本模块只计算和验证离线事实，不查询券商、不产生委托，也不推测缺失参数。
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from pydantic import Field, model_validator

from qrs.contracts import StrictModel
from qrs.data.instruments.subscription import InstrumentSubscription


def execution_notional(
    payload: dict[str, Any], instrument: InstrumentSubscription | None = None
) -> float:
    """返回计价币种的绝对名义成交额，期货必须提供已核验乘数。"""
    kind = payload.get("sec_type", instrument.sec_type if instrument else "STK")
    if kind not in {"STK", "FUT"}:
        raise ValueError("未实现该证券类型的成交金额")
    if instrument is not None:
        if int(payload["con_id"]) != instrument.con_id or kind != instrument.sec_type:
            raise ValueError("成交与月份合约身份不同")
        if payload.get("currency", instrument.currency) != instrument.currency:
            raise ValueError("成交计价币种与合约不同")
    multiplier = payload.get("multiplier")
    if multiplier is None:
        if kind == "FUT" and instrument is None:
            raise ValueError("期货成交缺少已核验乘数")
        multiplier = instrument.multiplier if instrument else 1
    multiplier = float(multiplier)
    if instrument is not None and multiplier != instrument.multiplier:
        raise ValueError("成交乘数与冻结合约不同")
    if kind == "STK" and multiplier != 1:
        raise ValueError("股票成交乘数必须为一")
    quantity, price = float(payload["quantity"]), float(payload["price"])
    if min(quantity, price, multiplier) <= 0 or not all(
        math.isfinite(value) for value in (quantity, price, multiplier)
    ):
        raise ValueError("成交数量、价格或乘数无效")
    result = quantity * price * multiplier
    if not math.isfinite(result):
        raise ValueError("成交金额溢出")
    return result


class FuturesMarginEvidence(StrictModel):
    """保存券商核验的单手初始和维持保证金，按账户、方向和有效期绑定。"""

    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    con_id: int = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    side: str = Field(pattern=r"^(buy|sell)$")
    initial_per_contract: float = Field(gt=0)
    maintenance_per_contract: float = Field(gt=0)
    source: str = Field(min_length=1)
    observed_at: datetime
    valid_until: datetime

    @model_validator(mode="after")
    def validate_evidence(self) -> FuturesMarginEvidence:
        """保证金有效期和资金层级必须完整且一致。"""
        if self.observed_at.tzinfo is None or self.valid_until.tzinfo is None:
            raise ValueError("保证金证据时刻必须带时区")
        if self.valid_until <= self.observed_at:
            raise ValueError("保证金证据有效期无效")
        if self.maintenance_per_contract > self.initial_per_contract:
            raise ValueError("维持保证金不能超过初始保证金")
        return self


class FuturesSettlementEvidence(StrictModel):
    """保存真实结算现金和结算价，执行覆盖集合防止重复结算或跨日漏账。"""

    settlement_id: str = Field(min_length=1)
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    con_id: int = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    trading_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    settlement_price: float = Field(gt=0)
    cash_variation: float
    effective_at: datetime
    observed_at: datetime
    source: str = Field(min_length=1)
    execution_ids: list[str]

    @model_validator(mode="after")
    def validate_evidence(self) -> FuturesSettlementEvidence:
        """结算事实必须带时区且覆盖唯一成交集合。"""
        if self.effective_at.tzinfo is None or self.observed_at.tzinfo is None:
            raise ValueError("结算证据时刻必须带时区")
        if self.observed_at < self.effective_at:
            raise ValueError("结算事实尚未生效")
        if len(set(self.execution_ids)) != len(self.execution_ids):
            raise ValueError("结算覆盖成交重复")
        return self


class FuturesPositionBasisEvidence(StrictModel):
    """保存已有期货底仓的券商结算成本，禁止从含义不明的均价反推。"""

    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    con_id: int = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    quantity: float
    settlement_price: float = Field(gt=0)
    effective_at: datetime
    observed_at: datetime
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_basis(self) -> FuturesPositionBasisEvidence:
        """已有底仓要求整数手数和明确的已生效结算时刻。"""
        if not self.quantity or not self.quantity.is_integer():
            raise ValueError("期货底仓必须为非零整数手数")
        if (
            self.effective_at.tzinfo is None
            or self.observed_at.tzinfo is None
            or self.observed_at < self.effective_at
        ):
            raise ValueError("期货底仓结算成本缺少已生效的带时区时刻")
        return self


def execution_economics(payload: dict[str, Any]) -> dict[str, Any]:
    """规范成交经济字段，供快照与事件去重及金额汇总共用。"""
    if "con_id" not in payload:
        result = {
            key: payload[key]
            for key in (
                "instrument_id",
                "quantity",
                "price",
                "currency",
                "side",
                "broker_at",
                "notional",
                "notional_currency",
            )
        }
        at = datetime.fromisoformat(result["broker_at"])
        if (
            not result["instrument_id"]
            or at.tzinfo is None
            or result["side"] not in {"buy", "sell"}
        ):
            raise ValueError("标准券商成交缺少真实身份、方向或时区")
        if any(
            not math.isfinite(float(result[key])) or float(result[key]) <= 0
            for key in ("quantity", "price")
        ) or (
            result["notional"] is not None
            and (not math.isfinite(float(result["notional"])) or result["notional"] < 0)
        ):
            raise ValueError("标准券商成交金额或数量无效")
        return result
    result = {
        key: payload[key]
        for key in ("con_id", "quantity", "price", "currency", "side", "broker_at")
    }
    at = datetime.fromisoformat(result["broker_at"])
    if at.tzinfo is None:
        raise ValueError("成交经济事实缺少带时区成交时刻")
    from datetime import UTC

    result["broker_at"] = at.astimezone(UTC).isoformat()
    result["con_id"] = int(result["con_id"])
    result["quantity"] = float(result["quantity"])
    result["price"] = float(result["price"])
    kind = payload.get("sec_type", "STK")
    if kind != "STK":
        result["sec_type"] = kind
        result["contract_month"] = payload.get("contract_month")
        if kind == "FUT" and not result["contract_month"]:
            raise ValueError("期货成交缺少实际合约月份")
        if payload.get("multiplier") is None:
            raise ValueError("衍生品成交缺少已核验乘数")
        result["multiplier"] = float(payload["multiplier"])
    execution_notional(result)
    return result


def position_risk_weight(position: dict[str, Any]) -> float | None:
    """返回以账户权益为分母的风险敞口比例，期货采用名义敞口。"""
    field = (
        "notional_weight_percent"
        if position.get("sec_type") == "FUT"
        else "weight_percent"
    )
    value = position.get(field)
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("持仓风险敞口比例为非有限数值")
    return value
