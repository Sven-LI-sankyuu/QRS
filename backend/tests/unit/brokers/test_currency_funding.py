"""隔离验证支付日、已承诺现金、兑换净额、费用和完整账户历史。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from qrs.brokers.accounts.funding import (
    CurrencyFunds,
    cash_payment,
    latest_preparation,
    payment_plan,
    pending_cost,
)
from qrs.brokers.contracts import (
    BrokerCurrencyQuote,
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerQuote,
    BrokerSymbolSpec,
)
from qrs.brokers.risk.limits import AccountRiskLimits, check_broker_order

NOW = datetime(2026, 10, 22, 15, tzinfo=UTC)
PAY = (NOW + timedelta(days=4)).date()


def funds(currency="USD", amount=200, **kwargs):
    """原币总额和已结算额独立填写。"""
    return CurrencyFunds(
        currency=currency,
        balance=amount,
        settled=kwargs.pop("settled", amount),
        observed_at=NOW,
        payment_day=PAY,
        source="fixture",
        **kwargs,
    )


def plan(**overrides):
    """两笔需求、未结委托、预留港币和佣金共同核对。"""
    args = dict(
        now=NOW,
        target=funds(),
        source=funds("HKD", 10000),
        demand={"one": D(300), "two": D(400)},
        reserved={"old": D(50)},
        source_reserved={},
        keep=D(100),
        account="Margin",
        auto_eligible=True,
        conversion="prefund",
        expires_at=NOW + timedelta(minutes=1),
        pending_releases=(),
        quote=BrokerCurrencyQuote(
            base="USD",
            counter="HKD",
            bid=7.99,
            ask=8,
            symbol="USD.HKD",
            observed_at=overrides.pop("rate_at", NOW),
        ),
        settlement_day=PAY,
        fee=D(16),
        cap=D(1000),
        tick=D(1),
    )
    return payment_plan(**(args | overrides))


@pytest.mark.parametrize(
    "change,path",
    [
        ({}, "prefund"),
        ({"account": "Cash", "conversion": "broker_auto"}, "broker_auto"),
        ({"target": funds(amount=750), "quote": None}, "direct"),
        ({"account": "unknown"}, "blocked"),
        (
            {"account": "Cash", "conversion": "broker_auto", "auto_eligible": False},
            "blocked",
        ),
        ({"source_reserved": {"order": D(8000)}}, "blocked"),
        ({"cap": D(549)}, "blocked"),
        ({"rate_at": NOW - timedelta(seconds=11)}, "blocked"),
        ({"rate_at": NOW + timedelta(seconds=1)}, "blocked"),
        ({"settlement_day": PAY + timedelta(days=1)}, "blocked"),
    ],
)
def test_single_source(change, path):
    """路径彼此排斥，测算和兑换完成分别表达。"""
    result = plan(**change)
    assert result["path"] == path and result["confirmed"] == (path == "direct")
    if path in {"prefund", "broker_auto"}:
        assert result["amount"] == "550" and result["source_required"] == "4416"


def test_net_and_dates():
    """部分成交只占未结余量，已扣部分不重复扣，假期或错期不计入支付。"""
    order = BrokerOrderStatus(
        order_id="1",
        state="partially_filled",
        filled_quantity=3,
        request=BrokerOrderRequest(
            client_order_id="ticket",
            symbol="X",
            side="buy",
            quantity=5,
            order_type="limit",
            limit_price=10,
        ),
    )
    pending = {}
    pending_cost(pending, order, D(10), D(1), D(2))
    assert pending == {"ticket": D(22)}
    with pytest.raises(ValueError):
        pending_cost(pending, order, D(10), D(1), D(2))
    cash = funds(
        settled=90,
        covered_debits={"ticket": D(15)},
        receivables={"settled": (PAY, D(20)), "late": (PAY + timedelta(days=1), D(70))},
    )
    assert cash.available(NOW, max_age=10, reservations=pending) == 103
    assert (
        latest_preparation(
            PAY, {NOW.date(): PAY, PAY: PAY + timedelta(days=1)}, NOW.date()
        )
        == NOW.date()
    )
    assert latest_preparation(PAY, {NOW.date(): PAY}, PAY) is None
    for balances, settled in [
        ({}, {}),
        ({"USD": 500}, None),
        ({"HKD": 8000}, {"USD": 40}),
    ]:
        with pytest.raises(ValueError):
            cash_payment(
                now=NOW,
                observed_at=NOW,
                expires_at=NOW + timedelta(seconds=1),
                demand={"one": D(20)},
                balances=balances,
                settled=settled,
                currency="USD",
                reservations={},
                require_settled=True,
            )


def test_payment_final_check():
    """折算净资产足够时，最终检查依然要求已结算原币覆盖未成交买单和本笔。"""
    spec = BrokerSymbolSpec(
        symbol="X",
        contract_size=1,
        volume_min=1,
        volume_step=1,
        price_tick="0.01",
        currency="USD",
    )
    quote = BrokerQuote(symbol="X", bid=9, ask=10, observed_at=NOW)
    order = BrokerOrderRequest(
        client_order_id="test",
        symbol="X",
        side="buy",
        quantity=2,
        order_type="limit",
        limit_price=10,
    )
    old = order.model_copy(update={"client_order_id": "old"})
    pending = BrokerOrderStatus(
        order_id="older", request=old, filled_quantity=1, state="partially_filled"
    )
    broker = NS(
        capabilities=lambda: NS(order_types=["limit"]),
        symbol_spec=lambda s: spec,
        latest_quote=lambda s: quote,
        positions=lambda: [],
        open_orders=lambda: [pending],
    )
    snapshot = NS(
        observed_at=NOW,
        cash=10000,
        available_funds=10000,
        equity=10000,
        currency="USD",
        cash_by_currency={"USD": 1000, "HKD": 72000},
        settled_by_currency={"USD": 33},
    )
    limits = AccountRiskLimits(
        max_order_notional=500, require_settled_cash=True, payment_fee_buffer=2
    )
    with pytest.raises(ValueError, match="insufficient_settled_currency"):
        check_broker_order(
            order, broker=broker, snapshot=snapshot, limits=limits, now=NOW
        )
    snapshot.settled_by_currency["USD"] = 34
    receipt = check_broker_order(
        order, broker=broker, snapshot=snapshot, limits=limits, now=NOW
    )
    assert D(receipt["payment"]["available"]) == 22
    snapshot.settled_by_currency = None
    with pytest.raises(ValueError, match="settled_currency_missing"):
        check_broker_order(
            order, broker=broker, snapshot=snapshot, limits=limits, now=NOW
        )
    currency = limits.model_copy(
        update=dict(require_settled_cash=False, require_currency_cash=True)
    )
    snapshot.cash_by_currency["USD"] = 33
    with pytest.raises(ValueError, match="insufficient_currency_cash"):
        check_broker_order(
            order, broker=broker, snapshot=snapshot, limits=currency, now=NOW
        )
    snapshot.cash_by_currency["USD"] = 34
    actual = check_broker_order(
        order, broker=broker, snapshot=snapshot, limits=currency, now=NOW
    )
    assert actual["payment"] == dict(
        receipt["payment"], source="currency_cash", balance="34", settled=None
    )


def test_history_two_legs_and_charge():
    """交割日前不能用预计到账部分。美元股票现金变动、换汇与费用各入一次。"""
    import pandas as pd

    from qrs.experiment.backtest.engines.vnpy.currency import CurrencyReplay

    replay = CurrencyReplay(1100)

    def frame(at):
        """冻结可知时刻的原币估值和结算资料。"""
        return dict(
            evidence="test",
            observed_at=at,
            stock_settlement=PAY,
            marks=[
                dict(
                    symbol="HKD.USD",
                    base="HKD",
                    counter="USD",
                    bid=".125",
                    ask=".126",
                    observed_at=at,
                )
            ],
        )

    def fact(key, kind, amount, **values):
        """匿名化已确认执行。"""
        return dict(
            known_at=NOW,
            settles=PAY,
            entry=dict(
                entry_id=key,
                kind=kind,
                occurred_at=NOW,
                source="test",
                currency="HKD",
                cash_amount=amount,
                **values,
            ),
        )

    fx = fact("fx", "conversion", -4000, symbol="USD.HKD", quantity=500, price=8)
    fee = fact("fee", "fee", -16, commission=16, linked_entry_id="fx")
    first = dict(frame(NOW), opening={"USD": 100, "HKD": 8000}, postings=[fx])
    total, available, offset = replay.apply(NOW, first, 1100)
    assert total["USD"] == 600 and available["USD"] == 100 and offset == 0
    with pytest.raises(ValueError, match="fee_pending"):
        replay.adjust(None)
    later = NOW + timedelta(days=4)
    total, available, offset = replay.apply(
        later, dict(frame(later), postings=[fx, fee, fee]), 1050
    )
    assert total == available == {"USD": 550, "HKD": 3984} and offset == -2
    daily = pd.DataFrame(
        {"total_pnl": [0, 0], "net_pnl": [0, 0]}, index=[NOW.date(), PAY]
    )
    assert replay.adjust(daily) == -2 and daily.net_pnl.tolist() == [0, -2]
    with pytest.raises(ValueError, match="overdraft"):
        CurrencyReplay(1100).apply(NOW, first, 999)


def test_preparation_reopen_after_unknown(tmp_path):
    """同一支付窗口重启后从原账本识别未知、部分成交和撤单，不签发第二个身份。"""
    import sqlite3
    from contextlib import closing

    from qrs.brokers.accounts.funding import preparation_status
    from qrs.brokers.orders.session import AccountOrderSession

    path = tmp_path / "orders.sqlite3"

    def read():
        """每轮重建会话，且无任何发单接口。"""
        session = AccountOrderSession(
            None,
            clock=None,
            limits=None,
            timezone="UTC",
            kill_switch=NS(database=path),
            authorize=None,
        )
        return preparation_status(
            session, window="2026-10-26", source="HKD", target="USD"
        )

    key, phase = read()
    assert phase == "no_prior_submission"
    req = BrokerOrderRequest(
        client_order_id=key,
        symbol="USD.HKD",
        side="buy",
        quantity=10,
        order_type="limit",
        limit_price=8,
    )
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "insert into broker_submissions values(?,?,NULL)",
            (key, req.model_dump_json()),
        )
        db.commit()
        assert read() == (key, "unknown_requires_reconciliation")
        for state in ("partially_filled", "canceled"):
            report = BrokerOrderStatus(
                order_id="one", request=req, state=state, filled_quantity=4
            )
            db.execute(
                "update broker_submissions set result=?", (report.model_dump_json(),)
            )
            db.commit()
            assert read() == (key, "reconcile_" + state)
        bad = report.model_copy(
            update={"request": req.model_copy(update={"symbol": "EUR.HKD"})}
        )
        db.execute("update broker_submissions set result=?", (bad.model_dump_json(),))
        db.commit()
        with pytest.raises(ValueError, match="preparation_identity_conflict"):
            read()
        assert db.execute("select count(*) from broker_submissions").fetchone() == (1,)


@pytest.mark.parametrize(
    "amount,pending,expected",
    [(1505, ("release",), 300), (1605, ("release",), 200), (1805, (), 0)],
)
def test_release_before_conversion(amount, pending, expected):
    """卖一股只按实际到账增加一百，原单未清时不启用第二条路径。"""
    result = plan(
        target=funds(amount=amount),
        demand={"A": D(1003), "B": D(802)},
        reserved={},
        pending_releases=pending,
    )
    assert D(result["deficit"]) == expected
    assert result["path"] == ("await_release" if expected else "direct")
    assert result["confirmed"] == (expected == 0)
    assert "source_required" not in result


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"conversion": "none"}, "insufficient_currency_cash"),
        ({"account": "Cash", "conversion": "none"}, "insufficient_currency_cash"),
        ({"account": "Cash", "conversion": "prefund"}, "capability_unverified"),
        ({"account": "Margin", "conversion": "broker_auto"}, "capability_unverified"),
        ({"expires_at": NOW}, "intent_expired"),
        (
            {
                "quote": dict(
                    base="HKD",
                    counter="USD",
                    bid=".124",
                    ask=".125",
                    observed_at=NOW,
                    symbol="HKD.USD",
                )
            },
            "rate_unverified",
        ),
        ({"target": funds(payables={"one": (PAY, D(20))})}, "duplicate_commitment"),
    ],
)
def test_denied_payment(change, reason):
    """同名应付、方向相反、禁止兑换和过期信号在测算时拒绝。"""
    result = plan(**change)
    assert (
        not result["confirmed"]
        and result["path"] == "blocked"
        and result["reason"] == reason
    )
