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
    with pytest.raises(requests.HTTPError):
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
    with pytest.raises(requests.HTTPError):
        broker.submit_order(order())
    assert fake.sent == []
    fake.positions = [fake.positions[0]]
    fake.deals[1]["position_id"] = 1
    with pytest.raises(requests.HTTPError):
        broker.positions()


def test_mt5_hedging_close_requires_owned_position(bridge):
    """对冲平仓必须引用本 magic 的仓位，不能反向开新仓代替平仓。"""
    broker, fake, _, _ = bridge
    request = order().model_copy(
        update={"side": "sell", "reduce_only": True, "position_id": "1"}
    )
    assert broker.submit_order(request).state == "filled"
    assert fake.sent[-1]["position"] == 1
    with pytest.raises(requests.HTTPError):
        broker.submit_order(request.model_copy(update={"position_id": "2"}))
    assert len(fake.sent) == 1


def test_mt5_terminal_account_and_readonly_gates(bridge):
    """终端切换账户或桥接只读时，旧客户端不能继续下单。"""
    broker, fake, _, backend = bridge
    backend.allow_orders = False
    with pytest.raises(requests.HTTPError):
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
    broker = MT5Broker("http://127.0.0.1:34567", TOKEN, 71, 12345)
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
        MT5Broker("http://example.com:1234", TOKEN, 71, 12345)
    with pytest.raises(ValueError):
        create_server(BridgeBackend(FakeMT5(), 71, 12345), TOKEN, host="0.0.0.0")


def test_risk_inventory_requires_account_coverage(bridge):
    """本策略标签以外的活动仓位和委托不能从整账户门禁消失。"""
    _, fake, _, backend = bridge
    with pytest.raises(ValueError, match="account_has_unmanaged_exposure"):
        backend.dispatch("/risk/inventory", {})


def test_server_clock_limited_to_verified_interval():
    """服务器钟面经实测偏移映射到 UTC，证据到期须重新核验。"""
    start = datetime(2026, 4, 8, tzinfo=UTC)
    end = start + timedelta(days=1)
    fake = FakeMT5()
    bridge = BridgeBackend(
        fake,
        71,
        fake.login,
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
    with pytest.raises(requests.HTTPError):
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
    with pytest.raises(requests.HTTPError):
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
