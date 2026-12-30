"""核对已撤订单的历史重播。历史和当前开放委托使用独立清单，变化只按新事实计算。"""

from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("vnpy_ib")
from ibapi.contract import Contract
from ibapi.order import Order

from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession


def sample():
    """构造同一客户可反复查询的模拟股票限价单。"""
    api = BrokerSession(
        IbkrConnectionConfig(
            environment="paper",
            account="DUTEST",
            client_id=8,
            host="localhost",
            port=7497,
        ),
        Queue(),
    )
    api.account_subscription_lease = Mock()
    api.client = Mock()
    api.owned[7] = "ref"
    contract = Contract()
    contract.conId, contract.symbol = 55, "TEST"
    contract.secType, contract.currency = "STK", "USD"
    order = Order()
    order.account, order.clientId, order.orderId = api.account, 8, 7
    order.orderRef, order.permId = "ref", 35
    order.action, order.orderType, order.tif = "BUY", "LMT", "DAY"
    order.totalQuantity, order.filledQuantity, order.lmtPrice = 22, 0, 10
    return api, contract, order


@pytest.mark.parametrize("finish_first", [True, False])
def test_cancelled_history_does_not_reopen_or_invalidate_every_read(finish_first):
    """上次撤单已终结。完成清单重播四次均不污染开放清单或持续作废快照。"""
    api, contract, order = sample()
    for trial in range(5):
        before = api.observation_generation
        request = api.begin_snapshot()
        api.values.update(
            {
                "AccountReady:": "true",
                "NetLiquidation:USD": "100",
                "AvailableFunds:USD": "60",
            }
        )
        if finish_first:
            api.openOrderEnd()
        api.completedOrder(contract, order, SimpleNamespace(status="Cancelled"))
        api.completedOrdersEnd()
        if not finish_first:
            api.openOrderEnd()
        api.ready.update(request.required)
        snapshot = api.poll_snapshot(request)
        assert snapshot["open_orders"] == []
        assert snapshot["completed_orders"][0]["status"] == "Cancelled"
        assert not api.open_orders
        assert api.terms[7]["status"] == "Cancelled"
        if trial:
            assert api.observation_generation == before
        else:
            assert api.observation_generation > before


def test_real_order_change_still_invalidates():
    """实际变更照常作废，冲突的永久编号拒绝，部分成交不可倒退。"""
    api, contract, order = sample()
    api.openOrder(7, contract, order, SimpleNamespace(status="Submitted"))
    api.openOrderEnd()
    before = api.observation_generation
    order.filledQuantity = 3
    api.completedOrder(contract, order, SimpleNamespace(status="Cancelled"))
    assert api.observation_generation > before and api.filled[7] == 3
    assert api.open_orders["8:7"]["status"] == "Submitted"
    before = api.observation_generation
    order.filledQuantity = 1
    api.completedOrder(contract, order, SimpleNamespace(status="Cancelled"))
    assert api.filled[7] == 3 and api.observation_generation == before
    order.permId = 36
    with pytest.raises(ValueError, match="permId"):
        api.completedOrder(contract, order, SimpleNamespace(status="Cancelled"))
    assert api.filled[7] == 3
    order.permId = 35
    order.lmtPrice = 10.5
    api.openOrder(7, contract, order, SimpleNamespace(status="Submitted"))
    assert api.observation_generation > before
