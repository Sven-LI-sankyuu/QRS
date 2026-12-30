"""用公开样本验证本地撮合跨修改、重启、并发换价和重复交付的一致性。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from support.broker_fixtures import symbol_spec

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerOrderRequest, BrokerQuote

AT = datetime(2025, 7, 1, 14, tzinfo=UTC)


def quote(n=0, price=100, size=20):
    """固定一只样本证券的可见时点和单次流动性。"""
    return BrokerQuote(
        symbol="TEST",
        bid=price - 1,
        ask=price,
        available_volume=size,
        observed_at=AT + timedelta(seconds=n),
    )


def broker_at(path):
    """重新连接独立模拟账本，不补发任何订单。"""
    broker = PaperSimBroker(database=path, symbols={"TEST": symbol_spec()})
    broker.connect()
    return broker


def order(key, quantity, **terms):
    """限价买入或同一客户号链上的长期减仓止损。"""
    if "stop_price" in terms:
        fields = dict(
            side="sell", order_type="stop", time_in_force="gtc", reduce_only=True
        )
    else:
        fields = dict(side="buy", order_type="limit", limit_price=100)
    return BrokerOrderRequest(
        symbol="TEST", client_order_id=key, quantity=quantity, **fields, **terms
    )


@pytest.mark.parametrize("obsolete", [0, 1])
def test_replaced_protection_cannot_be_reintroduced(tmp_path, obsolete):
    """同票改两次后重连。最初与中间请求都必须保留已替换证据。"""
    db = tmp_path / "orders.db"
    broker = broker_at(db)
    broker.process_quote(quote())
    broker.submit_order(order("entry", 10))
    initial = order("first", 4, stop_price=95)
    first = broker.submit_order(initial)
    amended = []
    for name, count in [("more", 7), ("whole", 10)]:
        request = order(
            name,
            count,
            stop_price=95,
            replaces_order_id=first.order_id,
            original_client_id="first",
        )
        amended.append(broker.submit_order(request))
    broker.disconnect()
    restored = broker_at(db)
    previous = (first, amended[0])[obsolete]
    with pytest.raises(ValueError, match="paper_order_superseded"):
        restored.submit_order(previous.request)
    with pytest.raises(ValueError, match="paper_order_superseded"):
        restored.lookup_submission(previous.request, AT, datetime.now(UTC))
    assert restored.submit_order(amended[-1].request) == amended[-1]
    assert restored.open_orders() == [amended[-1]]
    restored.process_quote(quote(1, 94, 6))
    (remaining,) = restored.open_orders()
    assert (remaining.order_id, remaining.filled_quantity) == (first.order_id, 6)
    restored.process_quote(quote(2, 94, 4))
    assert not restored.open_orders() and not restored.positions()
    assert len(restored.order_history()) == 2


def test_wrong_protection_identity_cannot_replace(tmp_path):
    """原票号正确但原客户号不匹配，不能把止损挂到其他成交上。"""
    broker = broker_at(tmp_path / "orders.db")
    broker.process_quote(quote())
    broker.submit_order(order("entry", 10))
    first = broker.submit_order(order("first", 4, stop_price=95))
    with pytest.raises(ValueError, match="replace_order_terms_conflict"):
        broker.submit_order(
            order(
                "wrong",
                10,
                stop_price=95,
                replaces_order_id=first.order_id,
                original_client_id="unrelated",
            )
        )
    assert broker.open_orders() == [first]


def test_duplicate_is_not_a_market_event(tmp_path):
    """重复提交必须只返回原票，不能在查重前取下一口行情并触发撮合。"""
    broker = broker_at(tmp_path / "orders.db")
    ticks = iter([quote(0, 103), quote(1, 100)])
    broker.quote_source = lambda _: next(ticks)
    request = order("entry", 2)
    first = broker.submit_order(request)
    assert first.state == "open"
    assert broker.submit_order(request) == first
    assert broker.open_orders() == [first] and not broker.positions()
    broker.latest_quote("TEST")
    assert broker.order_status(first.order_id, request).filled_quantity == 2


def test_fill_uses_same_quote_as_volume(tmp_path, monkeypatch):
    """第一次读价与写事务之间换价，禁止用旧价配新量。"""
    broker = broker_at(tmp_path / "orders.db")
    broker.process_quote(quote(0, 100, 1))
    broker.quote_source = lambda _: quote(0, 100, 1)
    read = broker.latest_quote

    def change(symbol):
        """另一行情回调已经在订单落账前抵达。"""
        current = read(symbol)
        broker.process_quote(quote(1, 104, 5))
        return current

    monkeypatch.setattr(broker, "latest_quote", change)
    result = broker.submit_order(order("entry", 5))
    assert result.state == "open" and result.filled_quantity == 0
    assert not broker.positions()
    broker.process_quote(quote(2, 99, 2))
    (changed,) = broker.open_orders()
    assert changed.filled_quantity == Decimal(2) and changed.average_price == 99


def test_replace_rollback_preserves_original(tmp_path, monkeypatch):
    """写入新条款后撮合报错，原条款、客户号和可成交数量都必须回滚。"""
    broker = broker_at(tmp_path / "orders.db")
    broker.process_quote(quote())
    broker.submit_order(order("entry", 10))
    previous = broker.submit_order(order("first", 2, stop_price=95))
    amended = order(
        "new",
        10,
        stop_price=95,
        original_client_id="first",
        replaces_order_id=previous.order_id,
    )

    def fail(*args):
        """断点位于条款切换与成交入账之间。"""
        raise OSError("disk")

    with monkeypatch.context() as context:
        context.setattr(broker, "_match", fail)
        with pytest.raises(OSError, match="disk"):
            broker.submit_order(amended)
    assert broker.open_orders() == [previous]
    assert broker.submit_order(previous.request) == previous
    assert broker.lookup_submission(amended, AT, datetime.now(UTC)) is None
    assert broker.submit_order(amended).order_id == previous.order_id


def test_old_database_retains_visible_origin(tmp_path):
    """仅剩改单后条款的旧账本仍要阻止原始请求生成新票。"""
    path = tmp_path / "orders.db"
    broker = broker_at(path)
    broker.process_quote(quote())
    broker.submit_order(order("entry", 10))
    old = broker.submit_order(order("first", 3, stop_price=95))
    replaced = broker.submit_order(
        order(
            "second",
            10,
            stop_price=95,
            original_client_id="first",
            replaces_order_id=old.order_id,
        )
    )
    with broker._db() as db:
        db.execute("DROP TABLE paper_replaced_orders")
        db.execute("DROP INDEX paper_active_orders")
        db.execute("DROP INDEX paper_order_origins")
    broker.disconnect()
    broker = broker_at(path)
    with pytest.raises(ValueError, match="paper_order_superseded"):
        broker.submit_order(old.request)
    assert broker.open_orders() == [replaced] and len(broker.order_history()) == 2


def test_active_index_preserves_time_priority_and_excludes_completed(
    tmp_path, monkeypatch
):
    """同一行情只能分配一次。结案订单不能再进入行情回调、活动单或按票查询。"""
    from qrs.brokers.contracts import BrokerOrderStatus

    broker = broker_at(tmp_path / "orders.db")
    broker.process_quote(quote(0, 101, 5))
    expired = broker.submit_order(order("void", 2))
    broker.cancel_order(expired.order_id)
    older, newer = [broker.submit_order(order(k, 3)) for k in ("first", "next")]
    decode = BrokerOrderStatus.model_validate_json
    seen = []

    def inspect(body):
        """只记录实际解码的委托。"""
        parsed = decode(body)
        seen.append(parsed.order_id)
        return parsed

    monkeypatch.setattr(BrokerOrderStatus, "model_validate_json", inspect)
    assert broker.open_orders() == [older, newer]
    broker.process_quote(quote(1, 99, 4))
    assert broker.order_status(older.order_id, older.request).filled_quantity == 3
    (current,) = broker.open_orders()
    assert current.order_id == newer.order_id and current.filled_quantity == 1
    assert expired.order_id not in seen
    broker.process_quote(quote(1, 99, 4))
    assert broker.open_orders() == [current]
