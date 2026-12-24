"""用冻结的逐币资金事实重算历史可支付额。股票现金变动只取原生撮合，兑换与费用只取有凭证的两腿。"""

from datetime import date
from decimal import Decimal

from pydantic import AwareDatetime, Field

from qrs.brokers.contracts import BrokerCurrencyQuote, BrokerModel, BrokerStatementEntry


class CurrencyPosting(BrokerModel):
    """确认可知时刻和交割日，交易日余额与可支付额分别演进。"""

    entry: BrokerStatementEntry
    known_at: AwareDatetime
    settles: date


class CurrencyFrame(BrokerModel):
    """第一帧声明已结算初值，后续只能追加已核实到账事实。"""

    opening: dict[str, Decimal] | None = None
    marks: tuple[BrokerCurrencyQuote, ...]
    postings: tuple[CurrencyPosting, ...] = ()
    stock_settlement: date
    observed_at: AwareDatetime
    evidence: str = Field(min_length=1)


class CurrencyReplay:
    """验证多币种资金守恒，禁止一笔交易兼作股票现金和换汇收益。"""

    def __init__(self, capital):
        """以首帧汇率核对期初，不允许把其他货币再次加到基币总资产。"""
        self.capital = Decimal(str(capital))
        self.balances = {}
        self.postings = {}
        self.daily = {}
        self.sales = []
        self.previous_stock = Decimal(0)
        self.last = None
        self.receipts = []

    def apply(self, at, frame, stock_cash):
        """股票净买款即刻占用，净卖款在给定结算日后才可用于支付。"""
        frame = CurrencyFrame.model_validate(frame)
        if (
            not 0 <= (at - frame.observed_at).total_seconds() <= 10
            or frame.stock_settlement < at.date()
            or self.last is not None
            and at <= self.last
        ):
            raise ValueError("invalid_currency_clock")
        marks = {"USD": Decimal(1)}
        for mark in frame.marks:
            if (
                mark.counter != "USD"
                or mark.base in marks
                or not 0 <= (frame.observed_at - mark.observed_at).total_seconds() <= 10
                or (at - mark.observed_at).total_seconds() > 10
            ):
                raise ValueError("invalid_currency_mark")
            marks[mark.base] = mark.bid
        if self.last is None:
            if (
                not frame.opening
                or frame.opening.keys() != marks.keys()
                or min(frame.opening.values()) < 0
            ):
                raise ValueError("invalid_opening")
            self.balances = frame.opening.copy()
            if sum(n * marks[c] for c, n in self.balances.items()) != self.capital:
                raise ValueError("currency_opening_mismatch")
        elif frame.opening is not None or marks.keys() != self.balances.keys():
            raise ValueError("currency_universe_changed")
        for posting in frame.postings:
            e = posting.entry
            if (
                not e.entry_id
                or not e.occurred_at <= posting.known_at <= frame.observed_at
                or posting.settles < e.occurred_at.date()
            ):
                raise ValueError("unverified_currency_posting")
            if e.entry_id in self.postings:
                if self.postings[e.entry_id] != posting:
                    raise ValueError("currency_identity_conflict")
                continue
            if e.kind == "conversion":
                base, sep, counter = (e.symbol or "").partition(".")
                if (
                    not sep
                    or base == counter
                    or counter != e.currency
                    or not e.quantity
                    or not e.price
                    or e.price <= 0
                    or e.quantity * e.price != -e.cash_amount
                    or e.commission is not None
                ):
                    raise ValueError("unverified_currency_legs")
                self.balances[base] += e.quantity
            elif e.kind == "fee":
                if (
                    e.commission is None
                    or -e.commission != e.cash_amount
                    or not e.linked_entry_id
                    or e.linked_entry_id not in self.postings
                    or self.postings[e.linked_entry_id].entry.kind != "conversion"
                    or any(
                        p.entry.linked_entry_id == e.linked_entry_id
                        for p in self.postings.values()
                    )
                ):
                    raise ValueError("unverified_currency_fee")
            elif e.kind != "interest":
                raise ValueError("unsupported_currency_posting")
            self.balances[e.currency] += e.cash_amount
            self.postings[e.entry_id] = posting
        actual = self.balances.copy()
        stock = Decimal(str(stock_cash)) - self.capital
        actual["USD"] += stock
        if stock > self.previous_stock:
            self.sales.append((frame.stock_settlement, stock - self.previous_stock))
        self.previous_stock = stock
        available = actual.copy()
        for posting in self.postings.values():
            e = posting.entry
            if posting.settles > at.date() and e.kind == "conversion":
                if e.quantity > 0:
                    available[e.symbol[:3]] -= e.quantity
                else:
                    available[e.currency] -= e.cash_amount
        available["USD"] -= sum(n for day, n in self.sales if day > at.date())
        if min(available.values()) < 0:
            raise ValueError("currency_overdraft")
        offset = (
            sum(self.balances[c] * rate for c, rate in marks.items()) - self.capital
        )
        self.daily[at.date()] = offset
        self.last = at
        for c, n in actual.items():
            self.receipts.append(
                dict(
                    at=at.isoformat(),
                    currency=c,
                    balance=str(n),
                    available=str(available[c]),
                    rate=str(marks[c]),
                    evidence=frame.evidence,
                )
            )
        return actual, available, offset

    def adjust(self, daily):
        """按日末汇率调整原生净损益并核对费用完整性。"""
        fees = {
            v.entry.linked_entry_id
            for v in self.postings.values()
            if v.entry.kind == "fee"
        }
        if any(
            k not in fees
            for k, v in self.postings.items()
            if v.entry.kind == "conversion"
        ):
            raise ValueError("currency_fee_pending")
        last = Decimal(0)
        deltas = []
        for day in daily.index:
            value = self.daily[day]
            deltas.append(float(value - last))
            last = value
        daily["currency_pnl"] = deltas
        for col in ("total_pnl", "net_pnl"):
            daily[col] += daily["currency_pnl"]
        return float(last)
