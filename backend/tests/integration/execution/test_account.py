"""公开账户反例。订单终态、逐笔、费用和明确用户否决分别独立注入。"""

import os
import runpy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from qrs.execution.account import Account, Denied
from qrs.execution.contracts import (
    AccountFee,
    Context,
    EntryCondition,
    Fee,
    Fill,
    OrderIntent,
    Quote,
    Report,
    Scope,
    Snapshot,
)
from qrs.execution.journal import Journal

T = datetime(2025, 1, 6, 15, tzinfo=UTC)
IDENTITY = "e" * 20


def scope(**changes):
    """固定两只合成股票及可手算预算。"""
    params = dict(
        broker="paper_sim",
        environment="paper",
        account=IDENTITY,
        strategy="alpha",
        symbols=["XYZ", "ABC"],
        start=T,
        stop_entry=T + timedelta(hours=1),
        exit_only=T + timedelta(hours=2),
        end=T + timedelta(hours=3),
        session="simulation",
        max_order=1000,
        max_fraction=".1",
        daily_buy=1000,
        max_shares=10,
        max_working=8,
        max_age=10,
        fee_reserve=1,
        protection="required",
        protect_seconds=45,
    )
    return Scope(**(params | changes))


class Wire:
    """可在传输前改变外部事实。这里的内存写出与回执只证明账户行为。"""

    identity = ("paper_sim", "paper", IDENTITY)
    capabilities = {
        "per_fill",
        "gtc_stop",
        "same_ticket",
        "lookup",
        "limit",
        "cancel",
        "fills",
    }

    def __init__(self):
        """分账户记录动作。"""
        self.sent = []
        self.now = T
        self.intercept = None

    def clock(self):
        """返回注入时钟。"""
        return self.now

    def write(self, c, before, after):
        """实际记录前回查权限。"""
        if self.intercept:
            self.intercept()
        before()
        self.sent.append(c)
        after()


def snapshot(**changes):
    """固定美元现金账户。"""
    return Snapshot(
        **(
            dict(
                account=IDENTITY,
                at=T,
                cash=10000,
                equity=10000,
                positions={},
                open_tickets=[],
                currency="USD",
            )
            | changes
        )
    )


def top(at=T, symbol="XYZ"):
    """买入按对手价，止损未穿价。"""
    return Quote(symbol=symbol, bid=99, ask=100, bid_at=at, ask_at=at)


def event(a, *facts, at=None):
    """一个原始回调批次提交一次。"""
    if at:
        a.transport.now = at
    a.mark()
    for f in facts:
        a.receive(f)
    a.flush()


def permit(a, **kwargs):
    """显式控制不从检查结果推导放行。"""
    a.control(reason="test", operator="operator", expected=a.epoch, **kwargs)


def opened(path=None, **changes):
    """从空库显式建立样本。"""
    wire = Wire()
    a = Account(Journal(path, create=True), wire.clock, wire)
    a.prepare(scope(**changes), "r1")
    a.claim(snapshot())
    permit(a, mode="ACTIVE", paused=False)
    event(a, top(), top(symbol="ABC"))
    return a


def test_account_fee_activity_precedes_cash_sync(tmp_path):
    """前一交易日的费用先于余额可见。重启后须再次对账并独立授权。"""
    from qrs.execution.audit import review

    path = tmp_path / "account.journal"
    wire = Wire()
    a = Account(Journal(path, create=True), wire.clock, wire)
    a.prepare(scope(), "r1")
    a.claim(snapshot(account_fees={}))
    permit(a, mode="ACTIVE", paused=False)
    charges = {
        name: AccountFee(
            category=name,
            business_day=(T - timedelta(days=3)).date(),
            at=T - timedelta(hours=6),
            amount=amount,
            currency="USD",
        )
        for name, amount in (("REG", ".15"), ("CAT", ".01"))
    }
    early = snapshot(account_fees=charges)
    assert not a.reconcile(early)
    epoch = a.epoch
    assert not a.reconcile(early) and a.epoch == epoch
    assert a.mode == "HALTED" and not a.trusted
    assert a.account_fees == {} and a.cash == 10000
    with pytest.raises(Denied, match="核清"):
        permit(a, mode="ACTIVE")
    a.commit()
    a.store.close()

    b = Account(Journal(path), wire.clock, wire)
    b.prepare(scope(), "r1")
    assert not b.trusted and b.epoch == epoch and b.account_fees == {}
    assert not b.reconcile(snapshot(cash="9999.85", account_fees=charges))
    paid = snapshot(cash="9999.84", account_fees=charges)
    assert b.reconcile(paid) and b.reconcile(paid)
    assert b.mode == "HALTED" and b.epoch == epoch and b.trusted
    assert b.cash == Decimal("9999.84") and b.account_fees == charges
    assert not b.fees and not b.feedback["alpha"].items
    permit(b, mode="ACTIVE")
    b.store.close()
    assert review(path)["account_fees"] == charges


def test_account_fees_survive_midnight_and_restart(tmp_path):
    """原余额已包含旧扣费。昨日费用今天回读，按活动原件只扣一次。"""
    from qrs.execution.audit import review

    path = tmp_path / "account.journal"
    wire = Wire()
    old = AccountFee(
        category="REG",
        business_day=(T - timedelta(days=4)).date(),
        at=T,
        amount=".45",
        currency="USD",
    )
    late = old.model_copy(
        update={"amount": Decimal(".12"), "at": T + timedelta(seconds=1)}
    )
    a = Account(Journal(path, create=True), wire.clock, wire)
    a.prepare(scope(), "r1")
    a.claim(snapshot(account_fees={"old": old}))
    permit(a, mode="ACTIVE", paused=False)
    assert a.cash == 10000 and not a.fees
    known = {"old": old, "late": late}
    paid = snapshot(at=T + timedelta(seconds=2), account_fees=known, cash="9999.88")
    assert a.reconcile(paid)
    assert a.reconcile(paid)
    a.commit()
    assert a.mode == "ACTIVE" and a.cash == Decimal("9999.88")
    assert a.budget()["spent"] == 0 and a.budget()["free"] == a.cash
    assert not a.fees and not a.feedback["alpha"].items
    a.store.close()
    recovered = Account(Journal(path), wire.clock, wire)
    recovered.prepare(scope(), "r1")
    assert recovered.account_fees == known and recovered.cash == Decimal("9999.88")
    assert recovered.reconcile(paid)
    for bad in (None, {}, {"late": late}, {"old": late, "late": late}):
        assert not recovered.reconcile(snapshot(account_fees=bad, cash="9999.88"))
        assert recovered.mode == "HALTED" and not recovered.trusted
        assert recovered.account_fees == known
    updated = {**known, "next": late}
    assert not recovered.reconcile(snapshot(account_fees=updated, cash="9999.77"))
    assert recovered.cash == Decimal("9999.88")
    assert recovered.reconcile(snapshot(account_fees=updated, cash="9999.76"))
    assert recovered.mode == "HALTED" and recovered.cash == Decimal("9999.76")
    recovered.commit()
    recovered.store.close()
    result = review(path)
    assert result["account_fees"] == {"late": late, "next": late}
    assert result["snapshot"]["fees"] == 0 and result["snapshot"][
        "broker_cash"
    ] == Decimal("9999.76")


@pytest.mark.parametrize("sell", [False, True])
@pytest.mark.parametrize(
    "change", ["valid", "low", "trigger", "before", "end", "mode", "rollback"]
)
def test_entry_last_quote(sell, change):
    """释放底仓和真正买入在同一条件下逐笔检查，写前变动使两者都失效。"""
    from qrs.execution.facts import Adoption

    wire = Wire()
    a = Account(Journal(), wire.clock, wire)
    a.prepare(scope(base_symbols=("ABC",)), "r1")
    a.claim(
        snapshot(positions={"ABC": 3}),
        (Adoption(owner="alpha", quantity=3, role="base", symbol="ABC"),),
    )
    permit(a, mode="ACTIVE", paused=False)
    event(a, top(), top(symbol="ABC"))
    end = T + timedelta(seconds=5)
    condition = EntryCondition(
        identity="fixture",
        symbol="XYZ",
        eligible_at=T,
        expires_at=end,
        minimum_ask=100,
        protective_stop=95,
    )
    order = OrderIntent(
        client_order_id="req",
        symbol="ABC" if sell else "XYZ",
        quantity=1,
        side="sell" if sell else "buy",
        limit_price=99 if sell else 100,
        effective_at=T,
        expires_at=end,
        protect_at=None if sell else 95,
        condition=condition,
    )
    with pytest.raises(ValueError, match="委托与筹资"):
        OrderIntent.model_validate(
            dict(order.model_dump(), expires_at=end + timedelta(microseconds=1))
        )
    assert a.propose(order, epoch=a.epoch, release=a.release) is None

    def intercept():
        """已提交写前证据，随后在原始连接仍可否决的位置改动一个条件。"""
        if change == "mode":
            permit(a, mode="REDUCE_ONLY")
        elif change == "end":
            wire.now = end
        elif change == "rollback":
            wire.now = T - timedelta(microseconds=1)
        elif change != "valid":
            update = {
                "low": {"bid": 95},
                "trigger": {"ask": 99},
                "before": {"bid_at": T - timedelta(microseconds=1)},
            }[change]
            a.quotes["XYZ"] = top().model_copy(update=update)

    wire.intercept = intercept
    a.flush()
    if change == "valid":
        (c,) = wire.sent
        assert c.symbol == order.symbol and c.condition == condition
        wire.intercept = None
        event(a, status(c), at=end)
        assert len(wire.sent) == 2 and wire.sent[-1].op == "cancel"
    else:
        assert not wire.sent and not a.unsettled and a.net() == {"ABC": 3}
        assert a.feedback["alpha"].items[-1].state == "rejected"


@pytest.mark.parametrize("defect", ["other", "early", "empty", "naive", "missing"])
def test_base_purchase_permission(defect):
    """专用窗口只覆盖明确的一只底仓，从停开后至只退出前。"""
    window = dict(symbol="ABC", start=T + timedelta(minutes=110))
    if defect == "other":
        window["symbol"] = "XYZ"
    elif defect == "early":
        window["start"] = T + timedelta(minutes=59)
    elif defect == "empty":
        window["start"] = T + timedelta(hours=2)
    elif defect == "naive":
        window["start"] = window["start"].replace(tzinfo=None)
    else:
        window.pop("symbol")
    with pytest.raises(ValueError):
        scope(base_symbols=("ABC",), base_buy=window)


@pytest.mark.parametrize(
    "case",
    [
        "approved",
        "absent",
        "early",
        "other",
        "manual",
        "stock",
        "late",
        "old",
        "overrun",
        "wire",
        "reduce",
        "halt",
        "pause",
        "veto",
        "quota",
        "expired_price",
    ],
)
@pytest.mark.parametrize("reserve_only", [False, True])
def test_base_buy_window(case, tmp_path, reserve_only):
    """只有底仓时仍需专用窗口，不能额外买入普通证券。两种发布共用写前限制。"""
    start = T + timedelta(minutes=110)
    window = None if case == "absent" else dict(symbol="ABC", start=start)
    base = ("ABC", "DEF")
    if reserve_only and window is None:
        with pytest.raises(ValueError, match="底仓"):
            scope(symbols=base, base_symbols=base)
        return
    path = tmp_path / "base.journal"
    a = opened(
        path,
        symbols=base if reserve_only else ("XYZ", *base),
        base_symbols=base,
        base_buy=window,
        daily_buy=90 if case == "quota" else 1000,
    )
    try:
        end = a.scope.exit_only
        at = dict(
            early=start - timedelta(seconds=1),
            late=end,
            wire=end - timedelta(seconds=1),
        ).get(case, start)
        a.transport.now = at
        a.mark()
        assert a.reconcile(snapshot(at=at))
        symbol = dict(other="DEF", stock="XYZ").get(case, "ABC")
        event(a, top(T if case == "expired_price" else at, symbol))
        if case == "reduce":
            permit(a, mode="REDUCE_ONLY")
        elif case == "halt":
            permit(a, mode="HALTED")
        elif case == "pause":
            permit(a, paused=True)
        elif case == "veto":
            permit(a, all_stopped=True)
        if case == "wire":
            a.before_write = lambda: setattr(a.transport, "now", end)
        intent = OrderIntent(
            client_order_id="base",
            symbol=symbol,
            side="buy",
            quantity=1,
            limit_price=100,
            effective_at=at - timedelta(seconds=1) if case == "old" else at,
            expires_at=end + timedelta(seconds=1)
            if case in {"overrun", "late"}
            else end,
            protect_at=95 if case in {"manual", "stock"} else None,
        )
        error = a.propose(
            intent,
            epoch=a.epoch,
            release=a.release,
            **(
                dict(manual_owner="manual", operator="desk") if case == "manual" else {}
            ),
        )
        a.flush()
        assert bool(error) == (case not in {"approved", "wire"})
        assert len(a.writes) == len(a.transport.sent) == int(case == "approved")
        if case == "approved":
            (buy,) = a.transport.sent
            event(a, status(buy, "filled", 1, at=at), fill(buy, at=at))
            assert a.net() == {"ABC": 1} and a.positions["alpha", "ABC"].role == "base"
            assert a.budget()["spent"] == 100 and not a.gaps and not a.unsettled
        else:
            assert not a.net() and not a.unsettled and not a.budget()["spent"]
    finally:
        a.store.close()


def test_base_ownership_and_protection():
    """只有指定策略可以调拨名下底仓。受保证券、人工加仓仍逐笔核验保护。"""
    from qrs.execution.facts import Adoption

    s = scope(base_symbols=("ABC",))
    cash = snapshot(positions={"ABC": 2}, position_values={"ABC": 198}, settled=9000)
    for wrong in (
        dict(symbol="ABC", role="strategy", protect_at=95),
        dict(symbol="XYZ", role="strategy"),
        dict(symbol="XYZ", role="base"),
        dict(symbol="ABC", role="manual"),
    ):
        wire = Wire()
        b = Account(Journal(), wire.clock, wire)
        b.prepare(s, "sample")
        with pytest.raises(Denied, match="策略原仓"):
            b.claim(cash, (Adoption(owner="alpha", quantity=2, **wrong),))
        assert not wire.sent and not b.snapshot
    wire = Wire()
    a = Account(Journal(), wire.clock, wire)
    a.prepare(s, "sample")
    a.claim(cash, (Adoption(owner="alpha", symbol="ABC", role="base", quantity=2),))
    event(a, top(symbol="ABC"), top())
    assert not wire.sent and not a.gaps
    permit(a, mode="ACTIVE", paused=False)
    portfolio = a.portfolio()
    assert portfolio.managed == {"ABC": 2} and portfolio.position_values == {"ABC": 198}
    assert portfolio.snapshot_at == T and portfolio.settled == 9000

    def reserve(ref, symbol, desk=False):
        """同一未附带止损的买入请求单独核实身份和冻结范围。"""
        action = OrderIntent(
            client_order_id=ref,
            symbol=symbol,
            side="buy",
            quantity=1,
            limit_price=100,
            effective_at=T,
            expires_at=T + timedelta(seconds=30),
        )
        reason = a.propose(
            action,
            epoch=a.epoch,
            release=a.release,
            **(dict(manual_owner="manual", operator="desk") if desk else {}),
        )
        a.flush()
        return reason

    assert reserve("unprotected", "XYZ")
    assert reserve("extra", "ABC", True)
    assert not wire.sent
    assert not reserve("top-up", "ABC")
    (order,) = wire.sent
    assert order.owner == "alpha" and not order.protect_at
    event(a, status(order, "filled", 1), fill(order))
    assert len(wire.sent) == 1 and not a.gaps and a.net() == {"ABC": 3}
    assert a.portfolio().position_values is None
    permit(a, mode="REDUCE_ONLY")
    assert reserve("again", "ABC")
    assert not ask(a, "release", qty=-1, symbol="ABC")
    assert len(wire.sent) == 2 and wire.sent[-1].side == "sell"


def ask(a, ref="buy1", qty=2, symbol="XYZ", manual=False, flush=True, ttl=30):
    """向账户申请独立动作，正数买入负数卖出。"""
    intent = OrderIntent(
        client_order_id=ref,
        symbol=symbol,
        side="buy" if qty > 0 else "sell",
        quantity=abs(qty),
        limit_price=100 if qty > 0 else 99,
        effective_at=a.at,
        expires_at=a.at + timedelta(seconds=ttl),
        protect_at=95 if qty > 0 and a.scope.protection == "required" else None,
    )
    error = a.propose(
        intent,
        epoch=a.epoch,
        release=a.release,
        **(
            dict(manual_owner="manual" if qty > 0 else "alpha", operator="desk")
            if manual
            else {}
        ),
    )
    if flush:
        a.flush()
    return error


def status(c, state="working", filled=0, at=T):
    """回读相同原票和实际条款。"""
    return Report(
        ref=c.ref,
        ticket="T" + c.ref,
        symbol=c.symbol,
        side=c.side,
        kind=c.kind,
        price=c.price,
        quantity=c.quantity,
        filled=filled,
        state=state,
        at=at,
        tif=c.tif,
    )


def fill(c, n=1, qty=1, at=T):
    """逐笔身份与票号独立。"""
    return Fill(
        entry_id=f"{c.ref}.{n}",
        ref=c.ref,
        ticket="T" + c.ref,
        symbol=c.symbol,
        price=c.price,
        quantity=qty if c.side == "buy" else -qty,
        at=at,
    )


@pytest.mark.parametrize("disputed", ["order", "fill"])
def test_quantity_review_survives_restart(tmp_path, disputed):
    """原单冲突可由后续完整回读排除。逐笔有争议时，旧净额和重启均不能恢复卖出。"""
    from qrs.execution.query import view

    path = tmp_path / "account.journal"
    a = opened(path)
    assert not ask(a, qty=1)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 1))
    if disputed == "fill":
        a.mismatch("unexpected_fill", {}, fill_symbol="XYZ")
    a.mismatch("unexpected_order", {}, order_symbol="XYZ")
    event(a, fill(buy))
    assert a.positions["alpha", "XYZ"].gap_qty == 1 and len(a.transport.sent) == 1
    a.store.close()
    b = Account(Journal(path), a.clock, a.transport)
    b.prepare(a.scope, "r1")
    event(b, top())
    assert (
        view(b)["quantity_review"] == {"XYZ": disputed} and len(b.transport.sent) == 1
    )
    assert not b.reconcile(
        snapshot(cash=9900, positions={"XYZ": 1}, open_tickets=["other"])
    )
    event(b)
    assert len(b.transport.sent) == 1 and view(b)["quantity_review"] == {
        "XYZ": disputed
    }
    assert b.reconcile(snapshot(cash=9900, positions={"XYZ": 1})) == (
        disputed == "order"
    )
    event(b)
    assert b.mode == "HALTED"
    if disputed == "order":
        assert not b.quantity_review
        _, stop = b.transport.sent
        assert (stop.kind, stop.quantity) == ("stop", 1)
    else:
        assert b.waiting["alpha", "XYZ"] == "quantity_unverified"
        assert ask(b, "manual", qty=-1, manual=True, ttl=15) == "quantity_unverified"
        assert len(b.transport.sent) == 1
    b.store.close()
    c = Account(Journal(path), a.clock, a.transport)
    assert c.quantity_review == b.quantity_review and c.trusted == b.trusted
    c.store.close()


def test_settlement_invalidated_on_fill_and_fee():
    """只收到逐笔或费用时旧结算读数失效。保护仍按收到的逐笔成交量确认。"""
    a = opened()
    assert a.reconcile(snapshot(settled=850))
    assert a.portfolio().settled == 850
    assert not ask(a, qty=1)
    (buy,) = a.transport.sent
    original = fill(buy)
    event(a, status(buy, "filled", 1), original)
    _, stop = a.transport.sent
    assert stop.kind == "stop" and stop.quantity == 1
    assert a.portfolio().settled is None
    event(a, status(stop))
    known = dict(positions={"XYZ": 1}, open_tickets=["T" + stop.ref])
    assert a.reconcile(snapshot(**known, cash=9900, settled=750))
    assert a.portfolio().settled == 750
    fee = Fee(entry_id=original.entry_id, amount=".01", currency="USD", at=T)
    event(a, fee)
    assert a.portfolio().settled is None
    assert a.reconcile(snapshot(**known, cash="9899.99", settled="749.99"))
    event(a, fee, original)
    assert a.portfolio().settled == Decimal("749.99")
    assert a.amounts("alpha", "XYZ") == (1, 1)


@pytest.mark.parametrize("manual", [False, True])
def test_only_settled_with_pending_and_fees(manual):
    """自动和人工买单同受已结算授权限制。买单与费用预留只扣一次。"""
    a = opened(require_settled=True)
    assert "已结算" in ask(a, "missing", qty=1, manual=manual)
    assert a.reconcile(snapshot(settled="100.99"))
    assert "已结算" in ask(a, "fee", qty=1, manual=manual)
    assert not a.transport.sent
    assert a.reconcile(snapshot(settled=201))
    assert not ask(a, "enough", qty=1, manual=manual)
    (buy,) = a.transport.sent
    event(a, status(buy))
    assert "已结算" in ask(a, "occupied", qty=1, symbol="ABC", manual=manual)
    assert a.transport.sent == [buy] and a.budget()["reserved"] == 101


def test_fee_before_last_write_blocks_new_buy():
    """原单的费用在下一单写前到达。先核对新余额，未写出的原请求不得复活。"""
    a = opened(require_settled=True, protection="none", protect_seconds=None)
    assert a.reconcile(snapshot(settled=250))
    assert not ask(a, "first", qty=1)
    (buy,) = a.transport.sent
    f = fill(buy)
    event(a, status(buy, "filled", 1), f)
    assert a.reconcile(snapshot(positions={"XYZ": 1}, cash=9900, settled=102))
    fee = Fee(entry_id=f.entry_id, amount="1.01", currency="USD", at=T)
    a.transport.intercept = lambda: a.receive(fee)
    assert not ask(a, "racing", qty=1, symbol="ABC")
    a.transport.intercept = None
    assert a.transport.sent == [buy] and not a.unsettled and len(a.fees) == 1
    assert a.reconcile(snapshot(positions={"XYZ": 1}, cash="9898.99", settled="100.99"))
    assert ask(a, "after", qty=1, symbol="ABC")
    assert a.transport.sent == [buy]


def test_sale_settlement_survives_restart_and_midnight(tmp_path):
    """扣除两笔费用，卖出毛款跨美东午夜和重启仍不可用。下一交易日只释放一次。"""
    from qrs.execution.paper import PaperSim

    at = datetime(2025, 1, 7, 4, 59, tzinfo=UTC)
    journal = tmp_path / "paper.journal"
    model = (IDENTITY, Decimal("1000"), Decimal(".02"))
    events = []
    for ref, qty, price in (("buy", 2, 100), ("sell", -2, 102)):
        fact = Fill(
            entry_id=ref + ".1",
            ref=ref,
            ticket="T" + ref,
            symbol="XYZ",
            quantity=qty,
            price=price,
            at=at,
        )
        events.append(("fill", fact))
        events.append(
            ("fee", Fee(entry_id=fact.entry_id, amount=".04", currency="USD", at=at))
        )
    book = PaperSim(Journal(journal, create=True), *model)
    book.save(events, at)
    assert book.snapshot(at).cash == Decimal("1003.92")
    assert book.snapshot(at).settled == Decimal("799.92")
    book.store.close()

    restored = PaperSim(Journal(journal), *model)
    try:
        assert restored.snapshot(at + timedelta(minutes=2)).settled == Decimal("799.92")
        for days in (1, 2):
            snap = restored.snapshot(at + timedelta(days=days))
            assert (
                snap.settled == snap.cash == Decimal("1003.92") and not snap.positions
            )
        assert not restored.collect()
    finally:
        restored.store.close()


def test_late_account_debit_keeps_unpriced_fills():
    """持仓时收到上日汇总费，保留本日原票费用预留、已买金额和全部原始成交。"""
    wire = Wire()
    a = Account(Journal(), wire.clock, wire)
    a.prepare(scope(protection="none", protect_seconds=None), "r1")
    a.claim(snapshot(account_fees={}))
    permit(a, mode="ACTIVE", paused=False)
    event(a, top())
    assert not ask(a, qty=1)
    (buy,) = wire.sent
    original = fill(buy)
    event(a, status(buy, "filled", 1), original)
    charge = AccountFee(
        category="CAT",
        business_day=(T - timedelta(days=3)).date(),
        at=T,
        amount=".01",
        currency="USD",
    )
    known = dict(positions={"XYZ": 1}, account_fees={"bill": charge})
    assert a.reconcile(snapshot(**known, cash="9899.99"))
    assert a.feedback["alpha"].items[-1].entry_id == original.entry_id
    assert not a.fees and a.budget()["fee_hold"] == 1
    assert a.budget()["free"] == Decimal("9898.99") and a.budget()["spent"] == 100
    fee = Fee(entry_id=original.entry_id, amount=".11", currency="USD", at=T)
    event(a, original, fee, fee)
    assert a.reconcile(snapshot(**known, cash="9899.88"))
    assert a.budget()["fee_hold"] == 0 and a.budget()["free"] == Decimal("9899.88")
    assert len(a.fills) == len(a.fees) == len(a.account_fees) == 1
    assert a.budget()["spent"] == 100 and a.mode == "ACTIVE"


def test_fill_before_protection_report():
    """未收到原票确认时先收到止损成交，策略仍能区别人工减仓与原先约定的保护。"""
    a = opened()
    assert not ask(a, qty=1)
    buy = a.transport.sent[0]
    event(a, fill(buy))
    stop = a.transport.sent[1]
    assert stop.kind == "stop" and not a.orders[stop.ref].report
    with pytest.raises(ValueError):
        a.receive(fill(stop).model_copy(update={"order_source": "manual"}))
    event(a, fill(stop))
    entries = [x for x in a.feedback["alpha"].items if isinstance(x, Fill)]
    assert [x.order_source for x in entries] == ["strategy", "protection"]
    assert not a.net() and len(a.transport.sent) == 2
    assert all(x.order_source is None for x in a.fills.values())
    event(a, status(buy, "filled", 1), status(stop, "filled", 1))
    assert not a.unsettled and len(a.transport.sent) == 2


@pytest.mark.parametrize(
    "interruption", ["none", "refused", "halted", "revoked", "partial", "fixed"]
)
def test_stop_raise(interruption):
    """提价仅对已确认余仓同票进行。撤权、停单和协议拒绝均不把期望价格算作实际保护。"""
    from qrs.execution.account import Refused
    from qrs.execution.contracts import RaiseStop

    a = opened(allow_stop_raise=interruption != "fixed")
    assert not ask(a)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 2), fill(buy, qty=2))
    old = a.transport.sent[-1]
    event(a, status(old))
    lot = a.positions["alpha", "XYZ"]
    assert a.portfolio().stops["XYZ"].price == 95 and lot.stop == 95
    if interruption == "partial":
        event(a, status(old, filled=1), fill(old))

    def amend(name, price, quantity=2, ref=old.ref):
        """按策略收到的原票提出实际总量与请求价格，写前再次查用户限制。"""
        c = RaiseStop(
            client_order_id=name,
            symbol="XYZ",
            stop_ref=ref,
            quantity=quantity,
            price=price,
            effective_at=T,
            expires_at=T + timedelta(seconds=20),
        )
        reason = a.propose(c, epoch=a.epoch, release=a.release)
        a.flush()
        return reason

    assert amend("lower", 94)
    assert amend("wrong-quantity", 96, 1)
    assert amend("wrong-ref", 96, ref=buy.ref)
    assert amend("crossed", 99)
    assert len(a.writes) == 2 and lot.stop == 95
    if interruption == "fixed":
        assert amend("fixed", 96) and len(a.writes) == 2
        return
    permit(a, mode="REDUCE_ONLY")

    def intercept():
        """在已持久提交后的最后位置注入故障。"""
        if interruption == "halted":
            permit(a, mode="HALTED")
        elif interruption == "revoked":
            a.revoke(
                "alpha", "XYZ", "desk", "operator", expected=a.epoch, basis=lot.basis
            )
        elif interruption == "refused":
            raise Refused("venue")

    a.transport.intercept = intercept
    assert not amend("raise1", 96)
    a.transport.intercept = None
    if interruption in {"halted", "revoked", "refused"}:
        event(a)
        assert len(a.writes) == 2 and lot.stop == 95
        assert a.portfolio().stops["XYZ"].price == 95
        assert not a.orders[old.ref].pending
        rejected = a.feedback["alpha"].items[-1]
        assert rejected.ref == "raise1" and rejected.state == "rejected"
        return
    current = a.transport.sent[-1]
    assert current.ref == old.ref and current.ticket == "T" + old.ref
    assert current.op == "replace" and lot.stop == 95
    filled = 2 - lot.qty
    event(a, status(current, "pending", filled), status(old, filled=filled))
    assert not a.portfolio().stops and a.amounts("alpha", "XYZ") == (lot.qty, 0)
    assert amend("again", 97)
    event(a, status(current, filled=filled))
    event(
        a,
        status(old, filled=filled, at=T + timedelta(seconds=1)),
        at=T + timedelta(seconds=1),
    )
    assert a.portfolio().stops["XYZ"].price == lot.stop == 96
    assert a.amounts("alpha", "XYZ") == (lot.qty, lot.qty) and len(a.writes) == 3
    assert not amend("raise2", 97)
    assert a.transport.sent[-1].price == 97


def test_snapshot_missing_confirmed_stop(tmp_path):
    """新的整户查询缺原票时显示缺口。估值不符和故障前旧回报各自独立。"""
    path = tmp_path / "state.db"
    a = opened(path)
    assert not ask(a)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 2), fill(buy, qty=2))
    stop = a.transport.sent[-1]
    event(a, status(stop))
    start = T + timedelta(seconds=3)
    a.transport.now = start
    a.mark()
    known = dict(at=start, positions={"XYZ": 2}, open_tickets=["T" + stop.ref])
    assert not a.reconcile(snapshot(**known, cash=9799))
    assert a.amounts("alpha", "XYZ") == (2, 2)
    assert a.reconcile(snapshot(**known, cash=9800))
    assert not a.reconcile(snapshot(at=start, positions={"XYZ": 2}, cash=9800))
    a.flush()
    assert a.amounts("alpha", "XYZ") == (2, 0)
    assert a.positions["alpha", "XYZ"].gap_at == start
    a.store.close()
    b = Account(Journal(path), a.transport.clock, a.transport)
    try:
        b.prepare(a.scope, a.release)
        event(b, status(stop, at=T + timedelta(seconds=1)))
        assert b.amounts("alpha", "XYZ") == (2, 0)
        assert not b.reconcile(snapshot(**known, cash=9800))
        later = start + timedelta(seconds=1)
        event(b, status(stop, at=later), at=later)
        assert b.amounts("alpha", "XYZ") == (2, 2) and b.mode == "HALTED"
        assert b.positions["alpha", "XYZ"].gap_at is None
        assert len(b.feedback["alpha"].items) == len(a.feedback["alpha"].items)
        assert len(b.writes) == 2
    finally:
        b.store.close()


def test_terminal_before_fills_and_fees(tmp_path):
    """原票终态先到，重复回报跨重启保留归属及未消耗的额度。"""
    path = tmp_path / "state.db"
    a = opened(path)
    assert not ask(a)
    (buy,) = a.transport.sent
    end = status(buy, "filled", 2)
    event(a, end, end)
    assert a.unsettled == {"buy1"} and a.net() == {}
    assert a.budget()["reserved"] == 201
    a.store.close()
    b = Account(Journal(path), a.clock, a.transport)
    b.prepare(a.scope, "r1")
    f = fill(buy)
    event(b, top(), end, f, f)
    assert b.net() == {"XYZ": 1} and b.cash == 9900 and b.budget()["spent"] == 100
    assert b.amounts("alpha", "XYZ") == (1, 0)
    stop = b.transport.sent[-1]
    assert stop.kind == "stop" and stop.quantity == 1
    fee = Fee(entry_id=f.entry_id, amount=".11", currency="USD", at=T)
    event(b, status(stop), fee, fee, fill(buy, 2))
    change = b.transport.sent[-1]
    assert (
        change.op == "replace"
        and change.quantity == 2
        and change.ticket == "T" + stop.ref
    )
    assert b.cash == Decimal("9799.89") and b.budget()["spent"] == 200
    event(b, status(stop))
    assert b.amounts("alpha", "XYZ") == (2, 0)
    event(b, status(change))
    assert b.amounts("alpha", "XYZ") == (2, 2) and b.unsettled == {stop.ref}
    assert len([f for f in b.feedback["alpha"].items if isinstance(f, Fill)]) == 2


@pytest.mark.parametrize("mode", ["ACTIVE", "REDUCE_ONLY", "HALTED"])
def test_manual_partial_exit_during_protection(mode):
    """晚到成交与人工减仓交错。原保护确认缩量后只能卖一股。"""
    a = opened()
    assert not ask(a)
    (buy,) = a.transport.sent
    permit(a, mode=mode, paused=True)
    event(a, status(buy, "working", 1), fill(buy))
    stop = a.transport.sent[-1]
    event(a, status(buy, "filled", 2), fill(buy, 2))
    assert len(a.transport.sent) == 2
    event(a, status(stop))
    mod = a.transport.sent[-1]
    assert mod.op == "replace" and mod.quantity == 2
    assert not ask(a, "trim", -1, manual=True)
    assert len(a.transport.sent) == 3
    event(a, status(mod))
    shrink = a.transport.sent[-1]
    assert shrink.op == "replace" and shrink.quantity == 1
    assert a.amounts("alpha", "XYZ") == (2, 0)
    event(a, status(shrink))
    sell = a.transport.sent[-1]
    assert sell.ref == "trim" and a.amounts("alpha", "XYZ") == (2, 1)
    event(a, status(sell, "filled", 1), fill(sell))
    assert a.net() == {"XYZ": 1} and a.amounts("alpha", "XYZ") == (1, 1)
    assert a.mode == mode and a.paused


@pytest.mark.parametrize("op", ["grow", "trim", "cancel"])
def test_confirming_stop_at_final_gate(op):
    """写前新到原票待核依据时保留占用。核清同票后只继续原意图。"""
    a = opened(send_seconds=30)
    assert not ask(a)
    (buy,) = a.transport.sent
    qty = 1 if op == "grow" else 2
    event(a, status(buy, "working" if qty == 1 else "filled", qty), fill(buy, qty=qty))
    stop = a.transport.sent[-1]
    event(a, status(stop))

    def intercept():
        """已记下改量依据后，原票的条款进入待核。"""
        a.await_report(stop.ref, dict(reason="incomplete"), T, required="terms")

    a.transport.intercept = intercept
    if op == "grow":
        event(a, status(buy, "filled", 2), fill(buy, n=2))
    else:
        assert not ask(a, "trim", -1 if op == "trim" else -2, manual=True, ttl=15)
    a.transport.intercept = None
    assert a.transport.sent == [buy, stop] and len(a.writes) == 2
    assert a.orders[stop.ref].confirming and not a.orders[stop.ref].pending
    assert a.amounts("alpha", "XYZ") == (qty, 0)
    assert a.positions["alpha", "XYZ"].gap_at == T
    at = T + timedelta(seconds=1)
    event(a, status(stop, at=at), at=at)
    assert len(a.transport.sent) == 3
    change = a.transport.sent[-1]
    assert change.ref == stop.ref and change.ticket == "T" + stop.ref
    assert change.op == ("cancel" if op == "cancel" else "replace")
    assert change.quantity == (1 if op == "trim" else 2)
    assert change.expires_at <= at + timedelta(seconds=30)
    if op == "grow":
        assert change.expires_at == T + timedelta(seconds=30)


def test_mixed_snapshot_and_denial():
    """停单、混合快照与旧开仓期均不阻止必要保护。"""
    a = opened()
    ask(a)
    (buy,) = a.transport.sent
    a.mismatch("valuation", {"positions": 1, "valuation": 0})
    later = T + timedelta(hours=2)
    event(a, top(later), status(buy, "filled", 2), fill(buy, qty=2, at=later), at=later)
    stop = a.transport.sent[-1]
    assert a.mode == "HALTED" and stop.kind == "stop" and stop.quantity == 2
    event(a, status(stop))
    assert a.amounts("alpha", "XYZ") == (2, 2)
    assert ask(a, "other", 1, symbol="ABC")
    assert len(a.transport.sent) == 2


@pytest.mark.parametrize("reason", ["veto", "revoke", "no_price", "pending"])
def test_protection_blocks(reason):
    """明确禁写、撤权、缺价和结果未明逐一验证。"""
    a = opened()
    ask(a)
    (buy,) = a.transport.sent
    if reason == "veto":
        permit(a, all_stopped=True)
    if reason == "revoke":
        a.revoke("alpha", "XYZ", "withdraw", "desk", expected=a.epoch, basis=buy.ref)
    at = T + timedelta(seconds=11) if reason == "no_price" else T
    event(a, status(buy, "filled", 2), fill(buy, qty=2), at=at)
    event(a)
    assert (
        a.positions["alpha", "XYZ"].gap_qty == 2 and a.amounts("alpha", "XYZ")[1] == 0
    )
    assert len(a.transport.sent) == (2 if reason == "pending" else 1)
    if reason == "no_price":
        event(a, top(at))
        assert (
            a.transport.sent[-1].kind == "stop"
            and a.positions["alpha", "XYZ"].gap_at == at
        )


def test_final_gate_and_storage_failure(tmp_path, monkeypatch):
    """最终限流后停单与可靠提交失败都是零写出。"""
    a = opened()
    a.transport.intercept = lambda: permit(a, mode="HALTED")
    ask(a)
    assert not a.transport.sent and not a.unsettled
    b = opened(tmp_path / "blocked.journal")
    assert not ask(b, flush=False)

    def cannot_sync(fd):
        """只使本次调用的持久提交失败。"""
        assert fd == b.store.fd
        raise OSError("sync")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdatasync", cannot_sync)
        with pytest.raises(OSError, match="sync"):
            b.flush()
    assert b.store.failed and not b.transport.sent
    b.store.close()
    c = opened()
    c.transport.intercept = lambda: setattr(
        c.transport, "now", T + timedelta(seconds=11)
    )
    ask(c)
    assert not c.transport.sent


def test_missing_capability():
    """全成才激活的附带止损无法替代逐笔保护。"""
    w = Wire()
    w.capabilities = w.capabilities - {"per_fill"}
    a = Account(Journal(), w.clock, w)
    with pytest.raises(Denied, match="per_fill"):
        a.prepare(scope(), "v")
    assert not w.sent


def test_complete_liquidation_and_cancel_race():
    """一只股票有两份不同归属。保护先成交时丢弃该份卖单，其他归属仍独立清仓。"""
    from qrs.execution.contracts import Sale
    from qrs.execution.facts import Adoption

    wire = Wire()
    a = Account(Journal(), wire.clock, wire)
    a.prepare(scope(), "r")
    base = Adoption(owner="reserve", role="base", symbol="XYZ", quantity=2)
    alt = Adoption(owner="manual", role="manual", symbol="XYZ", quantity=3)
    lot = Adoption(
        owner="alpha", role="strategy", symbol="ABC", quantity=1, protect_at=94
    )
    a.claim(snapshot(positions={"XYZ": 5, "ABC": 1}), (base, alt, lot))
    event(a, top(), top(symbol="ABC"))
    (stop,) = wire.sent
    event(a, status(stop))
    assert a.paused and a.mode == "HALTED" and a.amounts("alpha", "ABC") == (1, 1)

    def sale(p, **overrides):
        """给出每份归属的具体限价。"""
        params = dict(
            client_order_id=p.owner + "-sale",
            symbol=p.symbol,
            side="sell",
            quantity=p.quantity,
            limit_price=99,
            effective_at=T,
            expires_at=T + timedelta(seconds=15),
        )
        return Sale(owner=p.owner, order=OrderIntent(**(params | overrides)))

    def batch(*orders):
        """先统一裁决，再执行。"""
        a.liquidate(orders, expected=a.epoch, operator="desk")
        a.flush()

    for values in [
        (sale(base), sale(lot)),
        (sale(alt), sale(alt), sale(lot)),
        (sale(base), sale(lot), sale(alt, quantity=2)),
        (sale(base), sale(alt), sale(lot, limit_price="99.001")),
    ]:
        with pytest.raises(Denied):
            batch(*values)
        assert wire.sent == [stop] and not a.proposals
    valid = sale(base), sale(alt), sale(lot)
    permit(a, all_stopped=True)
    with pytest.raises(Denied):
        batch(*valid)
    permit(a, all_stopped=False)
    batch(*valid)
    _, cancel, r1, r2 = wire.sent
    assert cancel.op == "cancel" and cancel.ticket == "T" + stop.ref
    assert (
        r1.owner == "reserve"
        and r2.owner == "manual"
        and sum((r1.quantity, r2.quantity)) == 5
    )
    assert len(a.proposals) == 1 and "alpha-sale" in a.proposals
    event(a, status(stop, "filled", 1), fill(stop))
    assert not a.proposals and len(wire.sent) == 4
    for r in (r1, r2):
        event(a, status(r, "filled", r.quantity), fill(r, qty=r.quantity))
    assert not a.unsettled and not a.net() and a.mode == "HALTED" and a.paused


@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("ttl, near_close", [(30, False), (120, False), (15, True)])
def test_protection_exit_must_leave_time_for_restore(manual, ttl, near_close):
    """主动让出保护前，原仓必须留有撤单后重新写入止损的时间。"""
    a = opened(send_seconds=30)
    assert not ask(a)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 2), fill(buy, qty=2))
    stop = a.transport.sent[-1]
    event(a, status(stop))
    if near_close:
        at = a.scope.end - timedelta(seconds=ttl)
        event(a, top(at), at=at)
    before = len(a.gaps)
    reason = ask(a, "slow", -2, manual=manual, ttl=ttl)
    assert reason and "恢复保护" in reason
    assert len(a.transport.sent) == 2 and len(a.gaps) == before
    assert a.amounts("alpha", "XYZ") == (2, 2)


@pytest.mark.parametrize("quantity", [1, 2])
def test_protection_exit_timeout_restores_unfilled(quantity):
    """缩量或整撤后卖单未成，先核实到期撤回，沿用缺口起点补足保护。"""
    a = opened(send_seconds=30)
    assert not ask(a)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 2), fill(buy, qty=2))
    stop = a.transport.sent[-1]
    event(a, status(stop))
    assert not ask(a, "fast", -quantity, ttl=15)
    change = a.transport.sent[-1]
    assert change.op == ("replace" if quantity == 1 else "cancel")
    event(a, status(change, "working" if quantity == 1 else "canceled"))
    sell = a.transport.sent[-1]
    assert sell.ref == "fast"
    event(a, status(sell))
    until = T + timedelta(seconds=15)
    event(a, top(until), at=until)
    cancel = a.transport.sent[-1]
    assert cancel.ref == "fast" and cancel.op == "cancel"
    assert a.amounts("alpha", "XYZ") == (2, 2 - quantity)
    replied = until + timedelta(seconds=1)
    event(a, status(cancel, "canceled", at=replied), at=replied)
    restored = a.transport.sent[-1]
    assert restored.kind == "stop" and restored.quantity == 2 and restored.price == 95
    assert restored.op == ("replace" if quantity == 1 else "submit")
    assert (restored.ref == stop.ref) == (quantity == 1)
    assert restored.expires_at == T + timedelta(seconds=30)
    lot = a.positions["alpha", "XYZ"]
    assert lot.gap_at == T and lot.gap_deadline == T + timedelta(seconds=45)
    event(a, status(restored, at=replied))
    assert a.amounts("alpha", "XYZ") == (2, 2) and lot.gap_at is None
    assert a.gaps[-1]["qty"] == 0 and not any(g["late"] for g in a.gaps)


@pytest.mark.parametrize("stop_first", [True, False])
@pytest.mark.parametrize("recovered", [True, False])
def test_sample_stop_and_second_fill(stop_first, recovered):
    """原保护与加仓同时成交。短暂归零仍须处理迟到余仓，只在两张卖单互斥时退出。"""
    sample = (
        Path(__file__).resolve().parents[4]
        / "workspaces/examples/protected_equity/strategy.py"
    )
    rule = runpy.run_path(str(sample))["Rule"]
    a = opened()
    window = (T, a.scope.stop_entry, a.scope.exit_only, a.scope.end)
    s = rule(window=window, units=1)

    def decide(strategy, signal):
        """用账户当前实际持仓、活动单和保护决定下一次动作。"""
        ctx = Context(
            decision_at=T,
            available_at=T,
            input_version=signal,
            features={"signal": signal},
            quotes=a.quotes,
            portfolio=a.portfolio(),
        )
        (order,) = strategy.on_bar(ctx)
        assert not a.propose(order, epoch=a.epoch, release=a.release)
        a.flush()
        return order

    event(a, Quote(symbol="XYZ", bid="99.99", ask=100, bid_at=T, ask_at=T))
    decide(s, "buy")
    buy = a.transport.sent[-1]
    first = fill(buy)
    event(a, status(buy, "filled", 1), first)
    s.on_fill(first, at=T)
    stop = a.transport.sent[-1]
    event(a, status(stop))
    decide(s, "add")
    add = a.transport.sent[-1]
    assert add.side == "buy"
    crossed = Quote(symbol="XYZ", bid=94, ask="94.01", bid_at=T, ask_at=T)
    rows = [(stop, fill(stop)), (add, fill(add))]
    if not stop_first:
        rows.reverse()
    event(a, crossed)
    for original, execution in rows:
        event(a, status(original, "filled", 1), execution)
        s.on_fill(a.feedback["alpha"].items[-1], at=T)
    assert a.net() == {"XYZ": 1} and a.amounts("alpha", "XYZ") == (0, 0)
    assert a.waiting["alpha", "XYZ"] == "stop_crossed"
    assert a.transport.sent == [buy, stop, add]
    if recovered:
        event(a, top())
        restored = a.transport.sent[-1]
        assert (
            restored.kind == "stop"
            and restored.ref != stop.ref
            and restored.quantity == 1
        )
        event(a, status(restored))
        assert a.amounts("alpha", "XYZ") == (1, 1)
    rule2 = rule(window=window, units=1)
    rule2.load_state(s.dump_state())
    clock = runpy.run_path(str(sample.with_name("clock.py")))["Clock"](rule2)
    (regular,) = clock.poll_inputs(T)
    assert not clock.poll_inputs(T + timedelta(seconds=1))
    (urgent,) = clock.poll_inputs(T + timedelta(seconds=2))
    assert urgent["decision"]["features"]["signal"] == "residual"
    assert not clock.poll_inputs(T + timedelta(seconds=3))
    assert not clock.poll_inputs(window[-1])
    sale = decide(
        rule2, (regular if recovered else urgent)["decision"]["features"]["signal"]
    )
    assert sale.side == "sell" and sale.quantity == 1
    if recovered:
        cancel = a.transport.sent[-1]
        assert cancel.op == "cancel" and cancel.ref == restored.ref
        event(a, status(restored, "canceled"))
    exit_order = a.transport.sent[-1]
    assert exit_order.ref == sale.client_order_id and exit_order.quantity == 1
    event(a, status(exit_order, "filled", 1), fill(exit_order))
    assert not a.net() and not a.unsettled


def test_full_stop_shrink_and_late_order():
    """单票减仓在保护缩量确认时刻到期，须立即恢复原来数量。"""
    a = opened()
    ask(a)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 2), fill(buy, qty=2))
    p = a.transport.sent[-1]
    event(a, status(p))
    assert not ask(a, "trim", -1, manual=True, ttl=3)
    shrink = a.transport.sent[-1]
    assert shrink.op == "replace" and shrink.quantity == 1
    end = T + timedelta(seconds=3)
    event(a, status(shrink, at=end), at=end)
    restored = a.transport.sent[-1]
    assert (
        restored.ticket == shrink.ticket
        and restored.quantity == 2
        and restored.op == "replace"
    )
    assert len(a.transport.sent) == 4 and not a.proposals
    event(a, status(restored, at=end))
    assert a.amounts("alpha", "XYZ") == (2, 2)


@pytest.mark.parametrize("elapsed", [30.0, 30.1, 45.0, 60.0])
@pytest.mark.parametrize("manual", [True, False])
def test_missed_protection_blocks_new_risk(elapsed, manual):
    """首挂超时仍保留责任。新报价、核账均不能重放过期动作，允许独立人工减仓。"""
    a = opened(send_seconds=30)
    assert not ask(a, qty=1)
    (buy,) = a.transport.sent
    a.quotes.clear()
    event(a, status(buy, "filled", 1), fill(buy))
    key = "alpha", "XYZ"
    assert a.waiting[key] == "quote"
    at = T + timedelta(seconds=elapsed)
    event(a, top(at), top(at, "ABC"), at=at)
    assert a.reconcile(
        snapshot(at=at, cash=9900, positions={"XYZ": 1}, position_values={"XYZ": 100})
    )
    event(a, at=at)
    assert a.waiting[key] == ("overdue" if elapsed >= 45 else "send_deadline")
    assert ask(a, "second", 1, "ABC", manual=manual) == "protection_timeout"
    assert a.protection_resolution(a.positions[key]) == "review_reduction"
    assert len(a.transport.sent) == 1 and a.positions[key].gap_at == T
    assert a.positions[key].gap_deadline == T + timedelta(seconds=45)
    assert not ask(a, "risk_exit", -1, manual=True, ttl=5)
    assert [c.side for c in a.transport.sent] == ["buy", "sell"]


def test_protection_expires_during_other_buy():
    """从提案到最后写出之间跨过缺口期限，队列内的另一标的不得继续增加风险。"""
    a = opened(send_seconds=30)
    assert not ask(a, qty=1)
    (buy,) = a.transport.sent
    a.quotes.clear()
    event(a, status(buy, "filled", 1), fill(buy))
    at = T + timedelta(seconds=29)
    event(a, top(at, "ABC"), at=at)
    assert a.reconcile(
        snapshot(at=at, cash=9900, positions={"XYZ": 1}, position_values={"XYZ": 100})
    )
    a.transport.intercept = lambda: setattr(
        a.transport, "now", T + timedelta(seconds=30)
    )
    assert not ask(a, "second", 1, "ABC")
    assert len(a.transport.sent) == 1


def test_rejected_stop_and_timeout():
    """明确拒绝自动退避。期限内重试不改变原缺口起点，越期继续告警。"""
    a = opened(protect_seconds=2)
    ask(a, qty=1)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 1), fill(buy))
    first = a.transport.sent[-1]
    event(a, status(first, "rejected"))
    lot = a.positions["alpha", "XYZ"]
    assert lot.gap_at == T and lot.gap_qty == 1 and len(a.transport.sent) == 2
    event(a, at=T + timedelta(seconds=0.99))
    assert len(a.transport.sent) == 2
    event(a, at=T + timedelta(seconds=1))
    retry = a.transport.sent[-1]
    assert (
        first.ref != retry.ref
        and first.expires_at == retry.expires_at == lot.gap_deadline
    )
    event(a, status(retry, "rejected"))
    event(a, at=T + timedelta(seconds=2))
    assert a.waiting["alpha", "XYZ"] == "overdue" and a.net() == {"XYZ": 1}
    assert (
        len(a.transport.sent) == 3
        and lot.gap_at == T
        and not a.amounts("alpha", "XYZ")[1]
    )


def test_collected_and_in_flight_buys():
    """同一轮决策争用最后的资金与保护席位，按真实顺序核算。"""
    for params in [dict(max_working=3), dict(daily_buy=300), dict(max_shares=3)]:
        a = opened(**params)
        assert not ask(a, flush=False)
        assert not ask(a, "buy2", symbol="ABC", flush=False)
        a.flush()
        assert (
            len(a.transport.sent) == 1
            and a.unsettled == {"buy1"}
            and a.budget()["reserved"] == 201
        )
        r = a.feedback["alpha"].items[-1]
        assert (r.ref, r.state) == ("buy2", "rejected")


def test_no_shift_from_pending_order_to_other_strategy():
    """同标的有旧策略在场时禁止抢仓。其余标的按共享资金与独立消费水位执行。"""
    a = opened()
    ask(a, qty=1)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 1), fill(buy))
    stop = a.transport.sent[-1]
    event(a, status(stop))
    assert a.amounts("alpha", "XYZ") == (1, 1)
    last = a.epoch
    permit(a, paused=True)
    a.prepare(scope(strategy="beta"), "r2")
    assert a.mode == "HALTED" and a.paused
    with pytest.raises(Denied):
        a.control(
            reason="stale", operator="o", expected=last, mode="ACTIVE", paused=False
        )
    permit(a, mode="ACTIVE", paused=False)
    assert ask(a, ref="buy-b", qty=1)
    assert not ask(a, ref="buy-c", qty=2, symbol="ABC")
    active = a.transport.sent[-1]
    assert active.owner == "beta" and active.symbol == "ABC"
    assert (
        a.budget()["spent"] == 100
        and a.portfolio().bought == 0
        and a.budget()["reserved"] == 201
    )
    event(a, status(stop, "filled", 1), fill(stop))
    assert a.orders[stop.ref].owner == "alpha" and a.unsettled == {"buy-c"}
    assert a.feedback["alpha"].items[-1].entry_id == stop.ref + ".1"
    assert [f.ref for f in a.feedback["beta"].items] == ["buy-b"]
    event(a, status(active, "filled", 2), fill(active, qty=2))
    assert (
        a.net() == {"ABC": 2}
        and a.budget()["spent"] == 300
        and a.portfolio().bought == 200
    )


def test_defer_unassigned_fee_until_verified_fill(tmp_path):
    """收费先到时归属待核。跨重启核实成交后再一次性扣账并投给原策略。"""
    from qrs.execution.query import view

    path = tmp_path / "deferred"
    a = opened(path)
    assert not ask(a)
    (order,) = a.transport.sent
    trade = fill(order)
    fee = Fee(entry_id=trade.entry_id, amount=".19", currency="USD", at=T)
    event(a, status(order), fee, fee)
    assert a.cash == 10000 and not a.fees
    assert view(a)["unassigned_fees"] == [trade.entry_id]
    a.store.close()

    b = Account(Journal(path), a.clock, a.transport)
    assert b.cash == 10000 and not b.fees
    assert view(b)["unassigned_fees"] == [trade.entry_id]
    with pytest.raises(ValueError, match="费用"):
        b.receive(fee.model_copy(update={"amount": Decimal(".20")}))
    event(b, trade, trade, fee)
    assert b.cash == Decimal("9899.81") and len(b.fees) == 1
    assert not b.missing_fees and not b.unbilled
    assert not view(b)["unassigned_fees"]
    assert [type(k) for k in b.feedback["alpha"].items] == [Report, Fill, Fee]
    key = ("alpha", "XYZ")
    assert b.waiting[key] == "disconnected" and len(b.transport.sent) == 1
    b.prepare(a.scope, "r1")
    event(b)
    assert b.waiting[key] == "quote" and len(b.transport.sent) == 1
    resumed = T + timedelta(seconds=3)
    event(b, top(resumed), at=resumed)
    assert b.transport.sent[-1].kind == "stop" and b.transport.sent[-1].quantity == 1
    assert b.positions[key].gap_at == T and len(b.transport.sent) == 2
    event(b, status(b.transport.sent[-1], at=resumed))
    assert b.amounts(*key) == (1, 1) and b.positions[key].gap_at is None
    b.store.close()

    c = Account(Journal(path), a.clock, a.transport)
    assert c.cash == b.cash and c.fees == b.fees and not view(c)["unassigned_fees"]
    assert c.feedback["alpha"].items == b.feedback["alpha"].items
    c.store.close()


def test_unbilled_orders_across_fee_limits(tmp_path):
    """费用早到、分笔晚到、部分卖出和新额度同时存在，每张原票只算一次。"""
    path = tmp_path / "bill"
    free = dict(protection="none", protect_seconds=None)
    a = opened(path, **free, fee_reserve="1.05")
    assert not ask(a)
    (buy,) = a.transport.sent
    early, late = fill(buy), fill(buy, 2)
    fee = Fee(entry_id=early.entry_id, amount=".02", currency="USD", at=T)
    event(a, fee, early, status(buy, "working", 1))
    assert a.budget()["fee_hold"] == 0
    assert a.budget()["reserved"] == Decimal("101.05")
    event(a, late, status(buy, "filled", 2))
    assert a.budget()["fee_hold"] == Decimal("1.05")

    a.prepare(scope(**free, fee_reserve="2.53"), "r2")
    permit(a, mode="ACTIVE", paused=False)
    assert not ask(a, "out", -2)
    sale = a.transport.sent[-1]
    one, two = fill(sale), fill(sale, 2)
    event(a, one, status(sale, "working", 1))
    assert a.budget()["fee_hold"] == Decimal("3.58")
    assert not ask(a, "more", 2, symbol="ABC")
    more = a.transport.sent[-1]
    partial = fill(more)
    event(a, status(more, "working", 1), partial)
    assert a.budget()["reserved"] == Decimal("102.53")
    assert a.budget()["fee_hold"] == Decimal("3.58")
    event(a, status(sale, "filled", 2), two, status(more, "canceled", 1))
    before = a.budget()
    assert before["reserved"] == 0 and before["fee_hold"] == Decimal("6.11")
    assert before["free"] == Decimal("9891.87")
    a.store.close()
    b = Account(Journal(path), a.clock, a.transport)
    b.prepare(a.scope, "r2")
    assert b.budget() == before
    for f, held in ((two, "6.11"), (late, "5.06"), (one, "2.53"), (partial, "0")):
        row = fee.model_copy(update={"entry_id": f.entry_id})
        event(b, row, row)
        assert b.budget()["fee_hold"] == Decimal(held)
    assert b.cash == Decimal("9897.90") and b.budget()["free"] == b.cash
    b.store.close()


def test_fee_hold_survives_restart_and_plan(tmp_path):
    """终态与逐笔齐全才释放在途。未核费用按原冻结上限单独占用现金。"""
    path = tmp_path / "late.db"
    a = opened(path)
    ask(a)
    (buy,) = a.transport.sent
    f1, f2 = fill(buy), fill(buy, 2)
    event(a, status(buy, "working", 1), f1)
    assert a.budget()["reserved"] == 101 and a.budget()["fee_hold"] == 0
    event(a, status(buy, "filled", 2), f2)
    event(a, status(a.transport.sent[-1]))
    before = a.budget()
    assert (
        before["fee_hold"] == 1 and before["reserved"] == 0 and before["free"] == 9799
    )
    a.store.close()
    b = Account(Journal(path), a.clock, a.transport)
    b.prepare(scope(fee_reserve=3), "new")
    assert b.budget() == before
    fee = Fee(entry_id=f2.entry_id, amount=".08", currency="USD", at=T)
    event(b, fee, fee)
    assert b.budget()["free"] == Decimal("9798.92") and b.budget()["fee_hold"] == 1
    event(b, fee.model_copy(update={"entry_id": f1.entry_id}))
    assert b.budget()["free"] == Decimal("9799.84") and not b.budget()["fee_hold"]
    assert b.budget()["remaining"] == 800
    b.store.close()


def test_revoke_only_the_original_holding():
    """旧撤权指令不能撤销同名策略后来新开的仓位或旧版未确认指令。"""
    a = opened()
    ask(a, qty=1)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 1), fill(buy))
    stop = a.transport.sent[-1]
    event(a, status(stop, "filled", 1), fill(stop))
    assert not a.net()
    assert not ask(a, ref="buy2", qty=1)
    nxt = a.transport.sent[-1]
    event(a, status(nxt, "filled", 1), fill(nxt))
    stop = a.transport.sent[-1]
    event(a, status(stop))
    for revision, basis in [(a.epoch, buy.ref), (a.epoch - 1, nxt.ref)]:
        with pytest.raises(Denied):
            a.revoke("alpha", "XYZ", "withdraw", "desk", expected=revision, basis=basis)
    assert a.amounts("alpha", "XYZ") == (1, 1)
    before = a.epoch
    a.revoke("alpha", "XYZ", "withdraw", "desk", expected=before, basis=nxt.ref)
    assert a.epoch > before and a.amounts("alpha", "XYZ") == (1, 1)
    for action, expected in (("refuse", before), ("remove", a.epoch)):
        kwargs = dict(
            action=action,
            operator="desk",
            expected=expected,
            expires_at=T + timedelta(seconds=10),
        )
        if expected == before:
            with pytest.raises(Denied):
                a.cancel(stop.ref, **kwargs)
        else:
            a.cancel(stop.ref, **kwargs)
    a.flush()
    assert a.transport.sent[-1].op == "cancel"
    event(a, status(stop, "canceled"))
    assert a.waiting["alpha", "XYZ"] == "revoked"
    assert a.positions["alpha", "XYZ"].gap_qty == 1 and not a.unsettled


def test_cash_precision_across_snapshots(tmp_path):
    """四位显示值和六位费用可同存。跨重启累计偏移也须严格小于一个显示单位。"""
    path = tmp_path / "cash.journal"
    wire = Wire()
    a = Account(Journal(path, create=True), wire.clock, wire)
    a.prepare(scope(protection="none", protect_seconds=None), "r1")
    unit = Decimal(".0001")
    a.claim(snapshot(cash_unit=unit))
    permit(a, mode="ACTIVE", paused=False)
    event(a, top())
    assert not ask(a, qty=1)
    (buy,) = wire.sent
    f = fill(buy)
    cost = Fee(entry_id=f.entry_id, amount=".123456", currency="USD", at=T)
    event(a, status(buy, "filled", 1), f, cost)
    assert a.cash == Decimal("9899.876544")
    aligned = snapshot(cash_unit=unit, cash="9899.8765", positions={"XYZ": 1})
    assert a.reconcile(aligned)
    a.commit()
    assert a.budget()["free"] == aligned.cash
    a.store.close()
    a = Account(Journal(path), wire.clock, wire)
    try:
        assert a.cash == Decimal("9899.876544") and a.cash_span == (
            Decimal("-.000044"),
            0,
        )
        # 新差距只有 0.000056，但与先前记录合并就超出同一开账误差能解释的范围。
        assert not a.reconcile(
            snapshot(cash_unit=unit, cash="9899.8766", positions={"XYZ": 1})
        )
        assert a.mode == "HALTED" and not a.trusted
        assert a.reconcile(aligned) and a.mode == "HALTED"
    finally:
        a.store.close()
    with pytest.raises(ValueError, match="精度"):
        snapshot(cash_unit=unit, cash="9899.87654")


def test_exact_cash_never_relaxes():
    """未声明显示单位的终端仍要求完全相等，不能在回读中途扩大单位。"""
    for snap in [
        snapshot(cash="9999.999999"),
        snapshot(cash_unit=".0001"),
        snapshot(cash="7810.5452"),
    ]:
        a = opened()
        assert not a.reconcile(snap)
        assert not a.trusted and a.mode == "HALTED" and a.cash == 10000
