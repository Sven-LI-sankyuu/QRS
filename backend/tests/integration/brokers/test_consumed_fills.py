"""核实原生成交消费、检查点和依赖动作的边界，使用合成委托与本地事件。"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from vnpy.trader.constant import Exchange

from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
from qrs.brokers.orders.intent import OrderIntent
from qrs.brokers.orders.working import WorkingInstructions
from qrs.deployment.runtime.vnpy.gateway import AccountGateway

NOW = datetime(2026, 12, 29, 15, tzinfo=UTC)


def intent(key, symbol="A", **kwargs):
    """生成独立的限价指令，状态与逐笔由测试分别驱动。"""
    return OrderIntent(
        client_order_id=key,
        symbol=symbol,
        side="buy",
        quantity=18,
        order_type="limit",
        limit_price=100,
        effective_at=NOW,
        expires_at=NOW + timedelta(seconds=30),
        **kwargs,
    )


def gateway_for(state="canceled", filled=7):
    """模拟 VN.py 队列只接收消息，显式安排回调是否成功。"""
    gateway = AccountGateway(SimpleNamespace(call=lambda fn: fn()), "QRS")
    gateway.exchange = Exchange.SMART
    gateway.session = SimpleNamespace(clock=SimpleNamespace(now=lambda: NOW))
    gateway.filled = defaultdict(Decimal)
    receipt = BrokerOrderStatus(
        order_id="ticket",
        request=intent("parent").to_broker_request(NOW),
        state=state,
        filled_quantity=filled,
    )
    gateway.restore({"ticket": receipt.model_dump(mode="json")})
    return gateway


def execution(key, qty):
    """保留同一原票，区分真实分笔。"""
    return BrokerStatementEntry(
        entry_id=key,
        occurred_at=NOW,
        kind="fill",
        currency="USD",
        cash_amount=-qty * 100,
        symbol="A",
        quantity=qty,
        price=100,
        commission=0,
        source="fixture",
        client_order_id="parent",
        order_id="ticket",
    )


def test_queued_trade_is_not_consumed():
    """缺少策略路由时即便入队也不能在检查点里出现已消费标记。"""
    host = gateway_for()
    queued = []
    host.on_trade = queued.append
    seen = set()
    with pytest.raises(ValueError, match="消费"):
        host.deliver([execution("one", 3)], seen, NOW, complete=False)
    assert queued and not seen and not host.filled


def test_duplicate_progress_and_late_read():
    """逐笔更新可重启，完整查询迟到和同一执行重复不会倒退。"""
    host = gateway_for()
    consumed = []

    def callback(trade):
        """只在成功返回后确认。"""
        consumed.append(trade.tradeid)
        trade.extra["consumed"] = True

    host.on_trade = callback
    seen = set()
    first, last = execution("one", 3), execution("two", 4)
    host.deliver([first, first], seen, NOW, complete=False)
    host.deliver([], seen, NOW, complete=True)
    assert host.filled == {"ticket": 3} and seen == {"one"}
    restored = gateway_for()
    restored.restore(
        {"ticket": host.tickets["ticket"].model_dump(mode="json")},
        progress=host.progress.copy(),
        seen=seen,
    )
    restored.on_trade = callback
    restored.deliver([first, last], seen, NOW, complete=True)
    assert consumed == ["one", "two"] and seen == set(consumed)
    assert restored.filled == {"ticket": 7}
    with pytest.raises(ValueError, match="冲突"):
        restored.deliver([execution("one", 4)], seen, NOW, complete=True)
    assert restored.filled == {"ticket": 7}


@pytest.mark.parametrize("action", ["cancel", "submit"])
def test_parent_cumulative_is_not_enough(action):
    """只等待数量依赖该票的后继。另一标的保持可推进。"""
    total = 7 if action == "cancel" else 18
    host = gateway_for("canceled" if action == "cancel" else "filled", total)
    ledger = WorkingInstructions({})
    parent = intent("parent")
    prerequisite = parent
    if action == "cancel":
        prerequisite = intent(
            "cancel", action="cancel", target_client_order_id="parent"
        )
    key = prerequisite.client_order_id
    dependent = intent("child", after_client_order_ids=(key,))
    other = intent("other", symbol="B")
    ledger.add([parent, prerequisite, dependent, other])
    ledger.done.update(parent="ticket")
    ledger.done[key] = "ticket"
    ledger.current["ticket"] = "parent"
    writes = []

    def submit(request, **kwargs):
        """记录实际放行顺序。"""
        writes.append(request.client_order_id)
        return BrokerOrderStatus(
            order_id=request.client_order_id, request=request, state="open"
        )

    host.session.submit_order = submit
    for n in [0, 3, total]:
        list(
            ledger.advance(
                host.session, host.tickets, {"A", "B"}, consumed={"ticket": n}
            )
        )
        assert writes == (["other", "child"] if n == total else ["other"])
