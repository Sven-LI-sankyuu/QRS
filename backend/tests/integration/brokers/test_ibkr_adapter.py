"""核验标准 IBKR 适配器沿用原 VN.py 执行器并严格检查撤单归属。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qrs.brokers.contracts import BrokerOrderRequest
from qrs.data.instruments.subscription import InstrumentSubscription


def test_gateway_without_host_launcher(tmp_path, monkeypatch):
    """仅安装源码时不能把缺失的运维脚本报告成启动成功，也不运行工作区文件。"""
    from qrs.brokers.adapters.ibkr import gateway_login
    from qrs.config import Settings

    root = tmp_path / "workspace"
    fake = root / "scripts/operations/start-ibkr-gateway.sh"
    fake.parent.mkdir(parents=True)
    fake.touch()
    installation = root / ".runtime/ibkr"
    monkeypatch.setattr(
        gateway_login, "_resources", lambda _: (installation, installation)
    )
    monkeypatch.setattr(
        gateway_login,
        "get_settings",
        lambda: Settings(tmp_path / "backend", root / "storage"),
    )
    spawn = Mock()
    monkeypatch.setattr(gateway_login.subprocess, "Popen", spawn)
    result = gateway_login._start_gateway(
        SimpleNamespace(display=777, host="127.0.0.1", port=0, profile_id="sample")
    )
    assert (result.status, result.action, result.reason) == (
        "manual_required",
        "none",
        "gateway_launcher_unavailable",
    )
    spawn.assert_not_called()
    assert not installation.exists()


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


@pytest.mark.parametrize(
    ("changes", "recent_fill", "valuation"),
    [
        (n, recent, False)
        for n, recent in ((0, False), (1, False), (2, False), (2, True), (3, True))
    ]
    + [(1, False, True), (1, True, True), (2, True, True), (3, True, True)],
)
@pytest.mark.parametrize("poll", [False, True])
def test_observation_rechecks_changes(changes, poll, recent_fill, valuation):
    """原币查询期间发生变化或持仓早于估值抵达须丢弃本批，始终不齐时不发布观察。"""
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
                    quantity=0
                    if valuation and session.execution_request <= 100 + changes
                    else 2,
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
        if not valuation and session.observation_generation < changes:
            session.observation_generation += 1
        return {"USD": 50}

    session.snapshot = Mock(side_effect=snapshot)
    session.cash_balances = balances

    def collect():
        """第一轮返回尚未收齐，第二轮提交同一请求的全部回执。"""
        yield None
        yield session.snapshot()

    session.collect_snapshot = collect

    def observe():
        """两条路径必须执行相同的身份、完整性与期间失效检查。"""
        if not poll:
            return adapter.observation_snapshot()
        rows = adapter.poll_observation()
        assert next(rows) is None
        result = next(rows)
        while result is None:
            import time

            time.sleep(0.01)
            result = next(rows)
        view, proof = result
        assert proof["request"] == session.execution_request and proof["executions"]
        return view

    if recent_fill:
        import time

        session.last_new_fill_at = time.monotonic()
    maximum = 3 if recent_fill else 2
    if changes >= maximum:
        with pytest.raises(RuntimeError, match="连续"):
            observe()
        session.register_submission.assert_not_called()
    else:
        account, positions, orders = observe()
        assert account.equity == 101 + changes and account.cash == 50
        assert positions[0].quantity == 2 and positions[0].market_value == 50
        assert orders[0].order_id == "17:7" and orders[0].filled_quantity == 2
        session.register_submission.assert_not_called()
    assert session.snapshot.call_count == min(changes + 1, maximum)
    invalid = snapshot()
    invalid["account_digest"] = "different"
    session.snapshot.side_effect = lambda: invalid
    with pytest.raises(ValueError, match="身份"):
        observe()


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


def test_idle_decision_commits_one_generation():
    """没有在途委托的单轮决策只读一次整户，一旦订单变化就拒绝原证据。"""
    import queue
    from datetime import UTC, datetime, timedelta
    from threading import Condition

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.data.instruments.clock import SystemClock

    config = IbkrConnectionConfig(
        environment="paper", account="DUFAKE", client_id=9, host="localhost", port=7497
    )
    api = SimpleNamespace(
        condition=Condition(),
        observation_generation=0,
        execution_request=41,
        output=queue.Queue(),
        account_refreshing=False,
        transport_lost=False,
        failure=None,
        client=Mock(),
    )
    adapter = IBKRBrokerAdapter(config, session=api, execution_timezone="UTC")

    def snapshot():
        """包含执行结束屏障与同一请求所属的实际成交。"""
        api.execution_request += 1
        at = datetime.now(UTC)
        return dict(
            execution_request=api.execution_request,
            started_at=at.isoformat(),
            completed_at=at.isoformat(),
            account_digest=config.account_digest,
            environment="paper",
            client_id=9,
            account=dict(currency="USD", equity=100, available_funds=80),
            account_values={"TotalCashValue:USD": 80},
            positions=[],
            portfolio=[],
            open_orders=[],
            executions=[
                dict(
                    broker_time=at.strftime("%Y%m%d-%H:%M:%S"),
                    client_id=9,
                    order_id=1,
                    order_ref="known",
                    contract=dict(secType="STK", symbol="TEST", currency="USD"),
                    side="BOT",
                    quantity=1,
                    price="20",
                    exec_id="known-fill",
                )
            ],
        )

    api.snapshot = Mock(side_effect=snapshot)
    api.cash_balances = Mock(return_value={"USD": 80})
    batch, until, entries = adapter.decision_batch(
        datetime.now(UTC) - timedelta(seconds=10), SystemClock()
    )
    assert api.snapshot.call_count == api.cash_balances.call_count == 1
    assert batch[0].equity == 100 and len(entries) == 1 and entries[0].price == 20
    assert entries[0].occurred_at <= until
    proof = adapter.take_observation_proof(batch)
    assert (
        proof["request"] == 42
        and proof["executions"]
        and proof["currencies"] == ["USD"]
    )
    assert adapter.take_observation_proof(batch) is None
    adapter.require_portfolio_current()
    check = adapter.submission_guard()
    check()
    api.observation_generation += 1
    with pytest.raises(RuntimeError, match="风控期间"):
        check()
    with pytest.raises(RuntimeError, match="截面"):
        adapter.require_portfolio_current()
    adapter.observation_snapshot()
    assert api.snapshot.call_count == 2
    with pytest.raises(RuntimeError):
        adapter.require_portfolio_current()


def test_cooperative_wait_and_cash_barrier():
    """等候账户回报时可消费行情，重入整户及旧请求均失败，真实原币已结算额不混同总额。"""
    import queue
    import time
    from datetime import UTC, datetime

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.accounts.read_timing import read_scope
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.ibkr_session import (
        AccountSnapshotRequest,
        BrokerSession,
    )

    config = IbkrConnectionConfig(
        environment="paper", account="DUFAKE", client_id=9, host="localhost", port=7497
    )
    api = BrokerSession(config, queue.Queue())
    api.execution_request = 41
    api.account_refreshing = True
    api._snapshot_result = Mock(return_value={"execution_request": 41})
    request = AccountSnapshotRequest(
        datetime.now(UTC), time.monotonic() + 1, {"executions"}, 41
    )

    def advance(now):
        """只发回已存在请求的回报，未获得新连接或交易能力。"""
        assert now >= request.started
        with pytest.raises(RuntimeError, match="重叠"):
            api.begin_snapshot()
        api.execDetailsEnd(40)
        assert "executions" not in api.ready
        api.execDetailsEnd(41)

    assert api._cooperate(request, advance) == {"execution_request": 41}
    api.account_refreshing = False
    api.client.reqAccountUpdatesMulti = Mock()
    api.client.cancelAccountUpdatesMulti = Mock()

    def finish(now):
        """余额先后到达，只有同一请求的结束屏障可以放行。"""
        req = api.cash_active
        for key, val in (("CashBalance", "200"), ("SettledCash", "100")):
            api.accountUpdateMulti(req, api.account, "", key, val, "USD")
        api.accountUpdateMultiEnd(req)

    with read_scope({}, finish):
        assert api.cash_balances(with_settled=True) == ({"USD": 200}, {"USD": 100})
    assert api.client.reqAccountUpdatesMulti.call_count == 1


def test_qualified_equity_ladder_is_shared_by_observer_and_sender():
    """两条入口保留完整券商阶梯，跨价格分段仍按声明方向舍入。"""
    from decimal import ROUND_DOWN, ROUND_UP, Decimal

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

    raw = InstrumentSubscription(instrument_id="TEST.SMART", con_id=123, symbol="TEST")
    session = SimpleNamespace(
        read_only_observer=True,
        qualify=Mock(
            return_value=(raw, SimpleNamespace(conId=123), [(0, 0.0001), (1, 0.01)])
        ),
    )
    adapter = SimpleNamespace(
        allow_orders=False,
        session=session,
        specs={},
        instruments={},
        executor=SimpleNamespace(contracts={}, price_rules={}),
    )
    verified = IBKRBrokerAdapter.verify_observation_instrument(adapter, "TEST")
    spec = IBKRBrokerAdapter.symbol_spec(adapter, "TEST")
    assert adapter.instruments["TEST"] == verified and spec.price_tick == Decimal(
        ".0001"
    )
    assert verified.round_price(".99999", rounding=ROUND_UP) == 1
    assert verified.round_price("1.004", rounding=ROUND_DOWN) == 1
    assert verified.round_price("1.004", rounding=ROUND_UP) == Decimal("1.01")
    with pytest.raises(ValueError, match="阶梯"):
        raw.with_market_rule([(1, 0.01), (0, 0.0001)])


def test_snapshot_burst_is_bounded(monkeypatch):
    """首轮失效后合并同一波变化，持续变化或掉线时拒绝重读。"""
    from threading import Condition

    pytest.importorskip("vnpy_ib")
    from qrs.brokers.adapters.ibkr import adapter

    clock = [0.0]
    monkeypatch.setattr(adapter, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    session = SimpleNamespace(
        condition=Condition(),
        failure=None,
        transport_lost=False,
        account_refreshing=False,
        observation_generation=0,
        client=Mock(),
    )
    broker = SimpleNamespace(session=session)
    wait = adapter.IBKRBrokerAdapter._settling(broker, session)
    assert next(wait) == pytest.approx(0.1)
    session.observation_generation += 1
    clock[0] = 0.09
    assert next(wait) == pytest.approx(0.1)
    clock[0] = 0.2
    assert list(wait) == []
    wait = adapter.IBKRBrokerAdapter._settling(broker, session)
    for i in range(5):
        clock[0] = 0.2 + 0.09 * i
        session.observation_generation += 1
        assert 0 < next(wait) <= 0.101
    clock[0] = 0.61
    with pytest.raises(RuntimeError, match="持续变化"):
        next(wait)
    session.transport_lost = True
    with pytest.raises(RuntimeError, match="连接"):
        next(adapter.IBKRBrokerAdapter._settling(broker, session))


def test_push_generation_and_final_guard(tmp_path):
    """主动回报打断最终发送，重复、过期请求与无关账户均不能重复消费。"""
    import queue

    from ibapi.contract import Contract
    from ibapi.execution import Execution

    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
    from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession

    cfg = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=1, client_id=2, account="DUFIXTURE"
    )
    api = BrokerSession(cfg, queue.Queue())
    api.client = Mock()
    api.client.isConnected.return_value = True
    adapter = IBKRBrokerAdapter(cfg, session=api, execution_timezone="UTC")
    api.register_submission(7, "original")
    api.execution_request = 17
    contract = Contract()
    contract.conId, contract.symbol, contract.secType, contract.currency = (
        1,
        "A",
        "STK",
        "USD",
    )
    e = Execution()
    e.acctNumber, e.execId, e.orderRef = api.account, "exec", "original"
    e.orderId, e.permId, e.clientId = 7, 777, 2
    e.shares, e.price, e.side, e.time = 1, 10, "BOT", "20261209-14:30:00"
    guard = adapter.submission_guard()
    api.execDetails(16, contract, e)
    assert (16, "exec") in api.late_execution_requests and not api.executions
    guard()
    api.execDetails(-1, contract, e)
    with pytest.raises(RuntimeError, match="账户状态发生变化"):
        guard()
    second = adapter.submission_guard()
    api.execDetails(17, contract, e)
    assert api.execution_origins["exec"][0] == -1 and len(api.executions) == 1
    e.acctNumber, e.execId = "DUOTHER", "foreign"
    api.execDetails(-1, contract, e)
    second()
    assert len(api.executions) == 1
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime

    from qrs.brokers.contracts import BrokerOrderStatus

    database = tmp_path / "active.db"
    clock = SimpleNamespace(now=lambda: datetime(2026, 12, 9, 14, 31, tzinfo=UTC))
    adapter.native.bind_history(database, clock)
    adapter.instruments["A"] = SimpleNamespace(con_id=1)
    req = BrokerOrderRequest(
        client_order_id="original",
        symbol="A",
        quantity=2,
        side="buy",
        order_type="market",
    )
    ticket = BrokerOrderStatus(order_id="2:7", request=req, state="open")
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE TABLE broker_statement_entries(id PRIMARY KEY, body,recorded_at)"
        )
        db.execute(
            "CREATE TABLE broker_submissions(client_id PRIMARY KEY,request,result)"
        )
        db.execute(
            "INSERT INTO broker_submissions VALUES(?,?,?)",
            ("original", req.model_dump_json(), ticket.model_dump_json()),
        )
    adapter.native.history.read = Mock(side_effect=AssertionError("历史查询不应先行"))
    fills = adapter.confirmed_executions({"2:7": ticket}, set())
    assert len(fills) == 1 and fills[0].quantity == 1 and fills[0].price == 10
    assert not adapter.confirmed_executions({"2:7": ticket}, {fills[0].entry_id})
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT id FROM broker_statement_entries").fetchall() == [
            (fills[0].entry_id,)
        ]
    api.verified_orders[7] = 778
    with pytest.raises(ValueError, match="永久编号"):
        adapter.confirmed_executions({"2:7": ticket}, set())
    e.acctNumber, e.execId, e.price = api.account, "exec", 11
    with pytest.raises(RuntimeError, match="冲突"):
        api.execDetails(17, contract, e)
