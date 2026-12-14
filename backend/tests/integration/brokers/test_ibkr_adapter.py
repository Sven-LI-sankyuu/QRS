"""核验标准 IBKR 适配器沿用原 VN.py 执行器并严格检查撤单归属。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qrs.brokers.contracts import BrokerOrderRequest
from qrs.data.instruments.subscription import InstrumentSubscription


def test_ibkr_order_mapping_uses_existing_executor():
    """原执行器分配券商票号和 orderRef，标准层不另建会话或订单实现。"""
    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig

    config = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=7497, client_id=17, account="DUFAKE"
    )
    from ibapi.contract import Contract

    contract = Contract()
    contract.conId, contract.symbol = 123, "TEST"
    instrument = InstrumentSubscription(
        instrument_id="TEST.SMART", con_id=123, symbol="TEST"
    )
    session = SimpleNamespace(
        clientid=17,
        orderid=40,
        account="DUFAKE",
        client=Mock(),
        qualify=Mock(return_value=(instrument, contract, [(0, 0.01)])),
        register_submission=Mock(),
        snapshot=Mock(return_value={"open_orders": []}),
    )
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

    adapter = IBKRBrokerAdapter(config, Mock(), Mock(), session=session)
    request = BrokerOrderRequest(
        client_order_id="ibkr-client",
        symbol="TEST",
        side="buy",
        quantity=2,
        order_type="limit",
        limit_price=99,
    )
    result = adapter.submit_order(request)
    assert result.order_id == "17:41"
    args = session.client.placeOrder.call_args.args
    assert args[0] == 41 and args[1] is contract
    assert args[2].account == "DUFAKE" and args[2].lmtPrice == 99
    assert args[2].totalQuantity == 2 and args[2].orderRef == request.client_order_id
    with pytest.raises(ValueError, match="已发送"):
        adapter.submit_order(request)
    assert session.client.placeOrder.call_count == 1
    with pytest.raises(ValueError, match="开放委托证据"):
        adapter.cancel_order(result.order_id)
    with pytest.raises(ValueError, match="客户号不符"):
        adapter.cancel_order("99:41")
    session.snapshot.return_value = {"open_orders": [{"order_id": 41, "client_id": 17}]}
    adapter.cancel_order(result.order_id)
    session.client.cancelOrder.assert_called_once()


@pytest.mark.parametrize("changes", [0, 1, 2])
def test_observation_rechecks_changes(changes):
    """原币查询期间的成交使整批失效，连续变化不能产生观察。"""
    from datetime import UTC, datetime
    from threading import Condition

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig

    config = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=7497, client_id=17, account="DUFAKE"
    )
    session = SimpleNamespace(
        condition=Condition(),
        observation_generation=0,
        execution_request=100,
        account_refreshing=False,
        transport_lost=False,
        failure=None,
        client=Mock(),
        register_submission=Mock(),
    )
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

    adapter = IBKRBrokerAdapter(config, Mock(), Mock(), session=session)

    def snapshot():
        """逐轮使用不同估值和请求编号。"""
        session.execution_request += 1
        time = datetime.now(UTC).isoformat()
        contract = dict(conId=1, symbol="TEST", currency="USD")
        return dict(
            execution_request=session.execution_request,
            started_at=time,
            completed_at=time,
            account_digest=config.account_digest,
            environment="paper",
            client_id=17,
            account=dict(
                currency="USD", equity=session.execution_request, available_funds=50
            ),
            account_values={"TotalCashValue:USD": 50},
            positions=[dict(contract=contract, quantity=2, average_cost=20)],
            portfolio=[
                dict(
                    contract=contract,
                    quantity=2,
                    unrealized_pnl=10,
                    market_price=25,
                    market_value=50,
                    received_at=time,
                )
            ],
            open_orders=[
                dict(
                    order_id=7,
                    order_ref="fixture",
                    client_id=17,
                    contract=contract,
                    order_type="LMT",
                    action="BUY",
                    quantity=4,
                    remaining_quantity=2,
                    limit_price=25,
                    time_in_force="DAY",
                    status="Submitted",
                )
            ],
        )

    def balances():
        """模拟原币现金返回前收到新的成交。"""
        if session.observation_generation < changes:
            session.observation_generation += 1
        return {"USD": 50}

    session.snapshot = Mock(side_effect=snapshot)
    session.cash_balances = balances
    if changes == 2:
        with pytest.raises(RuntimeError, match="连续"):
            adapter.observation_snapshot()
        session.register_submission.assert_not_called()
    else:
        account, positions, orders = adapter.observation_snapshot()
        assert account.equity == 101 + changes and account.cash == 50
        assert positions[0].quantity == 2 and positions[0].market_value == 50
        assert orders[0].order_id == "17:7" and orders[0].filled_quantity == 2
        session.register_submission.assert_called_once_with(7, "fixture")
    assert session.snapshot.call_count == min(changes + 1, 2)
    invalid = snapshot()
    invalid["account_digest"] = "different"
    session.snapshot.side_effect = lambda: invalid
    with pytest.raises(ValueError, match="身份"):
        adapter.observation_snapshot()


def test_late_end_and_partial_snapshot():
    """旧回报和旧请求均不能替当前查询完成，有缺项时禁止复制余额。"""
    import queue
    from datetime import UTC, datetime

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.ibkr_session import (
        AccountSnapshotRequest,
        BrokerSession,
    )

    config = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=7497, client_id=17, account="DUFAKE"
    )
    session = BrokerSession(config, queue.Queue())
    session.execution_request = 42
    session.account_refreshing = True
    session.execDetailsEnd(41)
    assert "executions" not in session.ready
    prior = AccountSnapshotRequest(datetime.now(UTC), 0, {"executions"}, 41)
    with pytest.raises(RuntimeError, match="过期"):
        session.poll_snapshot(prior)
    session.execDetailsEnd(42)
    assert "executions" in session.ready
    partial = AccountSnapshotRequest(
        datetime.now(UTC), 0, {"executions", "positions"}, 42
    )
    with pytest.raises(RuntimeError, match="缺少结束"):
        session._snapshot_result(partial)
    assert session.account_refreshing
