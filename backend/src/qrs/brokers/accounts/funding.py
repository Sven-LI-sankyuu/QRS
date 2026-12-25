"""按支付币种核实可支付金额和备付缺口。只处理资金事实与计划，不调券商、不发出交易指令。"""

from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from qrs.brokers.contracts import BrokerCurrencyQuote


class CurrencyFunds(BaseModel):
    """账户现金和支付日可用额的共同凭据。已净扣的占用必须有独立身份。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    currency: str = Field(pattern=r"^(?:[A-Z]{3}|USDT)$")
    balance: Decimal
    settled: Decimal | None
    basis: Literal["settled", "balance"] = "settled"
    observed_at: AwareDatetime
    payment_day: date
    source: str = Field(min_length=1)
    covered_debits: dict[str, Decimal] = Field(default_factory=dict)
    receivables: dict[str, tuple[date, Decimal]] = Field(default_factory=dict)
    payables: dict[str, tuple[date, Decimal]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def disjoint(self):
        """所有流水身份互斥，避免把已结算与在途金额重复计入。"""
        if self.basis == "settled" and self.settled is None:
            raise ValueError("settled_currency_missing")
        if self.basis == "balance" and (self.settled is not None or self.receivables):
            raise ValueError("balance_only_excludes_settlement")
        ids = list(self.covered_debits) + list(self.receivables) + list(self.payables)
        if (
            len(set(ids)) != len(ids)
            or any(not k for k in ids)
            or any(v < 0 for v in self.covered_debits.values())
            or any(
                n <= 0 for _, n in [*self.receivables.values(), *self.payables.values()]
            )
        ):
            raise ValueError("invalid_currency_commitments")
        return self

    def available(
        self, now: datetime, *, max_age: float, reservations: dict[str, Decimal]
    ):
        """以可证实余额和实际余额的较小者为限，不预支待成交或交割日晚于支付日的款项。"""
        if (
            not 0 <= (now - self.observed_at).total_seconds() <= max_age
            or self.payment_day < now.date()
        ):
            raise ValueError("currency_evidence_expired")
        if any(n < 0 or not key for key, n in reservations.items()):
            raise ValueError("invalid_cash_reservation")
        credits = sum(
            (v for day, v in self.receivables.values() if day <= self.payment_day),
            Decimal(0),
        )
        debits = sum((v for _, v in self.payables.values()), Decimal(0))
        remaining = Decimal(0)
        for key, amount in reservations.items():
            if key in self.receivables:
                raise ValueError("conflicting_cash_identity")
            included = self.covered_debits.get(
                key, self.payables.get(key, (None, Decimal(0)))[1]
            )
            remaining += max(Decimal(0), amount - included)
        cap = (
            self.balance
            if self.settled is None
            else min(self.balance, self.settled + credits)
        )
        return cap - debits - remaining


def currency_need(available: Decimal, required: Decimal):
    """保留负余额和完整缺口，禁用按剩余现金缩量。"""
    if not available.is_finite() or not required.is_finite() or required < 0:
        raise ValueError("invalid_payment")
    return max(Decimal(0), required - available)


def payment_plan(
    *,
    target: CurrencyFunds,
    source: CurrencyFunds | None,
    now: datetime,
    demand: dict[str, Decimal],
    reserved: dict[str, Decimal],
    source_reserved: dict[str, Decimal],
    keep: Decimal,
    account: Literal["Margin", "Cash", "unknown"],
    auto_eligible: bool,
    conversion: Literal["none", "broker_auto", "prefund"],
    quote: BrokerCurrencyQuote | None,
    expires_at: datetime | None,
    pending_releases: tuple[str, ...],
    settlement_day: date | None,
    fee: Decimal,
    cap: Decimal,
    tick: Decimal,
    max_age: float = 10,
):
    """同一支付日净额只选一条路径。返回只读测算，不推导外汇权限。"""
    if (
        (
            conversion != "none"
            and (
                expires_at is None
                or target.basis != "settled"
                or (source is not None and source.basis != "settled")
            )
        )
        or not demand
        or any(v <= 0 or not k for k, v in demand.items())
        or set(demand) & set(reserved)
        or len(set(pending_releases)) != len(pending_releases)
        or any(not key for key in pending_releases)
        or not all(v.is_finite() for v in (*demand.values(), keep, fee, cap, tick))
        or min(keep, fee, cap) < 0
        or tick <= 0
    ):
        raise ValueError("invalid_funding_target")
    free = target.available(now, max_age=max_age, reservations=reserved)
    total = sum(demand.values(), Decimal(0))
    gap = currency_need(free, total)
    result = dict(
        currency=target.currency,
        payment_day=target.payment_day.isoformat(),
        required=str(total),
        available=str(free),
        deficit=str(gap),
        confirmed=False,
        evidence=target.source,
        observed_at=target.observed_at.isoformat(),
    )
    if expires_at is not None and expires_at <= now:
        return dict(**result, path="blocked", reason="intent_expired")
    if set(demand) & (
        target.covered_debits.keys()
        | target.payables.keys()
        | target.receivables.keys()
    ):
        return dict(**result, path="blocked", reason="duplicate_commitment")
    if not gap:
        return dict(result, path="direct", confirmed=True)
    if pending_releases:
        return dict(**result, path="await_release", pending=list(pending_releases))
    if conversion == "none":
        return dict(**result, path="blocked", reason="insufficient_currency_cash")
    if account == "Margin" and conversion == "prefund":
        path = "prefund"
    elif account == "Cash" and conversion == "broker_auto" and auto_eligible is True:
        path = "broker_auto"
    else:
        return dict(**result, path="blocked", reason="capability_unverified")
    if not source or quote is None:
        return dict(**result, path="blocked", reason="rate_unverified")
    fx = BrokerCurrencyQuote.model_validate(quote)
    if (fx.base, fx.counter) != (target.currency, source.currency) or not 0 <= (
        now - fx.observed_at
    ).total_seconds() <= max_age:
        return dict(**result, path="blocked", reason="rate_unverified")
    if (
        settlement_day is None
        or not now.date() <= settlement_day <= target.payment_day
        or source.payment_day != settlement_day
    ):
        return dict(**result, path="blocked", reason="settlement_mismatch")
    needed = (gap / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    debit = needed * fx.ask + fee
    if (
        needed > cap
        or source.available(now, max_age=max_age, reservations=source_reserved) - keep
        < debit
    ):
        return dict(**result, path="blocked", reason="source_or_cap_insufficient")
    return dict(
        **result,
        path=path,
        source_currency=source.currency,
        source_required=str(debit),
        amount=str(needed),
        rate=str(fx.ask),
        pair=fx.symbol,
        rate_at=fx.observed_at.isoformat(),
        fee=str(fee),
        settlement_day=settlement_day.isoformat(),
    )


def latest_preparation(payment_day: date, sessions: dict[date, date], now: date):
    """按已核实的双币共同营业日及对应交割日倒推，缺少可行时段时阻断。"""
    if any(day > settle for day, settle in sessions.items()):
        raise ValueError("invalid_settlement_calendar")
    return max(
        (
            day
            for day, settle in sessions.items()
            if now <= day <= settle <= payment_day
        ),
        default=None,
    )


class PaymentDenied(ValueError):
    """把完整的未通过测算交给调用者，拒绝时没有券商提交身份。"""

    def __init__(self, reason, plan):
        """保留机器可读原因和当时可核的缺口。"""
        super().__init__(reason)
        self.plan = plan


def cash_payment(
    *,
    balances,
    settled,
    currency,
    require_settled,
    reservations,
    demand,
    observed_at,
    now,
    expires_at,
    pending_releases=(),
    max_age=10,
    evidence="account_snapshot",
):
    """用已读到的原币余额测算即时支付。只接受原币，不预支卖单或调用外汇接口。"""
    if balances is None or currency not in balances:
        raise ValueError("currency_balance_missing")
    if require_settled and (settled is None or currency not in settled):
        raise ValueError("settled_currency_missing")
    target = CurrencyFunds(
        currency=currency,
        balance=balances[currency],
        settled=settled[currency] if require_settled else None,
        basis="settled" if require_settled else "balance",
        observed_at=observed_at,
        payment_day=now.date(),
        source=evidence,
    )
    plan = payment_plan(
        target=target,
        now=now,
        demand=demand,
        reserved=reservations,
        pending_releases=pending_releases,
        expires_at=expires_at,
        max_age=max_age,
        conversion="none",
        source=None,
        source_reserved={},
        keep=Decimal(0),
        account="unknown",
        auto_eligible=False,
        quote=None,
        settlement_day=None,
        fee=Decimal(0),
        cap=Decimal(0),
        tick=Decimal(1),
    )
    return dict(
        plan,
        source="settled_cash" if require_settled else "currency_cash",
        balance=str(target.balance),
        settled=str(target.settled) if target.settled is not None else None,
        reserved=str(sum(reservations.values(), Decimal(0))),
        reservations={key: str(v) for key, v in reservations.items()},
    )


def pending_cost(reservations, order, price, size, buffer):
    """以未成交余量和保守单价记一次占用，不把卖单收入计入。"""
    if order.request.side != "buy":
        return
    remain = order.request.quantity - order.filled_quantity
    key = order.request.client_order_id
    if remain < 0 or key in reservations or price <= 0 or size <= 0 or buffer < 0:
        raise ValueError("invalid_pending_cost")
    if remain:
        reservations[key] = remain * price * size + buffer


def preparation_status(session, *, window: str, source: str, target: str):
    """同账户、同支付窗口和方向使用稳定身份。成交、撤单和未知结果均须核销后再做新计划。"""
    import hashlib
    import re

    if (
        not window
        or source == target
        or not all(re.fullmatch("[A-Z]{3}", c) for c in (source, target))
    ):
        raise ValueError("invalid_preparation_window")
    identity = hashlib.sha256(
        f"cash-preparation:{window}:{source}:{target}".encode()
    ).hexdigest()[:40]
    phase = session.submission_phase(identity)
    if phase == "not_submitted":
        return identity, "no_prior_submission"
    if phase == "unknown":
        return identity, "unknown_requires_reconciliation"
    if phase != "recorded":
        raise ValueError("invalid_preparation_phase")
    prior = session.recorded_submission(identity)
    if (
        not prior
        or prior.request.client_order_id != identity
        or prior.request.symbol != target + "." + source
        or prior.request.side != "buy"
    ):
        raise ValueError("preparation_identity_conflict")
    return identity, "reconcile_" + prior.state
