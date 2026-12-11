"""核对 Alpaca 真实 REST 请求映射、完整分页和写入不重试。"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
import requests

from qrs.brokers.adapters.alpaca.adapter import AlpacaBroker
from qrs.brokers.contracts import BrokerOrderRequest
from qrs.config import Settings
from qrs.data.transport.transport_policy import (
    ProviderSession,
    ProviderTransportPolicy,
)


def response(value, status=200):
    """构造 requests 原生响应，保持正常 JSON 和错误行为。"""
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(value).encode() if value is not None else b""
    return result


def test_alpaca_account_order_and_cancel(tmp_path, monkeypatch):
    """从账户、资产和报价到标准委托逐项核对真实字段。"""
    broker = AlpacaBroker(Settings(tmp_path, tmp_path / "storage"), "key", "secret")
    calls = []

    def request(method, url, **kwargs):
        """按实际 REST 路径返回券商机器响应。"""
        calls.append((method, url, kwargs))
        if url.endswith("/v2/account"):
            return response(
                dict(
                    id="account-1",
                    currency="USD",
                    cash="1000",
                    equity="1100",
                    buying_power="2000",
                )
            )
        if "/v2/assets/" in url:
            return response(
                {"class": "us_equity", "status": "active", "tradable": True}
            )
        if url.endswith("/quotes/latest"):
            return response(
                {"quote": {"bp": 99, "ap": 100, "t": datetime.now(UTC).isoformat()}}
            )
        if method == "POST":
            body = kwargs["json"]
            return response(
                {
                    **body,
                    "id": "order-1",
                    "status": "new",
                    "filled_qty": "0",
                    "filled_avg_price": None,
                    "limit_price": body.get("limit_price"),
                }
            )
        if method == "DELETE":
            return response(None, 204)
        raise AssertionError((method, url))

    monkeypatch.setattr(broker.session, "request", request)
    broker.connect()
    assert broker.account_snapshot().cash == 1000
    order = BrokerOrderRequest(
        client_order_id="alpaca-client",
        symbol="TEST",
        side="buy",
        quantity=2,
        order_type="limit",
        limit_price=99,
    )
    result = broker.submit_order(order)
    assert result.request == order and result.state == "open"
    assert calls[-1][2]["json"]["qty"] == "2"
    broker.cancel_order(result.order_id)
    assert calls[-1][0] == "DELETE"
    with pytest.raises(ValueError):
        AlpacaBroker(Settings(tmp_path, tmp_path), "k", "s", environment="live")


def test_alpaca_statements_fetch_every_page(tmp_path, monkeypatch):
    """超过一页的成交和入金按 ID 全部读取，半开结束边界被排除。"""
    broker = AlpacaBroker(Settings(tmp_path, tmp_path / "storage"), "key", "secret")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=2)
    rows = [
        dict(
            id=f"fill-{n}",
            activity_type="FILL",
            transaction_time=(start + timedelta(seconds=n)).isoformat(),
            symbol="TEST",
            qty="1",
            price="10",
            side="buy",
        )
        for n in range(100)
    ]
    calls = []

    def page(method, path, **kwargs):
        """分页令牌必须是上一页最后的活动 ID。"""
        calls.append(kwargs["params"])
        return (
            rows
            if "page_token" not in kwargs["params"]
            else [
                dict(
                    id="deposit",
                    activity_type="CSD",
                    date="2026-01-02",
                    net_amount="500",
                ),
                dict(
                    id="excluded",
                    activity_type="CSD",
                    date="2026-01-03",
                    net_amount="99",
                ),
            ]
        )

    monkeypatch.setattr(broker, "_request", page)
    entries = broker.fetch_statement_entries(start, end)
    assert len(entries) == 101
    assert sum(e.cash_amount for e in entries) == -500
    assert calls[1]["page_token"] == "fill-99"


def test_provider_session_never_retries_order_posts(tmp_path, monkeypatch):
    """供应商传输层在服务端 503 后保持一次写请求，GET 仍可有限重试。"""
    policy = ProviderTransportPolicy(
        allowed_domains=("paper-api.alpaca.markets",), max_attempts=3, backoff_seconds=0
    )
    session = ProviderSession("alpaca", Settings(tmp_path, tmp_path), policy)
    monkeypatch.setattr(session, "_take_token", lambda: None)
    send = Mock(return_value=response({"error": "unknown"}, 503))
    monkeypatch.setattr(requests.Session, "send", send)
    session.post("https://paper-api.alpaca.markets/v2/orders", json={})
    assert send.call_count == 1
