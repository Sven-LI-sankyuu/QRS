"""断在原票变更与策略回调之间。用公开样本检验普通单补交、重启和保护单隔离。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from vnpy.trader.constant import Exchange

from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus
from qrs.deployment.runtime.vnpy.gateway import AccountGateway


def fixture_gateway(*, protection=False):
    """构造旧检查点中的已撤回执和更早投递的活动回执。"""
    now = datetime(2026, 1, 6, 15, tzinfo=UTC)
    request = BrokerOrderRequest(
        client_order_id="example",
        symbol="TEST",
        side="sell" if protection else "buy",
        quantity=2,
        order_type="stop" if protection else "limit",
        limit_price=None if protection else 11,
        stop_price=10 if protection else None,
        reduce_only=protection,
        time_in_force="gtc" if protection else "day",
    )
    saved = BrokerOrderStatus(
        order_id="2:3", request=request, state="canceled", broker_status="Cancelled"
    )
    prior = saved.model_copy(update={"state": "open", "broker_status": "Submitted"})
    gateway = AccountGateway(Mock(), "QRS")
    gateway.exchange = Exchange.SMART
    gateway.session = SimpleNamespace(
        shutdown_only=True,
        armed=False,
        reconcile_cancellation=Mock(return_value=saved),
        broker=SimpleNamespace(),
        clock=SimpleNamespace(now=lambda: now),
        record_statements=Mock(),
    )
    gateway.store = Mock()
    gateway.store.iter_kind_events.return_value = [
        SimpleNamespace(
            payload=dict(order_id=saved.order_id, receipt=prior.model_dump())
        )
    ]
    gateway.restore({saved.order_id: saved.model_dump()})
    return gateway, saved


def test_pending_cancel_must_reach_strategy_before_retirement():
    """旧检查点补核一次。模拟回调丢失，再从新版检查点重建，两次查询只成功交付一次。"""
    gateway, saved = fixture_gateway()
    gateway.reconcile_unreported_cancel(SimpleNamespace(sequence=9))
    gateway.session.reconcile_cancellation.assert_called_once_with(
        "2:3", client_id="example"
    )
    gateway.store.iter_kind_events.assert_called_once_with(
        {"order_processing_result"}, through_sequence=9
    )
    assert gateway.unreported() == ["2:3"]
    at = gateway.session.clock.now()
    batch = (None, at, [])
    with pytest.raises(ValueError, match="所属策略消费"):
        gateway.refresh(at, set(), decision_batch=batch)
    pending = gateway.unreported()
    assert pending == ["2:3"]
    restored, _ = fixture_gateway()
    restored.restore({"2:3": saved.model_dump()}, unreported=pending)
    delivered = []

    def receive(order):
        """只在策略回调真正消费后标记成功。"""
        delivered.append(order.extra["fact"])
        order.extra["consumed"] = True

    restored.on_order = receive
    for _ in range(2):
        restored.refresh(at, set(), decision_batch=batch)
    assert delivered == [saved]
    assert restored.unreported() == []
    restored.session.reconcile_cancellation.assert_not_called()


@pytest.mark.parametrize("bad", [["2:3", "2:3"], ["unknown"]])
def test_pending_delivery_requires_unique_ticket(bad):
    """重复编号和无原票的未投递状态均不能恢复。"""
    gateway, saved = fixture_gateway()
    with pytest.raises(ValueError, match="唯一原票"):
        gateway.restore({"2:3": saved.model_dump()}, unreported=bad)


@pytest.mark.parametrize(
    "case", ["armed", "running", "filled", "different", "mismatch"]
)
def test_old_cancel_requires_same_verified_terms(case):
    """有发送权、缺停机限定、回读冲突或已有额外成交时，禁止推断撤单。"""
    gateway, saved = fixture_gateway()
    session = gateway.session
    session.armed = case == "armed"
    session.shutdown_only = case != "running"
    if case == "filled":
        session.reconcile_cancellation.return_value = saved.model_copy(
            update={"state": "filled", "filled_quantity": 2}
        )
    if case == "different":
        session.reconcile_cancellation.return_value = saved.model_copy(
            update={"order_id": "2:4"}
        )
    if case == "mismatch":
        gateway.filled["2:3"] = 1
    with pytest.raises(PermissionError if case in {"armed", "running"} else ValueError):
        gateway.reconcile_unreported_cancel(SimpleNamespace(sequence=9))
    assert gateway.unreported() == []


def test_never_infer_protective_stop_delivery():
    """旧停机的撤单特例不能推断保护单。"""
    gateway, _ = fixture_gateway(protection=True)
    gateway.reconcile_unreported_cancel(SimpleNamespace(sequence=9))
    gateway.session.reconcile_cancellation.assert_not_called()
    assert gateway.unreported() == []
