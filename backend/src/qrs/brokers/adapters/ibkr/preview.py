"""将显式账户目标转换为美股现金多头整数股预览，逐项检查风险但不提交委托。"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.strategy.composition.aggregation import aggregate_strategy_targets
from qrs.strategy.composition.contracts import StrategyTarget

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Nonnegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class PriceObservation(BaseModel):
    """保存有来源和可核对时间的美元参考价格。"""

    model_config = ConfigDict(extra="forbid")
    price: Positive
    observed_at: AwareDatetime
    source: str = Field(min_length=1)


class RiskLimits(BaseModel):
    """要求每项预览限额显式配置，禁止以缺省替代业务决策。"""

    model_config = ConfigDict(extra="forbid")
    max_gross_exposure: Positive
    max_net_exposure: Positive
    max_instrument_weight: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
    max_order_notional: Positive
    max_target_age_seconds: Positive
    max_price_age_seconds: Positive
    max_snapshot_age_seconds: Positive
    cash_buffer: Nonnegative


class PreviewRequest(BaseModel):
    """完整提供策略目标、预算和价格；账户资金与持仓来自单独快照。"""

    model_config = ConfigDict(extra="forbid")
    currency: Literal["USD"]
    targets: list[StrategyTarget] = Field(min_length=1)
    strategy_budgets: dict[str, Nonnegative]
    prices: dict[str, PriceObservation]
    limits: RiskLimits


def _age(when: datetime, now: datetime, maximum: float, label: str) -> None:
    """拒绝未来值和超过允许年龄的目标、行情或账户状态。"""
    if when.tzinfo is None or now.tzinfo is None:
        raise ValueError(f"{label}时间必须带时区")
    age = (now - when).total_seconds()
    if not 0 <= age <= maximum:
        raise ValueError(f"{label}时间超前或已过期")


def preview_targets(
    request: PreviewRequest, snapshot: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """用完整券商观察生成目标差额，风险违规一律拒绝且不裁剪目标。"""
    from .broker import finite

    if snapshot.get("schema_version") != "ibkr-snapshot-1.0":
        raise ValueError("不支持的账户快照 Schema")
    limits = request.limits
    _age(
        datetime.fromisoformat(snapshot["started_at"]),
        now,
        limits.max_snapshot_age_seconds,
        "账户快照",
    )
    _age(
        datetime.fromisoformat(snapshot["completed_at"]),
        now,
        limits.max_snapshot_age_seconds,
        "账户快照结束",
    )
    if snapshot["open_orders"]:
        raise ValueError("账户存在未完成订单，需先核对订单后再生成目标差额")
    account = snapshot["account"]
    if account["currency"] != request.currency:
        raise ValueError("首期目标预览只支持 USD 基础货币账户")
    equity, available = finite(account["equity"]), finite(account["available_funds"])
    if equity <= 0 or available < 0:
        raise ValueError("权益必须为正，可用资金不能为负")
    for target in request.targets:
        if not math.isfinite(target.target_weight):
            raise ValueError("目标权重必须有限")
        _age(target.decision_at, now, limits.max_target_age_seconds, "目标决策")
        _age(target.effective_at, now, limits.max_target_age_seconds, "目标生效")
    weights, _ = aggregate_strategy_targets(
        request.targets,
        request.strategy_budgets,
        max_gross_exposure=limits.max_gross_exposure,
        max_instrument_weight=limits.max_instrument_weight,
    )
    if any(weight < 0 for weight in weights.values()):
        raise ValueError("首期预览仅支持现金多头，拒绝负目标")
    net = sum(weights.values())
    if abs(net) > limits.max_net_exposure + 1e-12:
        raise ValueError("目标净敞口超过限制")
    if sum(abs(w) for w in weights.values()) > 1 + 1e-12:
        raise ValueError("现金多头目标总权重不能超过 1")
    if set(request.prices) != set(weights):
        raise ValueError("参考价格必须与账户目标完整对应")
    current: dict[str, float] = {}
    for position in snapshot["positions"]:
        contract = position["contract"]
        quantity = finite(position["quantity"])
        if quantity == 0:
            continue
        if contract["secType"] != "STK" or contract["currency"] != "USD":
            raise ValueError("账户含不支持的非美元股票持仓")
        if quantity < 0 or not quantity.is_integer():
            raise ValueError("首期预览拒绝空头或碎股持仓")
        instrument = f"us_equity:{contract['symbol']}"
        if instrument in current:
            raise ValueError("同一股票符号对应多个持仓合约，需确认映射")
        current[instrument] = quantity
    if set(current) - set(weights):
        raise ValueError("已有持仓缺少显式目标；清仓需提供零目标")
    orders = []
    invested, purchases = 0.0, 0.0
    for instrument, weight in weights.items():
        if not instrument.startswith("us_equity:") or not instrument.removeprefix(
            "us_equity:"
        ):
            raise ValueError("首期预览仅支持明确的 us_equity 标的")
        price = request.prices[instrument]
        _age(price.observed_at, now, limits.max_price_age_seconds, "参考价格")
        target_quantity = math.floor(weight * equity / price.price)
        held = current.get(instrument, 0)
        delta = target_quantity - held
        notional = abs(delta) * price.price
        if notional > limits.max_order_notional:
            raise ValueError(f"单笔订单参考金额超过限制: {instrument}")
        purchases += max(delta, 0) * price.price
        invested += target_quantity * price.price
        orders.append(
            {
                "instrument_id": instrument,
                "weight": weight,
                "current_quantity": held,
                "target_quantity": target_quantity,
                "delta_quantity": delta,
                "reference_price": price.price,
                "reference_notional": notional,
                "price_source": price.source,
            }
        )
    if purchases + limits.cash_buffer > available:
        raise ValueError("买入参考金额加资金缓冲超过可用资金")
    return {
        "status": "preview_only",
        "submitted": False,
        "state": "DISARMED",
        "account_digest": snapshot["account_digest"],
        "as_of": now.isoformat(),
        "gross_exposure": sum(abs(w) for w in weights.values()),
        "net_exposure": net,
        "reference_cash_after_rounding": equity - invested,
        "orders": orders,
    }
