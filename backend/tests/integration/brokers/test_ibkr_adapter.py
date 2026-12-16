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


def test_cash_generation_isolation():
    """旧回调已到达但被阻塞在条件锁入口，新一轮不得接收旧现金或结束标记。"""
    import queue
    import threading
    from decimal import Decimal

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession

    config = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=7497, client_id=17, account="DUFAKE"
    )
    api = BrokerSession(config, queue.Queue())
    reached, release = threading.Event(), threading.Event()

    class Gate(threading.Condition):
        """只在旧轮回调尝试加锁时让出执行权。"""

        def __enter__(self):
            """让新轮替换缓冲后再放行旧回调。"""
            if threading.current_thread() is old:
                reached.set()
                assert release.wait(5)
            return super().__enter__()

    def late():
        """模拟旧轮迟到的完整现金行。"""
        api.accountUpdateMulti(first, api.account, "", "CashBalance", "777", "EUR")

    first = api.cash_summary_request + 1
    old = threading.Thread(target=late)
    api.condition = Gate()

    def respond(req, *args):
        """首次查询正常结束，次轮只有美元。"""
        if req == first:
            old.start()
            assert reached.wait(5)
        else:
            release.set()
            old.join(5)
            assert not old.is_alive()
            api.accountUpdateMultiEnd(first)
            api.error(first, 0, 200, "late error")
            assert first not in api.request_errors
            assert not api.failure
        api.accountUpdateMulti(req, api.account, "", "CashBalance", "100", "USD")
        api.accountUpdateMultiEnd(req)
        api.accountUpdateMultiEnd(req)
        api.accountUpdateMulti(req, api.account, "", "CashBalance", "101", "USD")

    api.client.reqAccountUpdatesMulti = respond
    api.client.cancelAccountUpdatesMulti = Mock()
    try:
        api.cash_balances()
        assert api.cash_balances() == {"USD": Decimal(100)}
        assert not any(k.startswith("cash_summary:") for k in api.ready)
        assert api.client.cancelAccountUpdatesMulti.call_count == 2
    finally:
        release.set()
        old.join(5)


@pytest.mark.parametrize("failure", ["identity", "timeout", "error", "cancel"])
def test_cash_request_boundary(failure):
    """核对超时、错户和错误隔离，取消异常要求另行核验。"""
    import queue

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession

    api = BrokerSession(
        IbkrConnectionConfig(
            environment="paper",
            host="127.0.0.1",
            port=7497,
            client_id=17,
            account="DUFAKE",
        ),
        queue.Queue(),
    )

    def respond(req, *args):
        """每次使用真实请求编号，核验上一轮结束回调无效。"""
        api.accountUpdateMultiEnd(req - 1)
        if failure == "error":
            api.error(req, 0, 200, "error")
        if failure == "timeout":
            return
        api.accountUpdateMulti(
            req,
            "OTHER" if failure == "identity" else api.account,
            "",
            "CashBalance",
            "100",
            "USD",
        )
        api.accountUpdateMultiEnd(req)

    wait = api.wait_for
    api.wait_for = lambda required, deadline: wait(required, 0)
    api.client.reqAccountUpdatesMulti = respond
    api.client.cancelAccountUpdatesMulti = Mock(
        side_effect=OSError() if failure == "cancel" else None
    )
    with pytest.raises(
        {"cancel": RuntimeError, "timeout": TimeoutError}.get(failure, ValueError)
    ):
        api.cash_balances()
    assert not api.ready and api.cash_active is None
    if failure == "cancel":
        assert api.failure
    else:
        failure = None
        for _ in range(50):
            assert api.cash_balances() == {"USD": 100}
        assert not api.ready and not api.request_errors


@pytest.mark.parametrize(
    "scenario",
    [
        "read",
        "reconnect",
        "once",
        "denied",
        "identity",
        "exhausted",
        "unknown",
        "budget",
    ],
)
def test_observer_recovery_budget(tmp_path, scenario):
    """同一轮失败共用一个时钟，身份改变、单次模式和不明错误都不能继续。"""
    from datetime import UTC, datetime

    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
    from qrs.io import read_json

    runtime = object.__new__(BrokerDeploymentSession)
    runtime.manifest = config = Mock(
        deployment_id="sample", release_id="watch", observation_only=True
    )
    config.execution_policy.allow_order_submission = False
    config.observation.poll_seconds = 15
    config.broker.headless = None
    runtime.registry = Mock()
    runtime.registry.directory.return_value = tmp_path
    runtime.settings = None
    runtime.database = tmp_path / "test"
    runtime.clock = Mock()
    runtime.clock.now.return_value = datetime.now(UTC)
    runtime.broker = first = Mock()
    first.observation_recovery.return_value = {
        "unknown": None,
        "identity": "reconnect",
        "reconnect": "reconnect",
    }.get(scenario, "read")
    config.create_broker.return_value.same_observer.return_value = (
        scenario != "identity"
    )
    runtime._retry_allowed = Mock(return_value=scenario != "denied")
    runtime.connect = Mock()
    runtime.disconnect = Mock()
    result = {"account": {"observed_at": runtime.clock.now().isoformat()}}
    runtime.observe = Mock(
        side_effect=[TimeoutError()]
        * (12 if scenario in {"budget", "exhausted"} else 1)
        + [result]
    )
    waits = []

    def stop(value):
        """首份完整结果结束演练。"""
        assert value == result
        raise InterruptedError

    with pytest.raises(
        InterruptedError
        if scenario in {"read", "reconnect"}
        else PermissionError
        if scenario == "identity"
        else RuntimeError
        if scenario == "budget"
        else TimeoutError
    ):
        runtime.run_observer(
            stop,
            once=scenario == "once",
            wait=waits.append,
            monotonic=lambda: sum(waits) * (8 if scenario == "budget" else 1),
        )
    runtime.disconnect.assert_called_once()
    assert runtime.connect.call_count == 1 + (scenario == "reconnect")
    assert len(waits) == {
        "read": 1,
        "reconnect": 1,
        "identity": 1,
        "exhausted": 9,
        "budget": 2,
    }.get(scenario, 0)
    if waits:
        value = read_json(tmp_path / "observation-attempts/watch.json")
        assert value["state"] == (
            "exhausted"
            if scenario in {"exhausted", "budget", "identity"}
            else "observed"
        )
    first.submit.assert_not_called()
    first.cancel.assert_not_called()


def test_client_id_busy_during_verified_reconnect(tmp_path):
    """只在已核验的持续观察内重试握手冲突，重用原客户号和总预算。"""
    from datetime import UTC, datetime

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
    from qrs.io import read_json

    def adapter():
        """使用真实适配器和回调，不建立网络连接。"""
        return IBKRBrokerAdapter(
            config=dict(
                environment="paper",
                host="127.0.0.1",
                port=7497,
                client_id=17,
                account="DUFAKE",
            ),
            allow_orders=False,
        )

    runtime = object.__new__(BrokerDeploymentSession)
    runtime.manifest = config = Mock(
        deployment_id="sample", release_id="watch", observation_only=True
    )
    config.execution_policy.allow_order_submission = False
    config.broker.headless = None
    runtime.registry = Mock()
    runtime.registry.directory.return_value = tmp_path
    runtime.settings = None
    runtime.database = tmp_path / "test"
    runtime.clock = Mock()
    runtime.clock.now.return_value = datetime.now(UTC)
    first, busy, restored = adapter(), adapter(), adapter()
    runtime.broker = first
    config.create_broker.side_effect = [busy, restored]
    runtime._retry_allowed = Mock(return_value=True)
    runtime.disconnect = Mock()
    waits = []
    failure = TimeoutError()
    first.session.snapshot_failure = failure

    def handshake():
        """同号握手遭网关拒绝后，旧会话无法伪装成新观察。"""
        if runtime.broker is busy:
            busy.session.error(-1, 0, 326, "in use")
            busy.session.wait_for({"identity"}, 0)

    runtime.connect = Mock(side_effect=handshake)
    runtime.observe = Mock(
        side_effect=[
            failure,
            {"account": {"observed_at": runtime.clock.now().isoformat()}},
        ]
    )
    with pytest.raises(InterruptedError):
        runtime.run_observer(
            Mock(side_effect=InterruptedError),
            wait=waits.append,
            monotonic=lambda: sum(waits),
        )
    assert runtime.broker is restored and waits == [30, 30]
    assert all(
        x.session.clientid == 17 and not x.allow_orders for x in (first, busy, restored)
    )
    result = read_json(tmp_path / "observation-attempts/watch.json")
    assert result["state"] == "observed" and result["attempts"] == 2


@pytest.mark.parametrize(
    "case",
    ["trading", "wrong_request", "prior_failure", "connected", "different_error"],
)
def test_client_id_conflict_outside_reconnect(case):
    """有发送权、已握手、不同请求及先前错误均不转为客户号等待。"""
    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

    broker = IBKRBrokerAdapter(
        config=dict(
            environment="paper",
            host="127.0.0.1",
            port=7497,
            client_id=17,
            account="DUFAKE",
        ),
        allow_orders=case == "trading",
    )
    if case != "trading":
        broker.begin_observation()
    api = broker.session
    if case == "prior_failure":
        api.fail("account mismatch")
    if case == "connected":
        api.mark("identity")
    api.error(1 if case == "wrong_request" else -1, 0, 326, "in use")
    error = RuntimeError("other" if case == "different_error" else api.failure)
    assert broker.observation_recovery(error) is None
