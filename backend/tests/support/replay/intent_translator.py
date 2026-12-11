"""把目标翻译成精确订单；减仓阶段结束后用实际可用资金重新计算开仓阶段。"""

import hashlib
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from pydantic import Field

from qrs.brokers.contracts import BrokerModel, BrokerQuote, BrokerSymbolSpec
from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.definition.core import PortfolioView, TargetDecision


class TranslationPlan(BrokerModel):
    """当前阶段订单和未满足目标；运行时必须等待全部减仓委托终结。"""

    phase: str
    intents: tuple[OrderIntent, ...]
    target_quantities: dict[str, Decimal]
    deferred: dict[str, Decimal] = Field(default_factory=dict)


def stepped(value: Decimal, step: Decimal) -> Decimal:
    """按绝对数量向零取整，保留任意十进制步长。"""
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def translate_targets_to_intents(
    decision: TargetDecision,
    portfolio: PortfolioView,
    quotes: dict[str, BrokerQuote],
    specs: dict[str, BrokerSymbolSpec],
    *,
    decision_id: str,
    fee_bps: Decimal = Decimal(0),
    target_quantities: dict[str, Decimal] | None = None,
    margin_rates: dict[str, Decimal] | None = None,
) -> TranslationPlan:
    """固定资金基数和目标数量；先返回减仓单，后续调用只花已释放的真实资金。"""
    if not Decimal(0) <= fee_bps < 10000:
        raise ValueError("费率无效")
    symbols = set(decision.weights)
    if decision.semantics == "complete":
        symbols |= set(portfolio.quantities)
    if portfolio.currency and any(
        specs[symbol].currency != portfolio.currency for symbol in symbols
    ):
        raise ValueError("跨币种目标权重需要明确的定仓汇率")
    if target_quantities is None:
        capital = decision.fixed_capital or (
            portfolio.equity if decision.capital_basis == "equity" else portfolio.cash
        )
        if capital < 0:
            raise ValueError("目标资金基数不能为负")
        target_quantities = {}
        for symbol in sorted(symbols):
            if symbol in decision.untradable:
                target_quantities[symbol] = portfolio.quantities.get(symbol, Decimal(0))
                continue
            quote, spec = quotes[symbol], specs[symbol]
            weight = decision.weights.get(symbol, Decimal(0))
            price = quote.ask if weight >= 0 else quote.bid
            target_quantities[symbol] = stepped(
                capital
                * (1 - decision.cash_buffer)
                * weight
                / (price * spec.contract_size),
                spec.volume_step,
            )
    reductions, additions = [], []
    for symbol, target in sorted(target_quantities.items()):
        held = portfolio.quantities.get(symbol, Decimal(0))
        if held and (target * held <= 0 or abs(target) < abs(held)):
            reductions.append((symbol, -held if target * held <= 0 else target - held))
        elif target != held:
            additions.append((symbol, target - held))
    phase = "reduce" if reductions else "increase"
    candidates = reductions or additions
    budget = max(
        Decimal(0), portfolio.available_funds - portfolio.equity * decision.cash_buffer
    )
    intents, deferred = [], {}
    for symbol, delta in candidates:
        spec, quote = specs[symbol], quotes[symbol]
        buy = delta > 0
        price = quote.ask if buy else quote.bid
        price += decision.limit_offset if buy else -decision.limit_offset
        if price <= 0:
            raise ValueError("委托价格必须为正")
        price = (price / spec.price_tick).to_integral_value(
            rounding=ROUND_UP if buy else ROUND_DOWN
        ) * spec.price_tick
        quantity = abs(delta)
        if phase == "increase":
            rate = margin_rates[symbol] if margin_rates is not None else Decimal(1)
            unit_cost = price * spec.contract_size * (rate + fee_bps / 10000)
            quantity = min(quantity, stepped(budget / unit_cost, spec.volume_step))
            budget -= quantity * unit_cost
        quantity = stepped(quantity, spec.volume_step)
        if quantity < abs(delta):
            deferred[symbol] = abs(delta) - quantity
        if quantity < spec.volume_min:
            continue
        identity = hashlib.sha256(
            (
                f"{decision_id}:{phase}:{symbol}:"
                f"{portfolio.quantities.get(symbol, 0)}:{quantity}"
            ).encode()
        ).hexdigest()[:40]
        intents.append(
            OrderIntent(
                client_order_id=identity,
                symbol=symbol,
                side="buy" if buy else "sell",
                quantity=quantity,
                order_type="limit",
                limit_price=price,
                reduce_only=phase == "reduce",
                effective_at=decision.timing.effective_at,
                expires_at=decision.timing.expires_at,
            )
        )
    return TranslationPlan(
        phase=phase,
        intents=tuple(intents),
        target_quantities=target_quantities,
        deferred=deferred,
    )
