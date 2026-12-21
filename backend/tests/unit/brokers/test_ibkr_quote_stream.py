"""核对 IBKR 行情订阅、部分发包、迟到回报及重连的行为。"""

import queue
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig
from qrs.data.instruments.market_data_contracts import MarketDataConfig
from qrs.data.instruments.subscription import InstrumentSubscription

pytest.importorskip("vnpy_ib")
from qrs.brokers.adapters.ibkr.ibkr_market_data import IbkrMarketData  # noqa: E402
from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession  # noqa: E402


def session(monkeypatch):
    """使用真实分派器和接收队列，仅替换对外发送和限速等待。"""
    output = queue.Queue()
    cfg = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=4002, client_id=8, account="DUTEST"
    )
    api = BrokerSession(cfg, output)
    api.client = Mock()
    api.client.isConnected.return_value = True
    api.reserve_market_subscriptions = Mock()
    specs = [
        InstrumentSubscription(instrument_id=k, symbol=k, con_id=j)
        for j, k in enumerate("ABCD", 1)
    ]
    market = IbkrMarketData(
        api,
        {r.con_id: object() for r in specs},
        MarketDataConfig(provider="ibkr", feed="realtime"),
        output,
    )
    monkeypatch.setattr(market, "_pace", lambda enabled: None)
    return api, market, specs, output


def test_rotation_preserves_twelve_slices_and_stops_late_quotes(monkeypatch):
    """在第七片之前切换报价，仍发布原成交线十二片，清除旧请求缓存。"""
    api, market, (a, b, c, _), output = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    bar = next(k for k, v in market.request_kinds.items() if v == "five_second_bar")
    quotes = {
        v.instrument_id: k
        for k, v in market.requests.items()
        if market.request_kinds[k] == "quote"
    }
    base = int(datetime(2026, 11, 25, 15, tzinfo=UTC).timestamp())
    for n in range(13):
        if n == 6:
            market.update_subscriptions([a], quotes=[a, c])
        api.realtimeBar(bar, base + 5 * n, 99, 102, 98, 100, 2, 100, 1)
    assert (
        api.client.reqRealTimeBars.call_count == 1
        and not api.client.cancelRealTimeBars.called
    )
    assert api.reserve_market_subscriptions.call_args_list[0].args == (1,)
    assert api.reserve_market_subscriptions.call_args_list[1].args == (0,)
    assert all(
        v.kwargs == {"total": 3}
        for v in api.reserve_market_subscriptions.call_args_list
    )
    assert market.requests[quotes["A"]] == a and set(market.instruments) == {"A"}
    minutes = [v for kind, v in output.queue if kind == "bar"]
    assert (
        len(minutes) == 1 and minutes[0].volume == 24 and minutes[0].transactions == 12
    )
    assert quotes["B"] not in api.quotes
    api.tickPrice(quotes["B"], 1, 12, None)
    api.tickSize(quotes["B"], 0, 1)
    api.marketDataType(quotes["B"], 3)
    assert not any(k in {"quote", "market_failure"} for k, _ in output.queue)
    for side, price in [(1, 10), (2, 11)]:
        api.tickPrice(quotes["A"], side, price, None)
    assert not any(k == "quote" for k, _ in output.queue)
    api.marketDataType(quotes["A"], 1)
    q = [v for k, v in output.queue if k == "quote"]
    assert len(q) == 1 and (q[0].bid, q[0].ask) == (10, 11)
    market.close()
    assert not (market.requests or api.quotes)
    api.reserve_market_subscriptions.assert_called_with(0, total=0)


def test_preflight_and_partial_send_failure(monkeypatch):
    """预检失败保持原集合，中途发包失败要求关闭连接，新会话从空请求重建。"""
    api, market, (a, b, c, _), _ = session(monkeypatch)
    market.start([a])
    before = dict(market.requests)
    with pytest.raises(ValueError):
        market.update_subscriptions([a], quotes=[b, b])
    api.reserve_market_subscriptions.side_effect = ValueError("额度不足")
    with pytest.raises(ValueError, match="额度不足"):
        market.update_subscriptions([a], quotes=[c])
    assert market.requests == before and not api.client.cancelMktData.called
    api.reserve_market_subscriptions.side_effect = None
    api.client.reqMktData.side_effect = OSError("发送中断")
    with pytest.raises(OSError):
        market.update_subscriptions([a], quotes=[b])
    with pytest.raises(RuntimeError, match="重建"):
        market.update_subscriptions([a], quotes=[b])
    api.client.isConnected.return_value = False
    market.close()
    assert not market.requests
    new, market2, (aa, bb, _, _), output = session(monkeypatch)
    market2.update_subscriptions([aa], quotes=[bb])
    assert all(not entry["prices"] for entry in new.quotes.values())
    assert len(market2.requests) == 2 and not any(k == "quote" for k, _ in output.queue)


def test_delayed_type_and_disconnect_fail_with_no_quote(monkeypatch):
    """已撤请求的类型回报可忽略，活动请求收到延迟类型或断线必须报告故障。"""
    api, market, (a, b, _, _), output = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    number = next(iter(market.requests))
    api.marketDataType(number, 3)
    assert (
        "market_failure",
        {"reason": "ibkr_non_realtime", "request": number, "data_type": 3},
    ) in output.queue
    api.connectionClosed()
    with pytest.raises(RuntimeError, match="中断"):
        api.wait_for(set(), 0)
    api.client.isConnected.return_value = False
    with pytest.raises(ConnectionError, match="断开"):
        market.update_subscriptions([], quotes=[b])
    assert not any(k == "quote" for k, _ in output.queue)


def test_source_silence_and_caller_time_budgets():
    """同一观测水位允许两种策略独立判断时效，恢复只在新的有效事实到来时发生。"""
    from datetime import timedelta

    from qrs.data.quality.stream import StreamHealth

    t = datetime.now(UTC)
    fast, slow = StreamHealth(t), StreamHealth(t)
    for stream in (fast, slow):
        assert stream.observe(t, t, None)["state"] == "live"
    assert (
        fast.check_age(t + timedelta(seconds=5), timedelta(seconds=2))["state"]
        == "stale"
    )
    assert slow.check_age(t + timedelta(seconds=5), timedelta(minutes=10)) is None
    assert fast.check_age(t + timedelta(minutes=1), timedelta(seconds=2)) is None
    assert fast.snapshot(t + timedelta(seconds=60))["age_seconds"] == 60
    assert fast.observe(t, t + timedelta(seconds=60), timedelta(seconds=2)) is None
    repaired = fast.observe(
        t + timedelta(seconds=61), t + timedelta(seconds=61), timedelta(seconds=2)
    )
    assert repaired["previous"] == "stale" and repaired["outage_seconds"] > 0


def test_bad_stream_isolated_retry_and_recovery(monkeypatch):
    """拒权、坏切片与坏价格不污染另一合约，退避到期时换请求号，从新数据恢复。"""
    import qrs.brokers.adapters.ibkr.ibkr_market_data as feed

    api, market, (a, b, c, _), output = session(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(feed.time, "monotonic", lambda: clock[0])
    market.update_subscriptions([a], quotes=[a, b, c])
    req = {
        v.instrument_id: k
        for k, v in market.requests.items()
        if market.request_kinds[k] == "quote"
    }
    bar = next(
        k for k in market.requests if market.request_kinds[k] == "five_second_bar"
    )
    api.error(req["A"], 0, 354, "missing permission")
    assert market.health[
        req["A"]
    ].state == "unavailable" and market.cooling_quotes() == {"A"}
    api.realtimeBar(bar, 1795100400, 20, 10, 19, 20, 1, 20, 1)
    assert market.health[bar].state == "invalid"
    for code in (req["B"], req["C"]):
        api.marketDataType(code, 1)
        api.tickPrice(code, 1, 10, None)
        api.tickPrice(code, 2, 11, None)
    assert market.health[req["B"]].state == market.health[req["C"]].state == "live"
    market.update_subscriptions([a], quotes=[a, b, c])
    assert req["A"] in market.requests
    clock[0] += 6
    market.update_subscriptions([a], quotes=[a, b, c])
    new = next(
        k
        for k, v in market.requests.items()
        if v == a and market.request_kinds[k] == "quote"
    )
    assert new != req["A"] and req["A"] not in api.quotes
    api.marketDataType(new, 1)
    api.tickPrice(new, 1, 9, None)
    api.tickPrice(new, 2, 11, None)
    assert market.health[new].state == "live" and api.failure is None
    market.disconnected("test")
    api.tickPrice(new, 1, 12, None)
    assert all(s.state == "disconnected" for s in market.health.values())
    assert any(
        k == "market_health" and v.get("scope") == "connection" for k, v in output.queue
    )


def test_reconnect_backoff_and_authentication_failure(monkeypatch):
    """对断开传输逐步退避并换连接代次，身份错误保留原文且不能无限重登。"""
    import qrs.brokers.adapters.ibkr.ibkr_market_connection as reconnect

    sessions = [Mock() for _ in range(9)]
    for api in sessions:
        api.transport_lost = True
    for api in sessions[:8]:
        api.start.side_effect = ConnectionError("offline")
    factory = Mock(side_effect=sessions)
    monkeypatch.setattr(reconnect, "BrokerSession", factory)
    sleep = Mock()
    monkeypatch.setattr(reconnect.time, "sleep", sleep)
    consumer, notice = Mock(), Mock()
    reconnect.run_market_connection(Mock(), consumer, notice)
    assert [c.args[0] for c in sleep.call_args_list] == [1, 2, 4, 8, 16, 32, 60, 60]
    assert all(api.close.call_count == 1 for api in sessions)
    consumer.assert_called_once_with(sessions[-1])
    bad = Mock(transport_lost=False)
    bad.start.side_effect = ValueError("账户身份错误")
    monkeypatch.setattr(reconnect, "BrokerSession", Mock(return_value=bad))
    with pytest.raises(ValueError, match="身份"):
        reconnect.run_market_connection(Mock(), consumer, notice)
    bad.close.assert_called_once()


def test_data_type_switch_is_per_connection(monkeypatch):
    """同一连接在行情类型变化时才发送设置，每只合约仍需券商独立确认。"""
    api, _, _, _ = session(monkeypatch)
    for request, kind in enumerate((1, 1, 3, 3, 1), 10):
        api.subscribe(request, object(), kind)
    assert [call.args[0] for call in api.client.reqMarketDataType.call_args_list] == [
        1,
        3,
        1,
    ]
    assert api.client.reqMktData.call_count == 5
    assert all("data_type" not in row for row in api.quotes.values())


def test_invalid_numbers_are_journalable_and_do_not_enable_stale_quotes(monkeypatch):
    """非有限原值可写入严格 JSON，陈旧双边不会重新进入消费者的可用报价。"""
    import json
    from datetime import timedelta

    api, market, (a, _, _, _), out = session(monkeypatch)
    market.update_subscriptions([], quotes=[a])
    request = next(iter(market.requests))
    market.poll_health(quote_age=3, minute_age=60)
    api.marketDataType(request, 1)
    api.tickPrice(request, 1, float("nan"), None)
    api.tickPrice(request, 2, 10, None)
    assert market.health[request].state == "invalid"
    problems = [
        v for k, v in out.queue if k == "market_health" and v["state"] == "invalid"
    ]
    assert len(problems) == 1 and "nan" in json.dumps(problems, allow_nan=False)
    api.tickPrice(request, 1, 9, None)
    api.quotes[request]["prices"]["1"]["received_at"] = (
        datetime.now(UTC) - timedelta(minutes=1)
    ).isoformat()
    api.tickPrice(request, 2, 10, None)
    assert market.health[request].state == "stale" and not any(
        k == "quote" for k, _ in out.queue
    )
    api.realtimeBar(request, 1795100400, 11, 11, 11, 11, 0, 11, 0)
    assert list(out.queue)[-1][0] == "market_unmatched_bar"
    api.tickPrice(request, 1, 9.5, None)
    assert [k for k, _ in list(out.queue)[-2:]] == ["quote", "market_health"]
    assert market.health[request].state == "live"


def test_step_quota_and_preemption(monkeypatch):
    """共享额度不足不拆旧席，取消后一拍按最新意图补位。"""
    from qrs.brokers.adapters.ibkr.ibkr_session import MarketLinesBusy

    api, market, (a, b, c, d), output = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a, b])
    old = next(k for k, r in market.requests.items() if r == b)
    api.reserve_market_subscriptions.side_effect = MarketLinesBusy("busy")
    market.advance_subscriptions([a], quotes=[a, c], priority=["A"])
    assert old in market.requests and not api.client.cancelMktData.called
    api.reserve_market_subscriptions.side_effect = None
    market.advance_subscriptions([a], quotes=[a, d], priority=["A", "D"])
    api.client.cancelMktData.assert_called_once_with(old)
    assert market.active_quotes() == {"A"}
    api.marketDataType(old, 1)
    api.tickPrice(old, 1, 1, None)
    market._last_change = 0
    market._quota_due.clear()
    market.advance_subscriptions([a], quotes=[a, c], priority=["A", "C"])
    assert market.active_quotes() == {"A", "C"}
    assert old not in api.quotes
    assert sum(k == "quote" for k, _ in output.queue) == 0
    assert (
        max(c.kwargs["total"] for c in api.reserve_market_subscriptions.call_args_list)
        == 3
    )


def test_async_history_isolated_and_late(monkeypatch):
    """未到限速时不等待，空回执与尚未完成不同，迟到响应不复用。"""
    from datetime import timedelta
    from types import SimpleNamespace

    api, market, (a, b, _, _), out = session(monkeypatch)
    market.contracts[a.con_id] = SimpleNamespace(symbol=a.symbol, conId=a.con_id)
    market.start([a])
    end = datetime.now(UTC).replace(second=0, microsecond=0)
    start = end - timedelta(minutes=1)
    request = market.begin_history("A", start, end)
    assert request is not None and market.begin_history("A", start, end) is None
    assert market.poll_history(request, "A", start, end) is None
    api.historicalDataEnd(request, "", "")
    assert market.poll_history(request, "A", start, end) == []
    api.historicalDataEnd(request, "", "")
    assert request not in api.history_requests
    assert any(k == "market_history_response" and r["bars"] == [] for k, r in out.queue)


def test_step_interrupted_requires_rebuild(monkeypatch):
    """中断时不把拆换过程误判为完整成功。"""
    api, market, (a, b, _, _), _ = session(monkeypatch)
    market.update_subscriptions([a], quotes=[a])
    market.advance_subscriptions([a], quotes=[b])
    api.client.isConnected.return_value = False
    with pytest.raises(ConnectionError):
        market.advance_subscriptions([a], quotes=[b])
    assert not market.active_quotes()
