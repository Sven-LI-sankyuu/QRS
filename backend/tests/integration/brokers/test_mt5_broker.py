"""用假官方后端驱动真实环回 HTTP，验证鉴权、账户和魔术号交易隔离。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import requests
from support.broker_fixtures import FakeMT5
from support.mt5_bridge import TOKEN

from qrs.brokers.adapters.mt5.adapter import BridgeTransportError, MT5Broker
from qrs.brokers.adapters.mt5.bridge_server import BridgeBackend, create_server
from qrs.brokers.contracts import BrokerOrderRequest


def order(**changes):
    """构造符合最小手数和步长的市场订单。"""
    return BrokerOrderRequest(
        client_order_id="mt5-test",
        symbol="TEST",
        side="buy",
        quantity="0.1",
        order_type="market",
        **changes,
    )


def test_mt5_auth_magic_queries_and_statement(bridge):
    """错误令牌被拒绝，持仓与成交隔离，账户入金明确标记整账户来源。"""
    broker, fake, url, _ = bridge
    assert requests.get(url + "/health", timeout=1).status_code == 403
    headers = {"X-QRS-Bridge-Token": TOKEN}
    assert (
        requests.get(url + "/health", headers=headers, timeout=1).json()["magic"] == 71
    )
    assert broker.capabilities().account_mode == "hedging"
    assert [p.position_id for p in broker.positions()] == ["1"]
    assert [o.order_id for o in broker.open_orders()] == ["11"]
    assert broker.open_orders()[0].filled_quantity == Decimal("0.1")
    assert broker.symbol_spec("TEST").filling_modes == (1,)
    assert broker.symbol_spec("TEST").contract_size == 100
    start, end = (
        datetime.now(UTC) - timedelta(minutes=1),
        datetime.now(UTC) + timedelta(minutes=1),
    )
    entries = broker.fetch_statement_entries(start, end)
    assert [e.entry_id for e in entries] == ["21", "23"]
    assert entries[0].cash_amount == Decimal("6.5")
    assert entries[0].commission == Decimal("1.5") and entries[0].swap == -2
    assert entries[1].cash_amount == 1000 and entries[1].source == "mt5_account"
    rows = requests.get(
        url + "/history/orders",
        params={"start": start.isoformat(), "end_exclusive": end.isoformat()},
        headers=headers,
        timeout=1,
    ).json()["result"]
    assert [r["ticket"] for r in rows] == [11]
    broker.cancel_order("11")
    assert fake.sent[-1] == {"action": 8, "order": 11, "magic": 71}
    with pytest.raises(PermissionError):
        broker.cancel_order("12")


def test_mt5_send_steps_filling_and_server_validation(bridge):
    """校验手数步长、填充位掩码转换和服务端原生字段拦截。"""
    broker, fake, url, _ = bridge
    with pytest.raises(ValueError, match="invalid_volume_step"):
        broker.submit_order(order().model_copy(update={"quantity": Decimal("0.15")}))
    assert fake.sent == []
    result = broker.submit_order(order())
    assert result.state == "filled" and result.filled_quantity == Decimal("0.1")
    assert fake.sent[-1]["type_filling"] == 1
    assert fake.sent[-1]["magic"] == 71
    payload = order().model_dump(mode="json")
    payload["magic"] = 99
    response = requests.post(
        url + "/order/send",
        json=payload,
        headers={"X-QRS-Bridge-Token": TOKEN},
        timeout=1,
    )
    assert response.status_code == 400
    assert len(fake.sent) == 1


def test_mt5_netting_mixed_ownership_rejected(bridge):
    """净额账户不能对另一个 magic 的同标的持仓交易。"""
    broker, fake, _, _ = bridge
    fake.mode = 0
    assert broker.account_snapshot().account_mode == "netting"
    with pytest.raises(PermissionError):
        broker.submit_order(order())
    assert fake.sent == []
    fake.positions = [fake.positions[0]]
    fake.deals[1]["position_id"] = 1
    with pytest.raises(requests.HTTPError):
        broker.positions()


def test_netting_volume_requires_matching_deals(bridge):
    """仅有同标识的末笔成交不足以证明净额仓位的数量来源。"""
    broker, fake, _, _ = bridge
    fake.mode = 0
    fake.positions = fake.positions[:1]
    fake.orders.clear()
    fake.deals = fake.deals[:1]
    assert broker.risk_inventory()[0][0].quantity == Decimal("0.2")
    with pytest.raises(requests.HTTPError):
        broker.positions()
    fake.deals.append(dict(fake.deals[0], ticket=24, type=0, volume=0.3))
    assert broker.positions()[0].quantity == Decimal("0.2")
    assert not fake.sent


def test_mt5_hedging_close_requires_owned_position(bridge):
    """对冲平仓必须引用本 magic 的仓位，不能反向开新仓代替平仓。"""
    broker, fake, _, _ = bridge
    request = order().model_copy(
        update={"side": "sell", "reduce_only": True, "position_id": "1"}
    )
    assert broker.submit_order(request).state == "filled"
    assert fake.sent[-1]["position"] == 1
    with pytest.raises(PermissionError):
        broker.submit_order(request.model_copy(update={"position_id": "2"}))
    assert len(fake.sent) == 1


def test_mt5_terminal_account_and_readonly_gates(bridge):
    """终端切换账户或桥接只读时，旧客户端不能继续下单。"""
    broker, fake, _, backend = bridge
    backend.allow_orders = False
    with pytest.raises(PermissionError):
        broker.submit_order(order())
    backend.allow_orders = True
    fake.login = 777
    with pytest.raises(requests.HTTPError):
        broker.account_snapshot()
    assert fake.sent == []


def test_mt5_paper_cannot_connect_live_terminal(bridge):
    """真实账户即便编号相同，模拟部署也不能继续读取或交易。"""
    broker, fake, _, _ = bridge
    fake.trade_mode = 2
    with pytest.raises(requests.HTTPError):
        broker.account_snapshot()
    with pytest.raises(ValueError, match="实盘未授权"):
        MT5Broker("http://127.0.0.1:34567", TOKEN, 71, 12345, environment="live")


def test_mt5_write_timeout_is_not_retried(monkeypatch):
    """未知写入结果只发送一次并锁定连接，健康输出无令牌。"""
    broker = MT5Broker(
        "http://127.0.0.1:34567", TOKEN, 71, 12345, expected_server="Demo-A"
    )
    calls = []

    def timeout(*args, **kwargs):
        """模拟券商收到请求之后连接超时。"""
        calls.append(args)
        raise requests.Timeout("sensitive-token")

    monkeypatch.setattr(broker.session, "request", timeout)
    with pytest.raises(BridgeTransportError) as error:
        broker._rpc("/order/send", {}, write=True)
    assert error.value.outcome_unknown and len(calls) == 1
    assert broker.health().state == "circuit_open"
    assert "sensitive" not in broker.health().model_dump_json()
    with pytest.raises(BridgeTransportError):
        broker.connect()


def test_mt5_nonloopback_server_and_client_rejected():
    """服务端和客户端共同拒绝对外监听或远程连接。"""
    with pytest.raises(ValueError):
        MT5Broker("http://example.com:1234", TOKEN, 71, 12345, expected_server="Demo-A")
    with pytest.raises(ValueError):
        create_server(
            BridgeBackend(FakeMT5(), 71, 12345, expected_server="Demo-A"),
            TOKEN,
            host="0.0.0.0",
        )


def test_risk_inventory_requires_account_coverage(bridge):
    """本策略标签以外的活动仓位和委托不能从整账户门禁消失。"""
    broker, fake, _, _ = bridge
    positions, orders = broker.risk_inventory()
    assert [p.position_id for p in positions] == ["1", "2"]
    assert [o.order_id for o in orders] == ["11", "12"]
    assert [p.position_id for p in broker.positions()] == ["1"]
    assert [o.order_id for o in broker.open_orders()] == ["11"]


def test_server_clock_limited_to_verified_interval():
    """服务器钟面经实测偏移映射到 UTC，证据到期须重新核验。"""
    start = datetime(2026, 4, 8, tzinfo=UTC)
    end = start + timedelta(days=1)
    fake = FakeMT5()
    bridge = BridgeBackend(
        fake,
        71,
        fake.login,
        expected_server=fake.server,
        server_clock=dict(
            valid_from=start.isoformat(),
            valid_until=end.isoformat(),
            offset_seconds=7200,
        ),
    )
    raw = int((start + timedelta(hours=2)).timestamp() * 1000)
    row = bridge.utc_record({"time_msc": raw, "time": raw // 1000})
    assert (
        row["time_msc"] == int(start.timestamp() * 1000)
        and row["server_time_msc"] == raw
    )
    with pytest.raises(ValueError, match="unverified_server_clock_interval"):
        bridge.utc_record({"time_msc": raw + 86400000})


def test_read_only_cancellation_and_positive_order_reconciliation(bridge):
    """按原单核对全部成交，身份冲突或零记录均不能伪造回执。"""
    broker, fake, _, backend = bridge
    before = datetime.now(UTC) - timedelta(minutes=1)
    end = before + timedelta(minutes=2)
    pending = fake.orders[0]
    pending.update(time_setup_msc=fake.now_ms, state=3)
    request = broker.open_orders()[0].request
    fake.deals[0].update(type=0, order=11)
    status = broker.lookup_submission(request, before, end)
    assert (status.order_id, status.state, status.filled_quantity) == (
        "11",
        "partially_filled",
        Decimal(".1"),
    )
    assert status.average_price == 101 and not fake.sent
    assert (
        broker.lookup_submission(
            request.model_copy(update={"client_order_id": "absent"}), before, end
        )
        is None
    )
    with pytest.raises(ValueError, match="账本不符"):
        broker.lookup_submission(
            request.model_copy(update={"quantity": Decimal("1")}), before, end
        )
    backend.allow_orders = False
    with pytest.raises(PermissionError):
        broker.cancel_order("11")
    assert not fake.sent


def test_bridge_history_gap_is_not_a_generic_bad_request(bridge):
    """合法终点、跨窗一秒、左侧越界及普通参数错误走同一个真实桥接。"""
    from qrs.brokers.contracts import HistoryClockGap

    broker, fake, _, backend = bridge
    left = datetime(2026, 1, 1, tzinfo=UTC)
    right = left + timedelta(days=1)
    backend.clock_window = (left, right, timedelta(hours=2))
    fake.deals.clear()
    fake.orders.clear()
    for path in ("/history/orders", "/history/deals"):

        def read(start, end, path=path):
            """使用原适配器发送只读半开区间。"""
            return broker._rpc(
                path, dict(start=start.isoformat(), end_exclusive=end.isoformat())
            )

        assert read(left, right) == []
        with pytest.raises(HistoryClockGap) as failure:
            read(left, right + timedelta(seconds=1))
        assert failure.value.gap == (right, right + timedelta(seconds=1))
        with pytest.raises(HistoryClockGap) as failure:
            read(left - timedelta(seconds=1), right + timedelta(days=1))
        assert failure.value.gap == (left - timedelta(seconds=1), left)
        with pytest.raises(requests.HTTPError):
            read(right, left)
    assert not fake.sent


def test_netting_foreign_orders_and_unsupported_exit(bridge):
    """其他标识的同品种挂单足以阻止净额写入，止损和原子替换始终在桥前拒绝。"""
    broker, fake, _, _ = bridge
    fake.positions.clear()
    fake.mode = 0
    assert not broker.positions()
    assert len(broker.open_orders()) == 1 and len(fake.orders) == 2
    with pytest.raises(PermissionError):
        broker.submit_order(order())
    for change in (
        dict(order_type="stop", stop_price=Decimal("95")),
        dict(replaces_order_id="11"),
    ):
        with pytest.raises(ValueError, match="unsupported_order_capability"):
            broker.submit_order(order().model_copy(update=change))
    assert not fake.sent


def test_bridge_average_cross_and_ticket(bridge, monkeypatch):
    """两个和三个收盘价的均线上穿买入、下穿平原票，完整走本地 HTTP。"""
    broker, fake, _, _ = bridge
    fake.positions.clear()
    fake.orders.clear()
    fake.deals.clear()
    spec = broker.symbol_spec("TEST")
    assert (spec.volume_min, spec.volume_step, spec.contract_size) == (
        Decimal(".1"),
        Decimal(".1"),
        100,
    )
    closes = [103, 102, 100, 105, 104, 97]
    previous = None
    total = Decimal(0)
    for index in range(2, len(closes)):
        delta = 3 * sum(closes[index - 1 : index + 1]) - 2 * sum(
            closes[index - 2 : index + 1]
        )
        if previous is not None and (previous <= 0 < delta or previous >= 0 > delta):
            closing = delta < 0
            price = closes[index]
            monkeypatch.setattr(
                fake,
                "symbol_info_tick",
                lambda symbol, price=price: dict(
                    bid=price, ask=price + 0.01, time_msc=fake.now_ms
                ),
            )
            request = BrokerOrderRequest(
                client_order_id=f"cross-{index}",
                symbol="TEST",
                side="sell" if closing else "buy",
                quantity=".1",
                order_type="market",
                reduce_only=closing,
                position_id="73" if closing else None,
            )
            result = broker.submit_order(request)
            assert result.state == "filled" and result.filled_quantity == Decimal(".1")
            native = fake.sent[-1]
            assert (
                native["type"] == int(closing)
                and native["volume"] == 0.1
                and native["magic"] == 71
            )
            if closing:
                assert native["position"] == 73
                fake.positions.clear()
            else:
                assert "position" not in native
                fake.positions.append(
                    dict(
                        ticket=73,
                        identifier=73,
                        magic=71,
                        symbol="TEST",
                        type=0,
                        volume=0.1,
                        price_open=105.01,
                        profit=0,
                    )
                )
            assert result.average_price == Decimal(
                str(price if closing else price + 0.01)
            )
            total += (
                result.average_price
                * result.filled_quantity
                * spec.contract_size
                * (1 if closing else -1)
            )
        previous = delta
    assert len(fake.sent) == 2 and not broker.positions() and total == Decimal("-80.1")


def timed_session(broker, fake, tmp_path):
    """用独立账户账本提交带有效窗口的原票退出。"""
    from qrs.brokers.orders.intent import OrderIntent
    from qrs.brokers.orders.session import AccountOrderSession
    from qrs.brokers.risk.limits import AccountRiskLimits
    from qrs.brokers.risk.stop import KillSwitchStore
    from qrs.data.instruments.clock import SystemClock

    fake.positions = fake.positions[:1]
    fake.orders.clear()
    now = datetime.now(UTC)
    intent = OrderIntent(
        client_order_id="protocol",
        symbol="TEST",
        side="sell",
        quantity=".1",
        order_type="market",
        position_id="1",
        reduce_only=True,
        effective_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(seconds=60),
    )
    session = AccountOrderSession(
        broker,
        clock=SystemClock(),
        limits=AccountRiskLimits(max_order_notional=5000),
        kill_switch=KillSwitchStore(tmp_path / "account.sqlite"),
        timezone=UTC,
        authorize=lambda *_: None,
    )
    session.armed = True
    return session, intent.to_broker_request(now)


def test_timed_submission_is_durable(bridge, tmp_path):
    """有效单成交且重复提交只读原账。"""
    broker, fake, *_ = bridge
    session, request = timed_session(broker, fake, tmp_path)
    receipt = session.submit_order(request)
    assert receipt.state == "filled" and receipt.request == request
    assert session.submit_order(request) == receipt
    with pytest.raises(ValueError, match="identity_conflict"):
        session.submit_order(request.model_copy(update={"quantity": Decimal(".2")}))
    assert len(fake.sent) == 1 and fake.sent[0]["position"] == 1


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize(
    "changed", [dict(server="Demo-B"), dict(login=1234), dict(trade_mode=2)]
)
def test_last_account_check(bridge, monkeypatch, cancel, changed):
    """最后一次读取报价或撤单票号时切换服务器，禁止写入另一账户。"""
    broker, fake, *_ = bridge
    original = fake.account_info
    monkeypatch.setattr(fake, "account_info", lambda: dict(original(), server="Demo-A"))
    broker.expected_server = "Demo-A"
    method = "orders_get" if cancel else "symbol_info_tick"
    read = getattr(fake, method)

    def switch(*args, **kwargs):
        """模拟预检结束后同号异服切换。"""
        monkeypatch.setattr(fake, "account_info", lambda: dict(original(), **changed))
        return read(*args, **kwargs)

    monkeypatch.setattr(fake, method, switch)
    with pytest.raises((PermissionError, requests.HTTPError)):
        broker.cancel_order("11") if cancel else broker.submit_order(order())
    assert not fake.sent


@pytest.mark.parametrize(
    "fault", ["switch", "missing", "timeout", "reject", "expired", "long", "invalid"]
)
def test_submission_evidence(bridge, tmp_path, monkeypatch, fault):
    """故障只注入终端或回环回执，核对持久阶段、人工停单和终端调用数。"""
    from qrs.brokers.adapters.mt5 import bridge_server

    broker, fake, _, _ = bridge
    session, request = timed_session(broker, fake, tmp_path)
    send = fake.order_send

    def receive(native):
        """在已经接收之后模拟切换、缺证或明确拒绝。"""
        result = send(native)
        if fault == "switch":
            fake.server = "Demo-B"
        if fault == "missing":
            return None
        if fault == "timeout":
            result["retcode"] = 10012
        if fault == "reject":
            result.update(retcode=10006, order=0, volume=0)
        return result

    monkeypatch.setattr(fake, "order_send", receive)
    if fault == "expired":

        class Boundary(datetime):
            """桥接排队到恰好失效，前置读取使用真实时钟。"""

            @classmethod
            def now(cls, zone):
                """只注入桥接端的实际时间。"""
                return request.submit_before

        backend = bridge[3]
        write = backend.native_write

        def at_boundary(native, deadline):
            """盘口仍新鲜，仅在终端最后复核时刻达到截止点。"""
            assert deadline == request.submit_before
            monkeypatch.setattr(bridge_server, "datetime", Boundary)
            return write(native, deadline)

        monkeypatch.setattr(backend, "native_write", at_boundary)
    if fault == "long":
        request = request.model_copy(update={"client_order_id": "z" * 32})
    if fault == "invalid":
        original = broker._rpc

        def mismatch(path, *args, **kwargs):
            """只在写边界模拟版本变化。"""
            if kwargs.get("write"):
                monkeypatch.setattr(bridge_server, "PROTOCOL_VERSION", "different")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(broker, "_rpc", mismatch)
    if fault == "reject":
        receipt = session.submit_order(request)
        assert receipt.state == "rejected" and receipt.broker_status == "10006"
        assert len(fake.sent) == 1
        return
    with pytest.raises((ConnectionError, PermissionError)):
        session.submit_order(request)
    key = request.client_order_id
    if fault in {"long", "expired"}:
        assert not fake.sent and session.submission_phase(key) == "retired_before_send"
        reason = session.recorded_submission(key).reason
        assert (
            reason == "order_expired_at_boundary"
            if fault == "expired"
            else "31" in reason
        )
    else:
        assert (
            len(fake.sent) == int(fault != "invalid")
            and session.submission_phase(key) == "unknown"
        )
        with pytest.raises(PermissionError, match="unknown"):
            session.submit_order(request)
    assert session.kill_switch.status().state == "halted"


def test_identity_namespace_and_legacy_owner(bridge, tmp_path, monkeypatch):
    """登录号跨服务器隔离，同号旧账本仍阻止新摘要获得发送权。"""
    from hashlib import sha256
    from types import SimpleNamespace

    from qrs.brokers.accounts import ownership
    from qrs.brokers.adapters.mt5.bridge_server import account_identity

    broker, fake, *_ = bridge
    digest = ownership.account_digest(broker, broker.account_snapshot())
    assert (
        digest
        != sha256(account_identity("Demo-B", "paper", fake.login).encode()).hexdigest()[
            :20
        ]
    )
    assert (
        digest
        != sha256(
            account_identity(fake.server, "live", fake.login).encode()
        ).hexdigest()[:20]
    )
    monkeypatch.setattr(ownership, "host_state_root", lambda: tmp_path / "host")
    session = SimpleNamespace(
        manifest=SimpleNamespace(
            broker=SimpleNamespace(kind="mt5"),
            account_digest=digest,
            environment="paper",
        ),
        settings=SimpleNamespace(workspace_root=tmp_path / "workspace"),
        broker=broker,
        database=tmp_path / digest / "state.sqlite3",
    )
    owner = ownership.owner_file(session)
    session.settings.workspace_root = tmp_path / "other"
    assert owner == ownership.owner_file(session)
    old = tmp_path / sha256(str(fake.login).encode()).hexdigest()[:20] / "state.sqlite3"
    old.parent.mkdir()
    old.touch()
    with pytest.raises(PermissionError, match="旧 MT5"):
        ownership.owner_file(session)


def test_ticket_projection(bridge):
    """原生净仓和逐票绝对数量互不覆盖，最后一票关闭推送零仓。"""
    from types import SimpleNamespace

    from vnpy.trader.constant import Exchange

    from qrs.deployment.runtime.vnpy.gateway import AccountGateway

    broker, *_ = bridge
    rows, _ = broker.risk_inventory()
    seen = []
    gateway = SimpleNamespace(
        symbols={"TEST"},
        position_symbols=set(),
        on_position=seen.append,
        gateway_name="QRS",
        exchange=Exchange.LOCAL,
    )
    for sample in (rows, rows[::-1]):
        AccountGateway.query_position(gateway, sample)
        assert seen[-1].volume == -0.1 and seen[-1].extra["gross"] == Decimal(".5")
        assert seen[-1].extra["tickets"] == tuple(sample)
    AccountGateway.query_position(
        gateway, [rows[0], rows[1].model_copy(update={"quantity": Decimal("-.2")})]
    )
    assert seen[-1].volume == 0 and seen[-1].extra["gross"] == Decimal(".4")
    AccountGateway.query_position(gateway, [])
    assert seen[-1].volume == seen[-1].extra["gross"] == 0


def test_exit_and_unit_contract():
    """整股和小数手数同一经济目标，能力不足在首笔交易之前失败。"""
    from types import SimpleNamespace

    from qrs.brokers.contracts import BrokerCapabilities, BrokerSymbolSpec
    from qrs.strategy.adapters.vnpy.targets import AuditedTargetStrategy

    mt5 = MT5Broker.configured_capabilities()
    with pytest.raises(ValueError, match="按原票"):
        mt5.require_portfolio(AuditedTargetStrategy)
    assert mt5.order_types == ("market",)
    with pytest.raises(ValueError, match="limit"):
        mt5.require_portfolio(
            SimpleNamespace(
                supports_ticket_exit=True,
                required_order_types=("limit",),
                execution_choices=("market",),
            )
        )
    for caps in (mt5, BrokerCapabilities(exit_types=("limit",))):
        with pytest.raises(ValueError, match="stop"):
            caps.require_portfolio(
                SimpleNamespace(
                    supports_ticket_exit=True,
                    required_order_types=("limit", "stop"),
                    requires_order_modification=True,
                )
            )
    for mult, step in [(100, "0.01"), (1, "1")]:
        spec = BrokerSymbolSpec(
            symbol="TEST",
            currency="USD",
            contract_size=mult,
            volume_min=step,
            volume_step=step,
            price_tick="0.01",
        )
        q = spec.native_quantity(Decimal(2000) / 2000)
        assert q == Decimal(step) and q * mult * (2001 - 2000) == 1
        assert spec.native_quantity(Decimal("1999.99") / 2000, exact=False) == 0
        assert spec.native_quantity(Decimal(-1)) == -q
        with pytest.raises(ValueError):
            spec.model_copy(update={"volume_min": q * 2}).native_quantity(Decimal(1))


def test_native_producer_receipt(bridge, tmp_path):
    """读取器有正确的当前摘要也不能冒认旧程序、旧启动或篡改后的目标。"""
    import hashlib
    import json
    from types import SimpleNamespace

    from qrs.deployment.runtime.events_loop import DecisionInput, NativeStrategyInput
    from qrs.deployment.runtime.mt5.signals import TerminalSignals

    broker, fake, *_ = bridge
    at = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    stamp = int(at.timestamp())
    binding = NativeStrategyInput(
        tmp_path / "program.ex5",
        "a" * 64,
        dict(fast=3, slow=8, units=1),
        "b" * 20,
        "c" * 64,
        "d" * 48,
        tmp_path / "receipt",
    )
    rows = {}
    store = SimpleNamespace(
        latest_payload=rows.get,
        append=lambda kind, row, *args: rows.update({kind: row}),
    )
    session = SimpleNamespace(
        broker=broker,
        clock=SimpleNamespace(now=lambda: at + timedelta(seconds=2)),
        manifest=SimpleNamespace(
            symbols=["TEST"],
            account_digest=binding.account_digest,
            release_id="test",
            native_model_sha256=binding.sha256,
        ),
    )
    runtime = TerminalSignals(object(), session, store, binding)
    row = dict(
        build_id="c" * 64,
        run_id="d" * 48,
        parameters=dict(fast=3, slow=8, units=1),
        login=fake.login,
        server=fake.server,
        environment="paper",
        magic=71,
        symbol="TEST",
        interval="1h",
        closed=stamp,
        bars=[[stamp - i * 3600, "100"] for i in reversed(range(8))],
        target=0,
    )

    def publish(**changed):
        """假生产端输出原始文件，读取器始终附上当前发布的摘要。"""
        body = dict(row, **changed)
        raw = json.dumps(body).encode()
        (binding.inbox_directory / f"{stamp}.json").write_bytes(raw)
        return DecisionInput(
            available_at=session.clock.now(),
            signal_at=at,
            input_version=hashlib.sha256(raw).hexdigest(),
            model_digests=(binding.sha256,),
            features=body,
        )

    for malformed in [
        dict(run_id="old"),
        dict(build_id="other"),
        dict(parameters=dict(fast=2)),
        dict(server="another"),
        dict(login=1),
        dict(environment="live"),
        dict(magic=1),
        dict(symbol="OTHER"),
        dict(interval="1d"),
        dict(bars=[[stamp - 1, "101"]]),
    ]:
        with pytest.raises(ValueError, match="原生"):
            runtime.accept(publish(**malformed))
    valid = publish()
    assert runtime.accept(valid)
    assert not runtime.accept(valid)
    with pytest.raises(ValueError, match="冲突"):
        runtime.accept(publish(target=1))
    assert json.loads(rows["terminal_receipt"]["raw"]) == row and not fake.sent
    rows["terminal_checkpoint"] = dict(pending={"old": True})
    with pytest.raises(PermissionError, match="跨启动"):
        TerminalSignals(object(), session, store, binding)


def test_managed_bridge_rechecks_contract(bridge, monkeypatch):
    """客户端读完后改变每手乘数，桥接仍在调用终端之前阻断。"""
    from support.hourly.venue import Venue

    broker, _, _, backend = bridge
    venue = Venue()
    backend.mt5 = venue
    broker.contract = broker.symbol_spec("TEST")
    read = venue.symbol_info_tick
    contract = venue.symbol_info

    def change_size(symbol):
        """仅在桥接重读盘口后切换规格。"""
        monkeypatch.setattr(
            venue,
            "symbol_info",
            lambda key: dict(contract(key), trade_contract_size=10),
        )
        return read(symbol)

    monkeypatch.setattr(venue, "symbol_info_tick", change_size)
    with pytest.raises(PermissionError, match="managed_contract_changed"):
        broker.submit_order(
            order(submit_before=datetime.now(UTC) + timedelta(seconds=30))
        )
    assert not venue.sent


def test_hourly_gap_and_half_tick():
    """缺柱和半档价格均不推进水位，临界相等时无交易。"""
    from types import SimpleNamespace

    from support.hourly.run import specification
    from support.hourly.strategy import Hourly

    from qrs.brokers.contracts import BrokerSymbolSpec

    rule = Hourly()
    rule.bind_execution({"TEST": BrokerSymbolSpec(**specification(False))}, "limit")
    base = datetime(2026, 12, 8, 16, tzinfo=UTC)

    def decision(index, price):
        """逐根推进时钟，固定实仓为空。"""
        at = base + timedelta(hours=index)
        context = SimpleNamespace(
            decision_at=at,
            available_at=at,
            features=dict(
                symbol="TEST",
                interval="1h",
                opened=(at - timedelta(hours=1)).isoformat(),
                closed=at.isoformat(),
                close=price,
            ),
            portfolio=SimpleNamespace(cash=1000, quantities={}, open_orders=[]),
            quotes=dict(TEST=SimpleNamespace(ask=100)),
        )
        return rule.on_bar(context)

    for i in range(8):
        assert not decision(i, 100)
    with pytest.raises(ValueError, match="缺少"):
        decision(9, 101)
    with pytest.raises(ValueError, match="档位"):
        decision(8, "100.005")
    assert not decision(8, "99.99")
    (action,) = decision(9, "100.02")
    assert action.quantity == 1 and action.side == "buy"
