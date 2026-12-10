"""独立验证撤单响应丢失时的显式权威核对与持久停单。"""

import sqlite3

import pytest
from _stage3_fixtures import quote
from _stage3_fixtures import runtime_factory as runtime_factory

from qrs.brokers.contracts import BrokerOrderRequest


class NoSignal:
    """不产生交易的独立策略。"""

    def on_bar(self, context):
        """保持空决策。"""
        return []


def test_unknown_cancel_reconciles_without_unlock(runtime_factory, monkeypatch):
    """实际已撤但响应丢失，只核对原票，不重发，也不自动解除账户停单。"""
    runtime = runtime_factory(NoSignal(), name="lost-cancel")
    broker, session = runtime.session.broker, runtime.session
    for symbol in runtime.symbols:
        broker.process_quote(quote(symbol))
    order = session.submit_order(
        BrokerOrderRequest(
            client_order_id="resting",
            symbol="A",
            side="buy",
            quantity=1,
            order_type="limit",
            limit_price=90,
        )
    )
    original = broker.cancel_order
    calls = []

    def lost(order_id):
        """模拟券商已受理撤单后的网络中断。"""
        calls.append(order_id)
        original(order_id)
        raise ConnectionError("synthetic-response-lost")

    monkeypatch.setattr(broker, "cancel_order", lost)
    with pytest.raises(ConnectionError):
        session.cancel_order(order.order_id)
    assert session.kill_switch.status().state == "halted"
    receipt = session.reconcile_cancellation(order.order_id)
    assert receipt.state == "canceled" and calls == [order.order_id]
    assert session.kill_switch.status().state == "halted"
    with sqlite3.connect(session.database) as database:
        assert (
            database.execute("SELECT result FROM broker_cancellations").fetchone()[0]
            is not None
        )
    assert session.reconcile_cancellation(order.order_id) == receipt
    session.disconnect()


@pytest.mark.parametrize("volume", [1, 2])
def test_cancel_racing_with_fill(runtime_factory, monkeypatch, volume):
    """撤单竞态先成交一股或全部两股，核对只采用原票实际数量与现金。"""
    from datetime import timedelta

    runtime = runtime_factory(NoSignal(), name="cancel-race")
    broker, session = runtime.session.broker, runtime.session
    try:
        broker.process_quote(quote("A"))
        original = session.submit_order(
            BrokerOrderRequest(
                client_order_id="rest",
                symbol="A",
                side="buy",
                quantity=2,
                order_type="limit",
                limit_price=90,
            )
        )

        def lost(ticket):
            """在未知撤单时保留活动原票，不假造回执。"""
            raise ConnectionError(ticket)

        cancel = broker.cancel_order
        monkeypatch.setattr(broker, "cancel_order", lost)
        with pytest.raises(ConnectionError):
            session.cancel_order(original.order_id)
        with pytest.raises(ValueError, match="仍未知"):
            session.reconcile_cancellation(original.order_id)
        runtime.clock.advance(runtime.clock.now() + timedelta(seconds=1))
        broker.process_quote(
            quote("A", price=90, at=runtime.clock.now(), volume=volume)
        )
        if volume == 1:
            with pytest.raises(ValueError, match="仍未知"):
                session.reconcile_cancellation(original.order_id)
            cancel(original.order_id)
        receipt = session.reconcile_cancellation(original.order_id)
        assert receipt.state == ("filled" if volume == 2 else "canceled")
        assert receipt.filled_quantity == volume
        assert broker.positions()[0].quantity == volume
        assert broker.account_snapshot().cash == 1000 - 90 * volume
        assert session.kill_switch.status().state == "halted"
    finally:
        session.disconnect()
