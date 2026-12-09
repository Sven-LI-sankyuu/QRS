"""定义账户风险限额，并根据在途订单与权威快照检查新委托。"""

from pydantic import BaseModel, ConfigDict, Field


class AccountRiskLimits(BaseModel):
    """券商中立的绝对金额及账户停单阈值，不自动缩小订单。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    allow_equity_short: bool = False
    short_collateral_rate: float = Field(default=1.5, ge=1)
    max_short_exposure_fraction: float = Field(default=0, ge=0)
    max_net_exposure_fraction: float = Field(default=1, gt=0)
    max_gross_exposure_fraction: float = Field(default=1, gt=0)
    max_order_notional: float = Field(gt=0)
    max_quote_age_seconds: float = Field(default=30, gt=0)
    max_daily_loss_fraction: float = Field(default=0.05, gt=0, le=1)
    max_drawdown_fraction: float = Field(default=0.15, gt=0, le=1)
    max_consecutive_rejects: int = Field(default=3, ge=1)


def check_broker_order(request, *, broker, snapshot, limits, now):
    """通用发送前检查：报价、在途占用、多空授权、净敞口和保证金同路径裁决。"""
    from decimal import Decimal

    from qrs.brokers.contracts import validate_order

    spec = broker.symbol_spec(request.symbol)
    validate_order(request, spec)
    quote = broker.latest_quote(request.symbol)
    if (
        not 0
        <= (now - quote.observed_at).total_seconds()
        <= limits.max_quote_age_seconds
    ):
        raise ValueError("stale_quote")
    if spec.currency != snapshot.currency:
        raise ValueError("unverified_currency_conversion")
    price = max(quote.ask, request.limit_price or quote.ask)
    notional = price * request.quantity * spec.contract_size
    if notional > Decimal(str(limits.max_order_notional)):
        raise ValueError("max_order_notional")
    quantities = {}
    for position in broker.positions():
        quantities[position.symbol] = (
            quantities.get(position.symbol, Decimal(0)) + position.quantity
        )
    reserved = Decimal(0)
    orders = broker.open_orders()
    for order in orders:
        pending = order.request
        remaining = pending.quantity - order.filled_quantity
        pending_spec = broker.symbol_spec(pending.symbol)
        pending_quote = broker.latest_quote(pending.symbol)
        pending_price = max(pending.limit_price or pending_quote.ask, pending_quote.ask)
        rate = pending_spec.initial_margin_rate or Decimal(1)
        if not pending.reduce_only:
            reserved += remaining * pending_price * pending_spec.contract_size * rate
        quantities[pending.symbol] = quantities.get(
            pending.symbol, Decimal(0)
        ) + remaining * (1 if pending.side == "buy" else -1)
    held = quantities.get(request.symbol, Decimal(0))
    delta = request.quantity * (1 if request.side == "buy" else -1)
    reduction = held * delta < 0 and abs(delta) <= abs(held)
    if request.reduce_only:
        scoped = [
            p
            for p in broker.positions()
            if p.symbol == request.symbol
            and (request.position_id is None or p.position_id == request.position_id)
        ]
        signed = sum((p.quantity for p in scoped), Decimal(0))
        if (
            not signed
            or signed * delta >= 0
            or abs(delta) > abs(signed)
            or any(o.request.symbol == request.symbol for o in orders)
        ):
            raise ValueError("invalid_reduce_only_position")
    new = held + delta
    if not reduction:
        if (
            spec.initial_margin_rate is None
            and new < 0
            and not limits.allow_equity_short
        ):
            raise ValueError("equity_short_not_authorized")
        rate = spec.initial_margin_rate or (
            max(Decimal(str(limits.short_collateral_rate)) - 1, Decimal(0))
            if new < 0
            else Decimal(1)
        )
        if snapshot.available_funds - reserved < notional * rate:
            raise ValueError("insufficient_available_funds_or_margin")
    quantities[request.symbol] = new
    gross, net, short = Decimal(0), Decimal(0), Decimal(0)
    for symbol, quantity in quantities.items():
        q, s = broker.latest_quote(symbol), broker.symbol_spec(symbol)
        value = quantity * (q.bid if quantity >= 0 else q.ask) * s.contract_size
        gross += abs(value)
        net += value
        short += max(-value, Decimal(0))
    if not reduction:
        if snapshot.equity <= 0:
            raise ValueError("nonpositive_account_equity")
        if short > snapshot.equity * Decimal(str(limits.max_short_exposure_fraction)):
            raise ValueError("max_short_exposure")
        if abs(net) > snapshot.equity * Decimal(str(limits.max_net_exposure_fraction)):
            raise ValueError("max_net_exposure")
        if gross > snapshot.equity * Decimal(str(limits.max_gross_exposure_fraction)):
            raise ValueError("max_gross_exposure")
    return {
        "accepted": True,
        "notional": str(notional),
        "reserved": str(reserved),
        "at": now.isoformat(),
    }
