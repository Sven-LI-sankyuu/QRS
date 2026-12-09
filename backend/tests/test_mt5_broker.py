"""用假官方后端驱动真实环回 HTTP，验证鉴权、账户和魔术号交易隔离。"""

import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import requests
from _stage4_fixtures import FakeMT5

from qrs.brokers.adapters.mt5.adapter import BridgeTransportError, MT5Broker
from qrs.brokers.adapters.mt5.bridge_server import BridgeBackend, create_server
from qrs.brokers.contracts import BrokerOrderRequest

TOKEN = "test-local-bridge-token-123456789"


@pytest.fixture
def bridge():
    """启动真实 HTTPServer 并保证退出时回收线程和监听端口。"""
    fake = FakeMT5()
    backend = BridgeBackend(fake, magic=71, login=fake.login, allow_orders=True)
    server = create_server(backend, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    broker = MT5Broker(url, TOKEN, magic=71, login=fake.login, allow_orders=True)
    broker.connect()
    try:
        yield broker, fake, url, backend
    finally:
        broker.disconnect()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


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
