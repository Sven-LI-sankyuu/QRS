"""定义账户风险限额，并根据在途订单与权威快照检查新委托。"""

from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    StringConstraints,
    model_validator,
)


class AccountRiskLimits(BaseModel):
    """券商中立的绝对金额及账户停单阈值，不自动缩小订单。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    require_currency_cash: bool = Field(
        default=False,
        description="股票买入必须由实际计价币余额覆盖，不使用折算购买力。",
    )
    require_settled_cash: bool = False

    @model_validator(mode="before")
    @classmethod
    def reject_conversion(cls, data):
        """原币发送合同不承接单独测算或其他风控入口的兑换权限。"""
        if (
            isinstance(data, dict)
            and {"funding_policy", "conversion", "max_auto_fx_notional"} & data.keys()
        ):
            raise ValueError("账户支付仅支持原币或已结算原币，不能指定换汇或融资路径")
        return data

    def require_payment_support(self, broker):
        """在连接或冻结之前排除确定不提供相关原币事实的内置配置。"""
        if not self.checks_payment:
            if self.payment_fee_buffer:
                raise ValueError("费用预留须启用原币支付检查")
            return
        if broker.kind in {"binance", "mt5"} or (
            broker.kind == "paper_sim"
            and (
                broker.parameters.get("account_type", "equity_cash") != "equity_cash"
                or "account_type" in broker.environment_variables
            )
        ):
            raise ValueError("当前账户配置不提供原币支付余额")
        if broker.kind == "alpaca" and self.require_settled_cash:
            raise ValueError("当前 Alpaca 接入不提供已结算原币余额")

    @property
    def checks_payment(self):
        """已结算模式同时要求真实原币足额。"""
        return self.require_currency_cash or self.require_settled_cash

    payment_fee_buffer: float = Field(default=0, ge=0)
    allow_equity_short: bool = False
    short_collateral_rate: float = Field(default=1.5, ge=1)
    max_short_exposure_fraction: float = Field(default=0, ge=0)
    max_net_exposure_fraction: float = Field(default=1, gt=0)
    max_gross_exposure_fraction: float = Field(default=1, gt=0)
    max_order_notional: float = Field(gt=0)
    quote_currency_order_caps: dict[
        Annotated[str, StringConstraints(pattern=r"^(?:[A-Z]{3}|USDT)$")], PositiveFloat
    ] = Field(
        default_factory=dict, description="按已核验合约计价币种另设的单笔绝对上限。"
    )
    max_order_equity_fraction: float | None = Field(
        default=None,
        gt=0,
        le=1,
        description="单笔名义金额占实际整账户净资产的上限；与绝对金额同时约束。",
    )
    max_allocated_gross_fraction: float | None = Field(
        default=None,
        gt=0,
        le=1,
        description="受管持仓及未成交买单合计占实际整账户净资产的上限。",
    )
    max_daily_buy_equity_fraction: float | None = Field(
        default=None,
        gt=0,
        le=10,
        description="当日实际股票买入及未成交买单占账户净资产的上限。",
    )
    minimum_available_funds: float = Field(
        default=0,
        ge=0,
        description="新增风险后要求保留的整账户可用资金。",
    )
    allocation_excluded_symbols: tuple[str, ...] = Field(
        default=(),
        description="明确独立管理的账户底仓；仍计入整账户毛敞口和净敞口。",
    )
    paper_stop_mark_window: tuple[AwareDatetime, AwareDatetime] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="仅盈透模拟账户，可在冻结的半开区间内按同币种新鲜持仓估值核验长期减仓卖出止损。",
    )

    @model_validator(mode="after")
    def validate_mark_window(self):
        """过渡窗口必须有界且正向。"""
        if (
            self.paper_stop_mark_window
            and self.paper_stop_mark_window[0] >= self.paper_stop_mark_window[1]
        ):
            raise ValueError("止损估值授权时段无效")
        return self

    max_quote_age_seconds: float = Field(default=30, gt=0)
    max_daily_loss_fraction: float = Field(default=0.05, gt=0, le=1)
    max_drawdown_fraction: float = Field(default=0.15, gt=0, le=1)
    max_consecutive_rejects: int = Field(default=3, ge=1)


def check_broker_order(
    request,
    *,
    broker,
    snapshot,
    limits,
    now,
    clock=None,
    daily_buy_notional=None,
    payment_inventory=None,
):
    """通用发送前检查：报价、在途占用、多空授权、净敞口和保证金同路径裁决。"""
    from decimal import Decimal
    from functools import cache

    from qrs.brokers.accounts.funding import PaymentDenied, cash_payment, pending_cost
    from qrs.brokers.contracts import QuoteUnavailable, validate_order

    # 只在同一笔风险计算内复用合约规格。适配器发送前仍独立核验。
    paired = getattr(type(broker), "quoted_spec", None)
    paired_quotes = {}

    @cache
    def contract_spec(symbol):
        """合约阶梯需要询价时，同时保留这一次报价的真实来源时间。"""
        if paired is None:
            return broker.symbol_spec(symbol)
        contract, paired_quotes[symbol] = paired(broker, symbol)
        return contract

    spec = contract_spec(request.symbol)
    validate_order(request, spec, at=now)
    if request.order_type not in broker.capabilities().order_types:
        raise ValueError("unsupported_order_type")
    quotes = {}

    def fresh_quote(symbol):
        """本次检查共用每个品种的一条真实双边报价。"""
        if symbol not in quotes:
            observed = paired_quotes.get(symbol) or broker.latest_quote(symbol)
            quote_now = clock.now() if clock is not None else now
            if observed.symbol != symbol:
                raise ValueError("quote_symbol_mismatch")
            if observed.observed_at > quote_now:
                raise ValueError("future_quote")
            if (
                not 0
                <= (quote_now - observed.observed_at).total_seconds()
                <= limits.max_quote_age_seconds
            ):
                raise ValueError("stale_quote")
            quotes[symbol] = observed
        return quotes[symbol]

    # 模拟盘的减仓止损按已有持仓核价，不能因一侧盘口短暂静默而放弃保护。
    protection_mark = None
    if (
        request.persistent_protection
        and request.side == "sell"
        and not request.condition
        and not request.arca_session
        and getattr(broker, "adapter_id", None) == "ibkr"
        and getattr(getattr(broker, "config", None), "environment", None) == "paper"
    ):
        import time

        for attempt in range(3):
            try:
                quote = fresh_quote(request.symbol)
                break
            except (QuoteUnavailable, ValueError) as exc:
                if not isinstance(exc, QuoteUnavailable) and str(exc) != "stale_quote":
                    raise
                if attempt < 2:
                    time.sleep(0.1)
                    continue
                instant = clock.now() if clock else now
                window = limits.paper_stop_mark_window
                if not window or not window[0] <= instant < window[1]:
                    raise
                if payment_inventory is None:
                    payment_inventory = broker.positions(), broker.open_orders()
                held_rows = [
                    p for p in payment_inventory[0] if p.symbol == request.symbol
                ]
                instant = clock.now() if clock else now
                if len(held_rows) != 1:
                    raise
                held_row = held_rows[0]
                if not (
                    held_row.quantity > 0
                    and held_row.market_price
                    and held_row.market_price > 0
                    and held_row.valuation_at
                    and held_row.valuation_currency == spec.currency
                    and 0
                    <= (instant - held_row.valuation_at).total_seconds()
                    <= limits.max_quote_age_seconds
                ):
                    raise
                protection_mark = held_row.market_price
                quote = None
    else:
        quote = fresh_quote(request.symbol)
    if request.arca_session and not request.arca_session.executable(
        quote, clock.now() if clock else now
    ):
        raise ValueError("arca_quote_unavailable")
    conversions = {}

    def multiplier(contract):
        """用同次风控内已核验且新鲜的卖价上界计算账户币种名义金额。"""
        if contract.currency == snapshot.currency:
            return contract.contract_size
        if contract.currency not in conversions:
            from qrs.brokers.contracts import BrokerCurrencyQuote

            fetch = getattr(broker, "currency_quote", None)
            if not callable(fetch):
                raise ValueError("unverified_currency_conversion")
            fx = BrokerCurrencyQuote.model_validate(
                fetch(contract.currency, snapshot.currency)
            )
            observed = clock.now() if clock is not None else now
            if (fx.base, fx.counter) != (contract.currency, snapshot.currency) or not (
                0
                <= (observed - fx.observed_at).total_seconds()
                <= limits.max_quote_age_seconds
            ):
                raise ValueError("unverified_currency_conversion")
            conversions[contract.currency] = fx
        return contract.contract_size * conversions[contract.currency].ask

    mark = protection_mark if protection_mark is not None else quote.ask
    price = max(mark, request.limit_price or mark, request.stop_price or mark)
    quantities = {}
    inventory = getattr(broker, "risk_inventory", None)
    positions, orders = (
        payment_inventory
        if payment_inventory is not None
        else inventory()
        if callable(inventory)
        else (broker.positions(), broker.open_orders())
    )
    for position in positions:
        quantities[position.symbol] = (
            quantities.get(position.symbol, Decimal(0)) + position.quantity
        )
    marks = {}
    for position in positions:
        if position.market_price is None:
            continue
        contract = contract_spec(position.symbol)
        observed = clock.now() if clock is not None else now
        if (
            position.valuation_currency != contract.currency
            or position.valuation_at > observed
        ):
            raise ValueError("unverified_position_valuation")
        if position.symbol in marks and marks[position.symbol] != position.market_price:
            raise ValueError("conflicting_position_valuation")
        marks[position.symbol] = position.market_price

    def risk_price(symbol, side):
        """其他持仓使用已核验账户估值，实际交易目标始终要求新鲜双边报价。"""
        if symbol == request.symbol and protection_mark is not None:
            return protection_mark
        if symbol != request.symbol and symbol in marks:
            return marks[symbol]
        current = fresh_quote(symbol)
        return current.ask if side == "buy" else current.bid

    reserved = Decimal(0)
    pending_buys = Decimal(0)
    effective_quantity = request.quantity
    if request.replaces_order_id is not None:
        if not broker.capabilities().order_modification:
            raise ValueError("unsupported_order_modification")
        originals = [o for o in orders if o.order_id == request.replaces_order_id]
        if (
            len(originals) != 1
            or originals[0].request.symbol != request.symbol
            or originals[0].request.side != request.side
            or originals[0].request.order_type != request.order_type
            or originals[0].request.time_in_force != request.time_in_force
            or request.quantity < originals[0].filled_quantity
        ):
            raise ValueError("invalid_order_replacement")
        effective_quantity -= originals[0].filled_quantity
        if effective_quantity <= 0:
            raise ValueError("zero_remaining_order_replacement")
        orders = [o for o in orders if o.order_id != request.replaces_order_id]
    quote_amount = price * effective_quantity * spec.contract_size
    if limits.quote_currency_order_caps:
        cap = limits.quote_currency_order_caps.get(spec.currency)
        if cap is None or quote_amount > Decimal(str(cap)):
            raise ValueError("quote_currency_order_cap")
    notional = price * effective_quantity * multiplier(spec)
    margin_for = getattr(broker, "initial_margin", None)
    if notional > Decimal(str(limits.max_order_notional)):
        raise ValueError("max_order_notional")
    if limits.max_order_equity_fraction is not None and notional > (
        snapshot.equity * Decimal(str(limits.max_order_equity_fraction))
    ):
        raise ValueError("max_order_equity_fraction")
    allocated = sum(
        (
            abs(position.quantity)
            * risk_price(position.symbol, "buy")
            * multiplier(contract_spec(position.symbol))
            for position in positions
            if position.symbol not in limits.allocation_excluded_symbols
        ),
        Decimal(0),
    )
    cash_reservations = {}
    pending_sales = []
    buffer = Decimal(str(limits.payment_fee_buffer))
    for order in orders:
        pending = order.request
        remaining = pending.quantity - order.filled_quantity
        pending_spec = contract_spec(pending.symbol)
        pending_price_mark = risk_price(pending.symbol, "buy")
        pending_price = max(
            pending.limit_price or pending_price_mark,
            pending.stop_price or pending_price_mark,
            pending_price_mark,
        )
        if (
            limits.checks_payment
            and request.side == "buy"
            and pending_spec.currency == spec.currency
        ):
            if (
                pending.side == "sell"
                and pending.reduce_only
                and pending.order_type == "limit"
                and remaining > 0
            ):
                pending_sales.append(pending.client_order_id)
            pending_cost(
                cash_reservations,
                order,
                pending_price,
                pending_spec.contract_size,
                buffer,
            )
        rate = pending_spec.initial_margin_rate or Decimal(1)
        if not pending.reduce_only:
            reserved += (
                margin_for(
                    pending.symbol,
                    pending.side,
                    remaining,
                    pending_price,
                    snapshot.currency,
                )
                if callable(margin_for)
                else remaining * pending_price * multiplier(pending_spec) * rate
            )
        if (
            pending.side == "buy"
            and pending.symbol not in limits.allocation_excluded_symbols
        ):
            allocated += remaining * pending_price * multiplier(pending_spec)
            pending_buys += remaining * pending_price * multiplier(pending_spec)
        quantities[pending.symbol] = quantities.get(
            pending.symbol, Decimal(0)
        ) + remaining * (1 if pending.side == "buy" else -1)
    held = quantities.get(request.symbol, Decimal(0))
    delta = effective_quantity * (1 if request.side == "buy" else -1)
    reduction = held * delta < 0 and abs(delta) <= abs(held)
    if spec.account_mode == "hedging":
        reduction = False
    if request.reduce_only:
        scoped = [
            p
            for p in positions
            if p.symbol == request.symbol
            and (request.position_id is None or p.position_id == request.position_id)
        ]
        signed = sum((p.quantity for p in scoped), Decimal(0))
        if (
            not signed
            or signed * delta >= 0
            or abs(delta) > abs(signed)
            or effective_quantity
            > abs(signed)
            - sum(
                (
                    o.request.quantity - o.filled_quantity
                    for o in orders
                    if o.request.symbol == request.symbol
                    and o.request.side == request.side
                ),
                Decimal(0),
            )
        ):
            raise ValueError("invalid_reduce_only_position")
        if spec.account_mode == "hedging":
            if not request.position_id or len(scoped) != 1:
                raise ValueError("invalid_reduce_only_position")
            reduction = True
    new = held + delta
    actual_held = sum(
        (p.quantity for p in positions if p.symbol == request.symbol),
        Decimal(0),
    )
    actual_reduction = actual_held * delta < 0 and abs(delta) <= abs(actual_held)
    if (
        limits.max_allocated_gross_fraction is not None
        and request.symbol not in limits.allocation_excluded_symbols
        and not actual_reduction
    ):
        projected_allocation = allocated + notional
        if projected_allocation > snapshot.equity * Decimal(
            str(limits.max_allocated_gross_fraction)
        ):
            raise ValueError("max_allocated_gross_fraction")
    if (
        limits.max_daily_buy_equity_fraction is not None
        and request.side == "buy"
        and request.symbol not in limits.allocation_excluded_symbols
    ):
        if daily_buy_notional is None:
            raise ValueError("missing_verified_daily_buy_notional")
        if daily_buy_notional + pending_buys + notional > snapshot.equity * Decimal(
            str(limits.max_daily_buy_equity_fraction)
        ):
            raise ValueError("max_daily_buy_equity_fraction")
    payment = None
    if limits.checks_payment and request.side == "buy" and not request.reduce_only:
        payment = cash_payment(
            balances=snapshot.cash_by_currency,
            settled=snapshot.settled_by_currency,
            currency=spec.currency,
            reservations=cash_reservations,
            require_settled=limits.require_settled_cash,
            demand={request.client_order_id: quote_amount + buffer},
            observed_at=snapshot.observed_at,
            now=clock.now() if clock else now,
            expires_at=request.submit_before,
            pending_releases=tuple(pending_sales),
            max_age=limits.max_quote_age_seconds,
        )
        payment["fee_buffer"] = str(buffer)
        if not payment["confirmed"]:
            reason = (
                "insufficient_settled_currency"
                if limits.require_settled_cash
                else "insufficient_currency_cash"
            )
            if payment.get("reason") == "intent_expired":
                reason = "intent_expired"
            raise PaymentDenied(reason, payment)
    required_margin = Decimal(0)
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
        required_margin = (
            margin_for(
                request.symbol,
                request.side,
                effective_quantity,
                price,
                snapshot.currency,
            )
            if callable(margin_for)
            else notional * rate
        )
        if snapshot.available_funds - reserved < required_margin:
            raise ValueError("insufficient_available_funds_or_margin")
        if snapshot.available_funds - reserved - required_margin < Decimal(
            str(limits.minimum_available_funds)
        ):
            raise ValueError("minimum_available_funds")
    quantities[request.symbol] = new
    gross, net, short = Decimal(0), Decimal(0), Decimal(0)
    exposures = list(quantities.items())
    if spec.account_mode == "hedging":
        exposures = [
            (
                p.symbol,
                p.quantity
                + (
                    delta
                    if request.reduce_only
                    and p.symbol == request.symbol
                    and p.position_id == request.position_id
                    else 0
                ),
            )
            for p in positions
        ]
        exposures.extend(
            (
                o.request.symbol,
                (o.request.quantity - o.filled_quantity)
                * (1 if o.request.side == "buy" else -1),
            )
            for o in orders
        )
        if not request.reduce_only:
            exposures.append((request.symbol, delta))
    for symbol, quantity in exposures:
        s = contract_spec(symbol)
        value = (
            quantity
            * risk_price(symbol, "sell" if quantity >= 0 else "buy")
            * multiplier(s)
        )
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
        **(
            {
                "protective_valuation": str(protection_mark),
                "valuation_at": held_row.valuation_at.isoformat(),
            }
            if protection_mark is not None
            else {}
        ),
        **({"payment": payment} if payment else {}),
        "price_observed_at": (
            held_row.valuation_at if protection_mark is not None else quote.observed_at
        ).isoformat(),
        "notional": str(notional),
        "reserved": str(reserved),
        "margin": str(required_margin),
        "risk_price": str(price),
        "quote_amount": str(quote_amount),
        "quote_currency": spec.currency,
        "allocated_gross": str(allocated),
        "projected_gross": str(gross),
        "projected_net": str(net),
        "currency_quotes": [q.model_dump(mode="json") for q in conversions.values()],
        "at": now.isoformat(),
    }


def check_limit_exit(request, broker, snapshot, limits, now):
    """明确只减仓的限价操作仅依赖原仓和同向在途占用，不依赖报价或跨资产估值。"""
    from decimal import Decimal

    from qrs.brokers.contracts import validate_order

    if (
        not request.reduce_only
        or request.order_type != "limit"
        or request.condition
        or request.arca_session
    ):
        raise ValueError("退出价格需要独立核验")
    spec = broker.symbol_spec(request.symbol)
    validate_order(request, spec, at=now)
    if (
        "limit" not in broker.capabilities().order_types
        or spec.currency != snapshot.currency
    ):
        raise ValueError("限价或计价币种未核实")
    positions, orders = broker.positions(), broker.open_orders()
    held = sum(
        (
            p.quantity
            for p in positions
            if p.symbol == request.symbol
            and (request.position_id is None or p.position_id == request.position_id)
        ),
        Decimal(0),
    )
    reserved = Decimal(0)
    qty = request.quantity
    replaced = False
    for order in orders:
        if order.request.symbol != request.symbol or order.request.side != request.side:
            continue
        if order.order_id == request.replaces_order_id:
            if not broker.capabilities().order_modification or replaced:
                raise ValueError("invalid_order_replacement")
            replaced = True
            qty -= order.filled_quantity
        else:
            reserved += order.request.quantity - order.filled_quantity
    if (
        (request.replaces_order_id and not replaced)
        or qty <= 0
        or (held > 0) != (request.side == "sell")
        or qty + reserved > abs(held)
    ):
        raise ValueError("invalid_reduce_only_position")
    amount = request.limit_price * qty * spec.contract_size
    cap = limits.quote_currency_order_caps.get(spec.currency)
    if (
        amount > Decimal(str(limits.max_order_notional))
        or (
            limits.max_order_equity_fraction
            and amount
            > snapshot.equity * Decimal(str(limits.max_order_equity_fraction))
        )
        or (
            limits.quote_currency_order_caps
            and (cap is None or amount > Decimal(str(cap)))
        )
    ):
        raise ValueError("max_order_notional")
    return dict(
        at=now.isoformat(),
        accepted=True,
        risk_price=str(request.limit_price),
        notional=str(amount),
        reserved_quantity=str(reserved),
        path="limit_exit",
    )
