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
        if method == "GET" and url.endswith("/orders/order-1"):
            return response({"id": "order-1", "status": "canceled"})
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
    assert [c[0] for c in calls[-2:]] == ["DELETE", "GET"]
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


def test_overnight_limit_scope(tmp_path, monkeypatch):
    """同一夜间跨午夜，冻结窗口、撤单终态、真实写出次数和原票均须匹配。"""
    from qrs.brokers.adapters.alpaca import adapter

    start = datetime(2026, 1, 6, 4, 30, tzinfo=UTC)
    end = start + timedelta(hours=3)

    class Clock(datetime):
        """注入同一受控执行时刻。"""

        @classmethod
        def now(cls, tz):
            """核对同一交易日内外的时钟。"""
            return instant.astimezone(tz)

    monkeypatch.setattr(adapter, "datetime", Clock)
    scope = dict(
        start=start,
        end=end,
        max_quantity=1,
        max_fraction=0.1,
        max_age=10,
        feed="overnight",
        symbols=["AAA"],
    )
    config = Settings(tmp_path, tmp_path / "storage")
    with pytest.raises(ValueError, match="独立模拟"):
        AlpacaBroker(
            config, "k", "s", environment="live", allow_live=True, overnight=scope
        )
    broker = AlpacaBroker(config, "k", "s", overnight=scope)
    assert broker.risk_day(start, UTC) == broker.risk_day(end, UTC) == end.date()
    assert (
        broker.daily_execution_start(start, UTC)
        == broker.daily_execution_start(end, UTC)
        == start.replace(hour=1, minute=0)
    )
    writes = []
    ticket = {}

    def respond(method, url, **kwargs):
        """替换网络，按发出的真实请求返回交易所事实。"""
        if method == "POST":
            body = kwargs["json"]
            writes.append(body)
            ticket.update(
                body, id="one", filled_qty="0", filled_avg_price=None, status="accepted"
            )
            return response(ticket)
        if method == "GET" and url.endswith("/orders/order-1"):
            return response({"id": "order-1", "status": "canceled"})
        if method == "DELETE":
            ticket.update(status="canceled")
            return response(None, 204)
        part = url.split("/v2/")[1]
        if part == "stocks/quotes/latest":
            assert kwargs["params"] == {"symbols": "AAA", "feed": "overnight"}
            return response(
                dict(quotes={"AAA": dict(bp=99, ap=100, t=instant.isoformat())})
            )
        return response(
            {
                "account": dict(
                    status="ACTIVE",
                    currency="USD",
                    id="abc",
                    cash="1200",
                    equity="1200",
                    buying_power="2400",
                    trading_blocked=False,
                    account_blocked=False,
                    trade_suspended_by_user=False,
                ),
                "assets/AAA": {
                    "class": "us_equity",
                    "symbol": "AAA",
                    "tradable": True,
                    "status": "active",
                    "attributes": ["overnight_tradable"],
                },
                "account/configurations": dict(disable_overnight_trading=False),
                "calendar": [dict(date="2026-01-06")],
                "positions": [],
                "orders": [],
                "orders/one": ticket,
            }[part]
        )

    monkeypatch.setattr(broker.session, "request", respond)
    instant = start
    broker.connect()
    req = BrokerOrderRequest(
        client_order_id="entry",
        symbol="AAA",
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=100,
        submit_before=end,
    )
    assert broker.submit_checked(req, lambda: False).state == "canceled"
    with pytest.raises(ValueError, match="数量"):
        broker.submit_checked(
            req.model_copy(update=dict(quantity=req.quantity * 2)), lambda: True
        )
    with pytest.raises(PermissionError, match="已有数量"):
        broker.submit_checked(req.model_copy(update=dict(side="sell")), lambda: True)
    instant = end
    assert broker.submit_checked(req, lambda: True).state == "canceled"
    assert not writes
    instant = start
    receipt = broker.submit_checked(req, lambda: True)
    assert writes == [
        dict(
            client_order_id="entry",
            symbol="AAA",
            side="buy",
            type="limit",
            qty="1",
            limit_price="100",
            time_in_force="day",
            extended_hours=True,
        )
    ]
    assert receipt.request == req and receipt.state == "open"
    broker.cancel_order(receipt.order_id)
    assert broker.order_status("one", req).state == "canceled"
    ticket["extended_hours"] = False
    with pytest.raises(ValueError, match="时段"):
        broker.order_status("one", req)
