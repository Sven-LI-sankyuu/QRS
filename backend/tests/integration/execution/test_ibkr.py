"""通过本机套接字核验官方二进制交易帧及乱序回调，不连接网关或外部账户。"""

import socket
import time
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

pytest.importorskip("ibapi", reason="需安装官方盈透接口才能核验二进制协议帧")

from ibapi.client import (
    PROTOBUF_MSG_ID,
    CancelOrderRequestProto,
    EClient,
    PlaceOrderRequestProto,
)
from ibapi.connection import Connection
from ibapi.execution import Execution
from ibapi.message import OUT
from ibapi.order import Order
from ibapi.order_state import OrderState

from qrs.execution.account import Account, Denied
from qrs.execution.contracts import Decision, MarketInput
from qrs.execution.ib_socket import Incoming
from qrs.execution.ibkr import Interactive
from qrs.execution.journal import Journal
from qrs.execution.release import Deployment, Gateway

from .test_account import IDENTITY, T, ask, permit, scope, snapshot, top


@pytest.fixture
def client(tmp_path):
    """用与实际网关相同的协议版本和真实写入，撮合事实另由各测试注入。"""
    s = scope(broker="ibkr", session="regular", send_seconds=30)
    g = Gateway(port=4003, client_id=9, contracts={"XYZ": 410, "ABC": 411}, lines=2)
    plan = Deployment(name="ib_sample", scope=s, gateway=g, parameters={})
    b = Interactive(plan, SimpleNamespace(quota=tmp_path))
    api = b.api
    api.conn = Connection("127.0.0.1", 0)
    api.conn.socket, peer = socket.socketpair()
    api.connState = EClient.CONNECTED
    api.serverVersion_ = 226
    peer.settimeout(0.3)
    b.link.number = 27
    b.link.account = "DU_SAMPLE"
    b.identity = ("ibkr", "paper", IDENTITY)
    a = Account(Journal(), lambda: T, b)
    b.account = a
    a.prepare(s, "r1")
    a.claim(snapshot(cash_unit=Decimal(".0001")))
    permit(a, mode="ACTIVE", paused=False)
    a.receive(top())
    try:
        yield a, b, peer
    finally:
        api.conn.socket.close()
        api.conn.socket = None
        b.link.rx.close()
        b.link.tx.close()
        peer.close()
        a.store.close()


@pytest.mark.parametrize(
    "mismatch", ["none", "conid", "currency", "symbol", "security", "quantity"]
)
def test_valuation_identity(client, mismatch):
    """整户持仓与估值需要核对同一冻结证券。两路都引用同一个错误合约也要拒绝。"""
    from copy import copy

    from qrs.execution.ibkr import Inquiry

    _, b, _ = client
    request = Inquiry(b.link, completed=True)
    acct = b.link.account
    held = copy(b.symbols["XYZ"])
    if mismatch == "conid":
        held.conId += 20
    priced = copy(held)
    priced.exchange = "NYSE"
    if mismatch == "currency":
        priced.currency = "CAD"
    if mismatch == "symbol":
        priced.symbol = "ABC"
    if mismatch == "security":
        priced.secType = "OPT"

    def submit(name, *args):
        """沿官方原生接口的参数顺序交付各路明细及屏障。"""
        request.accept(Incoming(100, T, name, args), None)

    submit("position", acct, held, 1, 100)
    submit(
        "updatePortfolio",
        priced,
        2 if mismatch == "quantity" else 1,
        109,
        109,
        100,
        9,
        0,
        acct,
    )
    submit("updateAccountValue", "AccountReady", "true", "", acct)
    submit("updateAccountValue", "NetLiquidation", "2222", "USD", acct)
    submit(
        "accountUpdateMulti",
        request.cash_id,
        acct,
        "",
        "CashBalance",
        "1000.1234",
        "USD",
    )
    submit("positionEnd")
    submit("accountDownloadEnd", acct)
    submit("accountUpdateMultiEnd", request.cash_id)
    submit("execDetailsEnd", request.fill_id)
    submit("openOrderEnd")
    with pytest.raises(TimeoutError, match="completedOrdersEnd"):
        request.snapshot()
    submit("completedOrdersEnd")
    if mismatch != "none":
        with pytest.raises(ValueError):
            request.snapshot()
    else:
        result, raw = request.snapshot()
        assert result.cash == Decimal("1000.1234") and result.cash_unit == Decimal(
            ".0001"
        )
        assert result.positions == {"XYZ": 1} and result.position_values == {"XYZ": 109}
        assert not raw["orders"] and raw["completed"] == []


@pytest.mark.parametrize(
    "schedule,expected",
    [
        ("20250106:1000.1234", "1000.1234"),
        ("20250106:900;20250107:1200", "900"),
        ("20250106:-3.5;20250107:1200", "-3.5"),
        ("20250107:1200", None),
        ("20250105:500", None),
    ],
)
def test_cash_by_settlement_date(client, schedule, expected):
    """只有当日美元分币种结算款可用于当前决策，保留全串用于复核。"""
    from qrs.execution.ibkr import Inquiry

    _, b, _ = client
    q = Inquiry(b.link, completed=True)
    q.at = T
    q.required.clear()
    q.cash["USD"] = {"CashBalance": "1000.1234"}
    for key, value, code in (
        ("AccountReady", "true", ""),
        ("NetLiquidation", "1100", "USD"),
        ("SettledCashByDate", "20250106:9999", "BASE"),
        ("SettledCashByDate-S", "20250106:8888", "USD"),
        ("SettledCashByDate", schedule, "USD"),
    ):
        q.accept(
            Incoming(100, T, "updateAccountValue", (key, value, code, b.link.account)),
            None,
        )
    snap, raw = q.snapshot()
    assert snap.settled == (Decimal(expected) if expected else None)
    assert raw["values"]["SettledCashByDate:USD"] == schedule


@pytest.mark.parametrize(
    "value",
    [
        "20250106:NaN",
        "20250106:1;20250106:2",
        "20250106:20;20250105:1",
        "20250230:100",
        "20250106:",
        "",
        "20250106:1:2",
    ],
)
def test_bad_settlements_are_visible(client, value):
    """损坏、倒序或重复结算日都需要独立排查。"""
    from qrs.execution.ibkr import Inquiry

    _, b, _ = client
    q = Inquiry(b.link, completed=True)
    q.at = T
    q.values = {
        ("AccountReady", ""): "true",
        ("NetLiquidation", "USD"): "1",
        ("SettledCashByDate", "USD"): value,
    }
    q.cash["USD"] = {"CashBalance": "1000"}
    q.required.clear()
    with pytest.raises(ValueError, match="结算"):
        q.snapshot()


def test_settled_sources_and_new_york_boundary():
    """纽约午夜才换日，两份当日美元读数同时存在须相符。"""
    from qrs.execution.ibkr import settled_usd

    other = "20250106:88.125;20250107:90"
    assert settled_usd(T, None, None) is None
    assert settled_usd(T, None, "42") == "42"
    assert settled_usd(
        T + timedelta(hours=13, minutes=59), other, "88.1250"
    ) == Decimal("88.125")
    assert settled_usd(T + timedelta(hours=14), other, None) == 90
    with pytest.raises(ValueError, match="结算余额"):
        settled_usd(T, other, "12")


@pytest.mark.parametrize("event", ["execDetails", "commissionAndFeesReport"])
def test_inquiry_conflicting_broker_facts(client, event):
    """只读查询中同一成交或费用的重复回调须保持内容一致。"""
    from qrs.execution.ibkr import Inquiry

    _, b, _ = client
    request = Inquiry(b.link, completed=True)
    e = Incoming(100, T, event, ())
    item = dict(entry="deal", at=T)
    if event == "execDetails":
        item.update(request=request.fill_id, price=100, quantity=1)
        conflict = {"quantity": 2}
    else:
        item.update(amount=1, currency="USD")
        conflict = {"amount": 2}
    request.accept(e, item)
    request.accept(e, item | {"at": T + timedelta(seconds=1)})
    with pytest.raises(ValueError, match="逐笔|费用"):
        request.accept(e, item | conflict)


def test_minute_available_after_delivery(client):
    """矛盾的成交片使该证券当分钟不可交易，其他完整线照常交付。"""
    a, b, _ = client
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410, "ABC": 411},
        lines=3,
        bars=("XYZ", "ABC"),
    )
    b.market = type(b.market)(b.g, a.scope.max_age)
    b.opens = T
    b.closes = b.minute_end = T + timedelta(minutes=1)
    demand = MarketInput(
        event_id="op",
        quote_symbols=("ABC",),
        decision=Decision(available_at=T, features={}),
    )
    assert b.with_minute(demand) is demand
    for k, symbol in enumerate(b.g.bars, 10):
        b.market.subscribe(("bar", symbol), k, 0)
        for n in range(0, 60, 5):
            args = (k, int(T.timestamp()) + n, 100, 101, 97, 100, 4, 100, 2)
            at = T + timedelta(seconds=n + 5)
            b._data(Incoming(time.monotonic_ns(), at, "realtimeBar", args), a)
    for price in (98, 100):
        b._data(
            Incoming(
                time.monotonic_ns(), at, "realtimeBar", (*args[:5], price, *args[6:])
            ),
            a,
        )
    assert [r["result"] for r in b.data_events[-2:]] == ["invalid", "conflict"]
    b._finish_minutes()
    result = b.with_minute(demand)
    assert result.decision.available_at == b.data_events[-1]["at"] > at
    assert b.data_events[-1]["missing"] == {"ABC": [55]}
    minute = result.decision.features["minute"]
    assert minute["allocation"] == dict(end=at.isoformat(), expected=["XYZ", "ABC"])
    assert minute["missing"] == ["ABC"] and list(minute["bars"]) == ["XYZ"]
    assert minute["bars"]["XYZ"]["volume"] == 48
    assert demand.decision.features == {}
    with pytest.raises(Denied):
        b.with_minute(result)


def test_minute_barrier_respects_original_arrival(client):
    """正常时限内已到但尚在队列末尾的片段应收齐，跨过时限到达的片段单列。"""
    a, b, _ = client
    b.g = Gateway(
        port=4003, client_id=9, contracts={"XYZ": 410}, lines=2, bars=("XYZ",)
    )
    b.market = type(b.market)(b.g, a.scope.max_age)
    b.market.subscribe(("bar", "XYZ"), 17, 0)
    b.opens = T
    end = b.closes = b.minute_end = T + timedelta(minutes=1)
    for sec in range(0, 60, 5):
        args = (17, int(T.timestamp()) + sec, 100, 101, 99, 100, 1, 100, 2)
        at = T + timedelta(seconds=sec + 5)
        event = Incoming(time.monotonic_ns(), at, "realtimeBar", args)
        if sec == 55:
            b.link.receipts.push(event._replace(at=end + timedelta(seconds=2.2)))
        else:
            b._data(event, a)
    now = end + timedelta(seconds=3.1)
    b._finish_minutes(now=now)
    assert b.latest_minute is None
    b._drain(a)
    b._data(event._replace(at=now), a)
    assert b.data_events[-1]["result"] == "late"
    b._finish_minutes(now=now)
    assert b.latest_minute[1]["bars"]["XYZ"]["volume"] == 12


@pytest.mark.parametrize(
    "defect", ["none", "duplicate", "gap", "future", "failure", "unfinished"]
)
def test_recover_only_to_next_live_minute(client, monkeypatch, defect):
    """历史分钟只向下一根完整实时分钟提供预热。缺片、冲突与无结束标记均不可构成连续输入。"""
    from qrs.execution.market import MinuteArchive

    a, b, _ = client
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410},
        lines=2,
        bars=("XYZ",),
        recover_minutes=True,
    )
    b.opens = T
    b.archive = MinuteArchive(T, b.g.bars)
    b.minute_end = T + timedelta(minutes=2)
    b.closes = T + timedelta(minutes=3)
    b._finish_minutes(now=b.minute_end + timedelta(seconds=4))
    requested = []
    monkeypatch.setattr(
        b.api, "reqHistoricalData", lambda *args: requested.append(args)
    )
    b._schedule_history(time.monotonic())
    (call,) = requested
    assert call[1].conId == 410 and call[3:9] == (
        "120 S",
        "1 min",
        "TRADES",
        1,
        2,
        False,
    )
    key = call[0]
    at = T + timedelta(seconds=127)
    for i in {"duplicate": [0, 0, 1], "gap": [1], "future": [0, 1, 2]}.get(
        defect, [0, 1]
    ):
        bar = SimpleNamespace(
            date=str(int(T.timestamp() + 60 * i)),
            open=99,
            high=102,
            low=98,
            close=100 + i,
            volume=Decimal("1.5"),
        )
        b.link.receipts.push(
            Incoming(time.monotonic_ns(), at, "historicalData", (key, bar))
        )
    b._drain(a)
    assert b.archive.through["XYZ"] == T
    if defect == "failure":
        b._error(
            Incoming(time.monotonic_ns(), at, "error", (key, 0, 162, "failed", "")), a
        )
    elif defect != "unfinished":
        b._historical(
            Incoming(time.monotonic_ns(), at, "historicalDataEnd", (key, "", ""))
        )
    first = MarketInput(
        event_id="point",
        history_after={"XYZ": T},
        decision=Decision(available_at=at, features={}),
    )
    assert not b.with_minute(first).decision.features["minute"]["bars"]
    a.clock = lambda: b.closes + timedelta(seconds=4)
    a.mark()
    for sec in range(0, 60, 5):
        raw = dict(
            time=int(T.timestamp()) + 120 + sec,
            open=101,
            high=104,
            low=98,
            close=103,
            volume=5,
        )
        assert b.minutes.receive("XYZ", raw, b.closes) == "received"
    b._finish_minutes(now=a.at)
    features = b.with_minute(first).decision.features
    minute = features["minute"]
    assert minute["bars"]["XYZ"]["close"] == 103 and not minute["replay"]
    if defect == "none":
        assert [v["bar"]["close"] for v in minute["history"]["XYZ"]] == [100, 101]
        assert features["closing"]["XYZ"] == dict(close=103, volume=Decimal(63))
        next_row = first.model_copy(
            update=dict(history_after={"XYZ": T + timedelta(minutes=2)})
        )
        assert "history" not in b.with_minute(next_row).decision.features["minute"]
    else:
        assert "history" not in minute and features["closing"] == {}
    assert not a.writes and a.mode == "ACTIVE"


@pytest.mark.parametrize(
    "late,missing", [(False, "final"), (False, "prefix"), (True, "final")]
)
def test_close_recovery_after_last_minute(client, tmp_path, monkeypatch, late, missing):
    """末分钟封口后才到的完整回补能补收盘。不能覆盖实时分钟或回写已经交付的决策。"""
    from contextlib import closing

    from qrs.execution.ledger import Ledger
    from qrs.execution.market import MinuteArchive

    a, b, _ = client
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410},
        lines=2,
        bars=("XYZ",),
        recover_minutes=True,
    )
    b.opens = T
    b.closes = T + timedelta(minutes=2)
    b.minute_end = T + timedelta(minutes=1)
    b.archive = MinuteArchive(T, b.g.bars)
    for i in range(2):
        if i == (0 if missing == "final" else 1):
            for sec in range(0, 60, 5):
                raw = dict(
                    time=int(T.timestamp()) + 60 * i + sec,
                    open=101,
                    high=104,
                    low=98,
                    close=103,
                    volume=5,
                )
                assert b.minutes.receive("XYZ", raw, b.minute_end) == "received"
        b._finish_minutes(now=b.minute_end + timedelta(seconds=4))
    requested = []
    monkeypatch.setattr(
        b.api, "reqHistoricalData", lambda *args: requested.append(args)
    )
    b._schedule_history(time.monotonic())
    (call,) = requested
    k = call[0]
    stamp = b.closes + timedelta(seconds=60 if late else 9)
    a.clock = lambda: stamp
    a.mark()
    sample = MarketInput(
        event_id="after", decision=Decision(available_at=b.closes, features={})
    )
    original = b.with_minute(sample)
    for i in [1] if missing == "final" else [0, 1]:
        row = SimpleNamespace(
            date=str(int(T.timestamp()) + 60 * i),
            open=99,
            high=102,
            low=98,
            close=100 + i,
            volume=Decimal("2.5"),
        )
        b._historical(Incoming(time.monotonic_ns(), stamp, "historicalData", (k, row)))
    assert not b.with_minute(sample).decision.features["closing"]
    b._historical(
        Incoming(time.monotonic_ns(), stamp, "historicalDataEnd", (k, "", ""))
    )
    received = b.with_minute(sample).decision
    assert original.decision.features["closing"] == {}
    assert received.features["minute"] == original.decision.features["minute"]
    if late:
        assert received.features["closing"] == {}
    else:
        assert received.available_at == stamp
        assert received.features["closing"] == {
            "XYZ": dict(
                close=101 if missing == "final" else 103, volume=Decimal("62.5")
            )
        }
        assert a.session_bars["historical_minutes"] == {"XYZ": 1}
        # 模拟紧随结束回报的账户快照立即提交，进程来不及再执行一次行情轮询。
        path = tmp_path / "closing.journal"
        with closing(Journal(path, create=True)) as log:
            log.commit(a.staged, stamp)
        with closing(Journal(path, readonly=True)) as log:
            saved = Ledger(log)
            rebuilt = MinuteArchive(T, b.g.bars)
            rebuilt.restore_minutes(
                saved.session_bars, saved.session_sources, b.g.contracts, b.closes
            )
            assert rebuilt.through == {"XYZ": b.closes}
            assert rebuilt.volume == {"XYZ": Decimal("62.5")}
            assert rebuilt.historical_minutes == {"XYZ": 1}
            assert [r["kind"] for r in saved.session_sources].count("history_end") == 1
    assert not a.writes and not b.history


@pytest.mark.parametrize(
    "prior",
    [
        "same",
        "raw_only",
        "other_day",
        "other_contract",
        "unfinished",
        "failed",
        "bad_volume",
        "bad_count",
    ],
)
def test_intraday_archive_reconnect(client, tmp_path, monkeypatch, prior):
    """盘中冷启保持原成交量和第一份有效分钟。未结束、已拒绝或异日异合约的历史不得预热。"""
    from contextlib import closing

    a, b, _ = client
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410},
        lines=2,
        bars=("XYZ",),
        recover_minutes=True,
    )
    b.opens = T
    b.closes = T + timedelta(minutes=5)
    opened = T - timedelta(days=1 if prior == "other_day" else 0)
    first, last = opened + timedelta(minutes=1), opened + timedelta(minutes=2)
    contract = 420 if prior == "other_contract" else 410
    confirmed = prior not in {"unfinished", "failed"}
    old = dict(open=100, low=99, high=102, close=101, volume="60.5")
    original = dict(open=99, low=97, high=101, close=100, volume="12.25")
    meta = dict(request=29, symbol="XYZ", start=opened, end=last)
    events = [
        dict(kind="minute", end=last, received={"XYZ": original}),
        dict(kind="history_request", **meta, con_id=contract),
        dict(kind="history_bar", request=29, symbol="XYZ", end=first, bar=old),
        dict(
            kind="history_bar",
            request=29,
            symbol="XYZ",
            end=last,
            bar=dict(original, volume="777"),
        ),
    ]
    if prior != "unfinished":
        events.append(
            dict(
                kind="history_end",
                **meta,
                received=2,
                used=int(confirmed),
                problem=None if confirmed else "timeout",
            )
        )
    stamp = T + timedelta(minutes=2, seconds=10)
    path = tmp_path / "prior.journal"
    with closing(Journal(path, create=True)) as log:
        roll = dict(
            available_at=stamp.isoformat(),
            start=opened.isoformat(),
            end=last.isoformat(),
            contracts={"XYZ": contract},
            complete={},
            historical_minutes={},
        )
        log.commit(
            [
                ("session_bars", roll),
                ("observation", dict(stage="market", events=events)),
            ],
            stamp,
        )
        if confirmed:
            roll.update(
                complete={
                    "XYZ": dict(
                        close=100, volume="700" if prior == "bad_volume" else "72.75"
                    )
                },
                historical_minutes={"XYZ": 2 if prior == "bad_count" else 1},
            )
            if prior == "raw_only":
                del roll["historical_minutes"]
            log.commit([("session_bars", roll)], stamp)
    with closing(Journal(path)) as log:
        a = b.account = Account(log, lambda: stamp, b)
        monkeypatch.setattr(b.api, "reqMarketDataType", lambda *args: None)
        if prior in {"bad_volume", "bad_count"}:
            with pytest.raises(ValueError, match="原分钟"):
                b._subscribe()
            return
        b._subscribe()
        assert b.latest_minute is None and not a.quotes
        assert b.archive.through["XYZ"] == (
            last if prior in {"same", "raw_only"} else T
        )
        if prior in {"other_day", "other_contract"}:
            assert not b.archive.bars["XYZ"]
            return
        if not confirmed:
            assert set(b.archive.bars["XYZ"]) == {last}
            assert not b.archive.volume["XYZ"]
            return
        assert b.archive.volume["XYZ"] == Decimal("72.75")
        assert b.archive.historical_minutes["XYZ"] == 1
        assert not b.archive.accept(
            "XYZ", last, dict(original, volume=999), historical=True
        )
        assert b.archive.volume["XYZ"] == Decimal("72.75")
        stamp = T + timedelta(minutes=3, seconds=4)
        a.mark()
        for sec in range(0, 60, 5):
            frame = dict(
                time=int(T.timestamp()) + 120 + sec,
                open=101,
                low=98,
                high=105,
                close=103,
                volume=5,
            )
            assert (
                b.minutes.receive("XYZ", frame, stamp - timedelta(seconds=4))
                == "received"
            )
        b._finish_minutes(now=stamp)
        row = MarketInput(
            event_id="fresh",
            history_after={"XYZ": T},
            decision=Decision(available_at=stamp, features={}),
        )
        out = b.with_minute(row).decision.features["minute"]
        assert out["bars"]["XYZ"]["close"] == 103 and not out["replay"]
        assert [Decimal(str(r["bar"]["volume"])) for r in out["history"]["XYZ"]] == [
            Decimal("60.5"),
            Decimal("12.25"),
        ]
        assert a.session_bars["complete"]["XYZ"]["volume"] == Decimal("132.75")
        assert not a.writes


def test_reconnect_with_gap_in_final_minute(client, monkeypatch):
    """末分钟缺片且账户重启时，只请求缺口。保留上一分钟的实时量，收盘禁止向策略伪造新输入。"""
    a, b, _ = client
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410},
        lines=2,
        bars=("XYZ",),
        recover_minutes=True,
    )
    b.opens = T
    b.closes = T + timedelta(minutes=2)
    first = T + timedelta(minutes=1)
    stamp = b.closes + timedelta(seconds=8)
    a.clock = lambda: stamp
    a.mark()
    a.record(
        "session_bars",
        start=T.isoformat(),
        end=b.closes.isoformat(),
        available_at=stamp.isoformat(),
        contracts=b.g.contracts,
        complete={},
        historical_minutes={},
    )
    a.record(
        "observation",
        stage="market",
        events=[
            dict(
                kind="minute",
                end=first,
                received={"XYZ": dict(open=99, high=104, low=98, close=100, volume=60)},
            ),
            dict(kind="minute", end=b.closes, received={}, missing={"XYZ": [55]}),
        ],
    )
    a.commit()
    requested = []
    monkeypatch.setattr(b.api, "reqMarketDataType", lambda *args: None)
    monkeypatch.setattr(
        b.api, "reqHistoricalData", lambda *args: requested.append(args)
    )
    b._subscribe()
    b._schedule_history(time.monotonic())
    (call,) = requested
    assert call[3] == "60 S"
    assert b.archive.through["XYZ"] == first and not b.latest_minute
    key = call[0]
    bar = SimpleNamespace(
        date=str(int(first.timestamp())),
        open=101,
        high=104,
        low=97,
        close=102,
        volume=15,
    )
    b._historical(Incoming(time.monotonic_ns(), stamp, "historicalData", (key, bar)))
    assert not a.session_bars["complete"]
    b._historical(
        Incoming(time.monotonic_ns(), stamp, "historicalDataEnd", (key, "", ""))
    )
    assert a.session_bars["complete"] == {"XYZ": dict(close=102, volume=Decimal(75))}
    assert a.session_bars["historical_minutes"] == {"XYZ": 1}
    assert b.latest_minute is None and not a.writes


@pytest.mark.parametrize(
    "prior", ["same", "complete", "other_contract", "other_day", "expired"]
)
def test_reconnect_in_closing_window(client, monkeypatch, prior):
    """收盘后重连没有新实时片段。已有同一日同一合约的连续量只累计一次。"""
    a, b, _ = client
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410},
        lines=2,
        bars=("XYZ",),
        recover_minutes=True,
    )
    b.opens = T
    b.closes = T + timedelta(minutes=2)
    shift = timedelta(days=1 if prior == "other_day" else 0)
    old = b.closes if prior == "complete" else T + timedelta(minutes=1)
    a.record(
        "session_bars",
        available_at=(old - shift + timedelta(seconds=3)).isoformat(),
        start=(T - shift).isoformat(),
        end=(old - shift).isoformat(),
        contracts={"XYZ": 420 if prior == "other_contract" else 410},
        complete={"XYZ": dict(close=103, volume=Decimal("60.5"))},
        historical_minutes={"XYZ": 0},
    )
    stamp = b.closes + timedelta(seconds=60 if prior == "expired" else 6)
    a.clock = lambda: stamp
    a.mark()
    requested = []
    monkeypatch.setattr(b.api, "reqMarketDataType", lambda *args: None)
    monkeypatch.setattr(
        b.api, "reqHistoricalData", lambda *args: requested.append(args)
    )
    b._subscribe()
    b._schedule_history(time.monotonic())
    if prior in {"complete", "expired"}:
        assert not requested and not b.history and not a.writes
        return
    (call,) = requested
    assert call[3] == ("60 S" if prior == "same" else "120 S")
    k = call[0]
    for i in [1] if prior == "same" else [0, 1]:
        row = SimpleNamespace(
            date=str(int(T.timestamp()) + 60 * i),
            open=99,
            high=102,
            low=98,
            close=100 + i,
            volume=Decimal("2.5"),
        )
        b._historical(Incoming(time.monotonic_ns(), stamp, "historicalData", (k, row)))
    b._historical(
        Incoming(time.monotonic_ns(), stamp, "historicalDataEnd", (k, "", ""))
    )
    sample = MarketInput(
        event_id="after", decision=Decision(available_at=stamp, features={})
    )
    features = b.with_minute(sample).decision.features
    assert "minute" not in features
    assert features["closing"] == {
        "XYZ": dict(close=101, volume=Decimal(63 if prior == "same" else 5))
    }
    assert a.session_bars["historical_minutes"] == {"XYZ": 1 if prior == "same" else 2}
    assert not a.writes and not b.history


def outbound(peer):
    """只从对端收到的完整协议帧识别请求，空载荷查询也须有消息号。"""
    size = int.from_bytes(peer.recv(4, socket.MSG_WAITALL), "big")
    assert 4 <= size < 4096
    data = peer.recv(size, socket.MSG_WAITALL)
    assert len(data) == size
    return OUT(int.from_bytes(data[:4], "big") - PROTOBUF_MSG_ID), data[4:]


def read(peer, *, cancel=False):
    """复核真实写出的协议与委托条款。"""
    code, data = outbound(peer)
    assert data and code == (OUT.CANCEL_ORDER if cancel else OUT.PLACE_ORDER)
    return (CancelOrderRequestProto if cancel else PlaceOrderRequestProto).FromString(
        data
    )


def receipt(b, name, *args, at=T):
    """保留官方回调参数和确切到达顺序。"""
    e = Incoming(time.monotonic_ns(), at, name, args)
    b._handle_order(b.account, e, b._parse(e))


def original(
    b,
    packet,
    quantity,
    *,
    perm=None,
    state="Submitted",
    completed=False,
    filled=None,
    trigger=0,
    at=T,
):
    """构造和对端真实写出一致的回读原票，数量与状态可分次到达。"""
    oid = packet.orderId
    row = packet.order
    o = Order()
    o.orderId = oid
    o.account = row.account
    o.clientId = 9
    o.permId = 100 + oid if perm is None else perm
    o.orderRef = row.orderRef
    o.action = row.action
    o.orderType = row.orderType
    o.tif = row.tif
    o.totalQuantity = Decimal(quantity)
    o.triggerMethod = trigger
    if filled is not None:
        o.filledQuantity = Decimal(filled)
    if o.orderType == "LMT":
        o.lmtPrice = row.lmtPrice
    else:
        o.auxPrice = row.auxPrice
    current = OrderState()
    current.status = state
    args = b.symbols["XYZ"], o, current
    if completed:
        receipt(b, "completedOrder", *args)
    else:
        receipt(b, "openOrder", oid, *args, at=at)
    return args


def update(b, oid, status, filled, left, *, at=T):
    """完整订单状态与回报条款分开处理。"""
    receipt(
        b,
        "orderStatus",
        oid,
        status,
        Decimal(filled),
        Decimal(left),
        100.0,
        100 + oid,
        0,
        100.0,
        9,
        "",
        0.0,
        at=at,
    )


def execution_args(b, packet, n, *, day="20250106", entry=None):
    """构造单股成交的官方回调参数，查询与实时路径共用。"""
    x = Execution()
    x.acctNumber = b.link.account
    x.orderId = packet.orderId
    x.execId = entry or f"fill-{x.orderId}-{n}"
    x.permId = 100 + x.orderId
    x.orderRef = packet.order.orderRef
    x.clientId = 9
    x.time = f"{day} 10:00:00 US/Eastern"
    x.side = "BOT" if packet.order.action == "BUY" else "SLD"
    x.price = 100.0 if x.side == "BOT" else 93.0
    x.shares = Decimal(1)
    x.cumQty = Decimal(n)
    return -1, b.symbols["XYZ"], x


def executed(b, packet, n, *, day="20250106", entry=None):
    """同一原单每笔一股，费用晚到。"""
    receipt(b, "execDetails", *execution_args(b, packet, n, day=day, entry=entry))


def book_update(b, at, *, request=101, bid=99, ask=100, volume=20):
    """按官方回调顺序提交价量。测试时钟只替代收包时刻。"""
    for name, args in (
        ("tickPrice", (1, bid, None)),
        ("tickSize", (0, Decimal(20))),
        ("tickPrice", (2, ask, None)),
        ("tickSize", (3, Decimal(volume))),
    ):
        b.feed.receipts.push(Incoming(time.monotonic_ns(), at, name, (request, *args)))


def protect_one(client, partial=False):
    """准备已知原票和本轮实时双边。成交逐笔由调用者精确控制。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=2 if partial else 1)
    buy = read(peer)
    if partial:
        original(b, buy, 2, filled=1)
        update(b, buy.orderId, "Submitted", 1, 1)
    else:
        original(b, buy, 1, state="Filled", filled=1)
    b.market.subscribe(("quote", "XYZ"), 101, 0)
    b.feed.receipts.push(Incoming(time.monotonic_ns(), T, "marketDataType", (101, 1)))
    book_update(b, T)
    b._drain(a)
    assert a.quotes["XYZ"].bid_size == a.quotes["XYZ"].ask_size == 20
    return buy


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("delta_us", [-1, 0, 1])
def test_stop_replacement_confirmation_clock(client, split, delta_us):
    """改量原票先到。按累计量和余量齐备时刻确认，分批与同批均须识别逾期。"""
    a, b, peer = client
    buy = protect_one(client, partial=True)
    executed(b, buy, 1)
    stop = read(peer)
    contract, order, state = original(b, stop, 1, state="PreSubmitted", filled=0)
    update(b, stop.orderId, "PreSubmitted", 0, 1)
    assert a.amounts("alpha", "XYZ") == (1, 1)
    update(b, buy.orderId, "Filled", 2, 0)
    executed(b, buy, 2)
    changed = read(peer)
    assert changed.orderId == stop.orderId == 28 and changed.order.totalQuantity == "2"
    lot = a.positions["alpha", "XYZ"]
    assert lot.gap_qty == 2 and lot.gap_at == T
    deadline = lot.gap_deadline
    assert deadline == T + timedelta(seconds=45)
    first = deadline - timedelta(milliseconds=1)
    final = deadline + timedelta(microseconds=delta_us)
    ns = time.monotonic_ns()
    last = ns + (1000 + delta_us) * 1000
    order.totalQuantity = Decimal(2)
    a.clock = lambda: final + timedelta(seconds=1)
    b.link.receipts.push(Incoming(ns, first, "openOrder", (28, contract, order, state)))
    if split:
        b._drain(a)
        assert a.orders[order.orderRef].confirming
        assert lot.gap_qty == 2 and lot.gap_deadline == deadline
    args = (28, "PreSubmitted", 0, 2, 0.0, 128, 0, 0.0, 9, "", 0.0)
    b.link.receipts.push(Incoming(last, final, "orderStatus", args))
    b._drain(a)
    assert a.amounts("alpha", "XYZ") == (2, 2) and len(a.writes) == 3
    assert [g["qty"] for g in a.gaps] == [1, 0, 1, 2, 0]
    end = a.gaps[-1]
    assert end["since"] == T and end["deadline"] == deadline
    assert end["arrived"] == final and end["ns"] == last
    assert end["late"] == (delta_us >= 0)


@pytest.mark.parametrize("restart", [False, True])
def test_repeated_stop_confirmation_clock(client, tmp_path, restart):
    """同票两次失去确认须独立计时。重复待核与进程重启均保留第二次起点。"""
    from contextlib import ExitStack, closing
    from copy import copy

    from qrs.execution.ib_events import Terms

    _, b, peer = client
    path = tmp_path / "pending.journal"
    with ExitStack() as stack:
        log = stack.enter_context(closing(Journal(path, create=True)))
        a = b.account = Account(log, lambda: T, b)
        a.prepare(b.s, "r1")
        a.claim(snapshot(cash_unit=Decimal(".0001")))
        permit(a, mode="ACTIVE", paused=False)
        a.receive(top())
        buy = protect_one((a, b, peer))
        executed(b, buy, 1)
        stop = read(peer)
        contract, order, state = original(b, stop, 1, state="PreSubmitted", filled=0)
        pending = copy(order)
        pending.filledQuantity = Order().filledQuantity
        prior = len(a.feedback["alpha"].items)
        ns = time.monotonic_ns()
        start = T + timedelta(seconds=4)
        deadline = start + timedelta(seconds=45)
        a.clock = lambda: start + timedelta(seconds=2)
        for dt, row in [(1, pending), (2, order), (4, pending), (5, pending)]:
            args = (28, contract, row, state)
            b.link.receipts.push(
                Incoming(ns + dt * 10**9, T + timedelta(seconds=dt), "openOrder", args)
            )
        if restart:
            b._drain(a)
            assert a.amounts("alpha", "XYZ") == (1, 0)
            log.close()
            b.terms = Terms(b.g)
            reopened = stack.enter_context(closing(Journal(path)))
            a = b.account = Account(reopened, lambda: deadline, b)
            lot = a.positions["alpha", "XYZ"]
            assert lot.gap_at == start and lot.gap_deadline == deadline
            assert lot.gap_ns == ns + 4 * 10**9
        a.clock = lambda: deadline + timedelta(seconds=1)
        args = (28, contract, order, state)
        b.link.receipts.push(Incoming(ns + 49 * 10**9, deadline, "openOrder", args))
        b._drain(a)
        assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2
        assert len(a.feedback["alpha"].items) == prior
        assert [g["qty"] for g in a.gaps] == [1, 0, 1, 0, 1, 0]
        assert [g["ns"] - ns for g in a.gaps[-4:]] == [
            dt * 10**9 for dt in (1, 2, 4, 49)
        ]
        end = a.gaps[-1]
        assert end["since"] == start and end["arrived"] == deadline and end["late"]


def queried(b, monkeypatch, raw, snap):
    """按指定的样本顺序给直接注入的回读原件独立的单调时间。"""
    for name in ("orders", "completed", "statuses", "executions", "fees"):
        for row in raw[name]:
            row["ns"] = time.monotonic_ns()
    monkeypatch.setattr(b, "_read", lambda: (snap, raw))
    monkeypatch.setattr(b, "_subscribe", lambda: None)


def deliver_receipts(client, monkeypatch, events, now, *, recovery, matched=True):
    """按同一条回报流比较实时回调和重连查询，后者单独核实持仓和现金。"""
    from qrs.execution.ib_events import Terms, instrument
    from qrs.execution.ibkr import Inquiry
    from qrs.execution.service import Service

    a, b, _ = client
    a.clock = lambda: now
    if not recovery:
        for event in events:
            b.link.receipts.push(event)
        b._drain(a)
        return
    b.terms = Terms(b.g)
    b.proof = {"contracts": {"XYZ": {"orders": "GTC,STP"}}}
    q = Inquiry(b.link, completed=True)
    q.at = events[0].at
    q.cash["USD"] = {"CashBalance": "9900"}
    q.values["AccountReady", ""] = "true"
    q.values["NetLiquidation", "USD"] = "10000"
    contract = instrument(b.symbols["XYZ"])
    q.positions[410] = dict(contract=contract, quantity=1)
    q.portfolio[410] = dict(contract=contract, quantity=1, value=100)

    def start(*, completed):
        """只替代发出查询帧。"""
        assert completed and b.query is None
        b.query = q
        return True

    def wait(done, receive, timeout):
        """交易回报已经收齐，其他查询的结束标志随后才抵达。"""
        assert not done() and timeout == 30
        for event in events:
            receive(event)
        q.required.clear()
        assert done()

    monkeypatch.setattr(b, "_start", start)
    monkeypatch.setattr(b.link, "wait", wait)
    monkeypatch.setattr(b, "_subscribe", lambda: None)
    Service.ingest(SimpleNamespace(a=a), *b.refresh(a), flush=False)
    assert a.trusted == matched
    a.guard_recovery()
    a.commit()


def test_recovered_fill_keeps_first_receipt(client, monkeypatch):
    """恢复回读期间首次见到成交，后续重复和慢查询不得延长补保护的写出窗口。"""
    a, b, peer = client
    buy = protect_one(client)
    args = execution_args(b, buy, 1)
    ns = time.monotonic_ns() - 20 * 10**9
    events = [
        Incoming(ns + dt * 10**9, T + timedelta(seconds=dt), "execDetails", args)
        for dt in (0, 10)
    ]
    deliver_receipts(
        client, monkeypatch, events, T + timedelta(seconds=20), recovery=True
    )
    lot = a.positions["alpha", "XYZ"]
    assert a.mode == "HALTED" and lot.qty == lot.gap_qty == len(a.fills) == 1
    assert lot.gap_at == T and lot.gap_ns == ns
    assert lot.gap_deadline == T + timedelta(seconds=45)
    at = T + timedelta(seconds=30)
    a.clock = lambda: at
    a.mark()
    a.receive(top(at))
    a.flush()
    assert len(a.writes) == 1 and a.waiting["alpha", "XYZ"] == "send_deadline"


@pytest.mark.parametrize("terms_first", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_recovered_stop_uses_last_required_receipt(
    client, monkeypatch, terms_first, complete
):
    """复起时独立原票与数量在到期前收齐，核账结束晚于期限。"""
    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    contract, order, state = original(b, stop, 1, state="PreSubmitted", filled=0)
    a.await_report(order.orderRef, {}, T, required="terms")
    a.commit()
    if not complete:
        order.filledQuantity = Order().filledQuantity
    data = [
        ("openOrder", (28, contract, order, state)),
        ("orderStatus", (28, "PreSubmitted", 0, 1, 0.0, 128, 0, 0.0, 9, "", 0.0)),
    ]
    if not terms_first:
        data.reverse()
    ns = time.monotonic_ns() - 6 * 10**9
    events = [
        Incoming(ns + i * 10**9, T + timedelta(seconds=43 + i), name, args)
        for i, (name, args) in enumerate(data)
    ]
    expected = events[0] if complete and terms_first else events[-1]
    # 同一份回报在确认期限后重复，仍以首个足额原件为准。
    for i, (name, args) in enumerate(data):
        events.append(
            Incoming(ns + (3 + i) * 10**9, T + timedelta(seconds=46 + i), name, args)
        )
    deliver_receipts(
        client, monkeypatch, events, T + timedelta(seconds=49), recovery=True
    )
    end = a.gaps[-1]
    assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2
    assert end["since"] == T and end["arrived"] == expected.at
    assert end["ns"] == expected.ns and not end["late"]


@pytest.mark.parametrize("recovery", [False, True])
def test_changed_status_requires_new_quantity(client, monkeypatch, recovery):
    """原票已附累计量，但先到的状态余量不符。仅最后一条回报解除矛盾。"""
    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    contract, order, state = original(b, stop, 1, state="PreSubmitted", filled=0)
    a.await_report(order.orderRef, {}, T, required="terms")
    a.commit()
    ns = time.monotonic_ns() - 6 * 10**9
    progress = (28, "PreSubmitted", 0, 2, 0.0, 128, 0, 0.0, 9, "", 0.0)
    corrected = (*progress[:3], 1, *progress[4:])
    events = [
        Incoming(ns, T + timedelta(seconds=42), "orderStatus", progress),
        Incoming(
            ns + 10**9,
            T + timedelta(seconds=43),
            "openOrder",
            (28, contract, order, state),
        ),
        Incoming(ns + 4 * 10**9, T + timedelta(seconds=46), "orderStatus", corrected),
    ]
    now = T + timedelta(seconds=48)
    deliver_receipts(client, monkeypatch, events, now, recovery=recovery)
    assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2
    end = a.gaps[-1]
    assert end["arrived"] == events[-1].at and end["ns"] == events[-1].ns
    assert end["late"] and end["since"] == T


@pytest.mark.parametrize("final", ["terms", "status"])
@pytest.mark.parametrize("same_clock", [False, True])
@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("repeat", [False, True])
def test_recovered_cancellation_after_conflicting_update(
    client, monkeypatch, final, same_clock, recovery, repeat
):
    """确认撤单中后又报同量在场。撤单中重复与否，首次失保时间及占用均应一致。"""
    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    contract, order, state = original(b, stop, 1, state="PreSubmitted", filled=0)
    state.status = "PendingCancel" if final == "terms" else "PreSubmitted"
    status = "PreSubmitted" if final == "terms" else "PendingCancel"
    terms = ("openOrder", (28, contract, order, state))
    progress = ("orderStatus", (28, status, 0, 1, 0.0, 128, 0, 0.0, 9, "", 0.0))
    data = (terms, progress, terms) if final == "terms" else (progress, terms, progress)
    ns = time.monotonic_ns()
    events = [
        Incoming(ns + i, T if same_clock else T + timedelta(seconds=i), name, args)
        for i, (name, args) in enumerate(data if repeat else data[:2], 1)
    ]
    now = T + timedelta(seconds=4)
    deliver_receipts(client, monkeypatch, events, now, recovery=recovery)
    assert a.amounts("alpha", "XYZ") == (1, 0) and len(a.writes) == 2
    assert a.orders[order.orderRef].report.state == "canceling"
    if recovery:
        assert a.mode == "HALTED"
    assert a.positions["alpha", "XYZ"].gap_qty == 1
    assert [g["qty"] for g in a.gaps] == [1, 0, 1]
    assert a.gaps[-1]["ns"] == events[0].ns
    assert a.gaps[-1]["since"] == events[0].at


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("change", ["terms", "status", "quantity"])
def test_stop_lost_and_restored_during_inquiry(client, monkeypatch, recovery, change):
    """查单内先恢复再失保。跨过前一段期限后更正数量，撤单途中仍保留占用。"""
    from copy import copy

    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    contract, order, state = original(b, stop, 1, state="PreSubmitted", filled=0)
    a.await_report(order.orderRef, {}, T, required="terms")
    a.commit()
    good = ("openOrder", (28, contract, order, state))
    if change == "terms":
        missing = copy(order)
        missing.filledQuantity = Order().filledQuantity
        pending = ("openOrder", (28, contract, missing, state))
        final = good
    else:
        args = (28, "PreSubmitted", 0, 1, 0.0, 128, 0, 0.0, 9, "", 0.0)
        if change == "status":
            before = (28, "PendingCancel", *args[2:])
        else:
            before = (*args[:3], 2, *args[4:])
        pending = ("orderStatus", before)
        final = ("orderStatus", args)
    ns = time.monotonic_ns()
    events = [
        Incoming(ns + dt, T + timedelta(seconds=dt), name, args)
        for dt, (name, args) in [(42, good), (44, pending), (46, pending), (47, final)]
    ]
    now = T + timedelta(seconds=49)
    deliver_receipts(client, monkeypatch, events, now, recovery=recovery)
    canceling = change == "status"
    assert a.amounts("alpha", "XYZ") == (1, 0 if canceling else 1)
    assert len(a.writes) == 2
    assert [g["qty"] for g in a.gaps] == [1, 0, 1, 0, 1] + ([] if canceling else [0])
    expected = events[:2] if canceling else [events[0], events[1], events[-1]]
    for g, event in zip(a.gaps[3:], expected, strict=True):
        assert (g["ns"], g["arrived"]) == (event.ns, event.at) and not g["late"]
    if canceling:
        assert a.orders[order.orderRef].report.state == "canceling"
        if recovery:
            assert a.mode == "HALTED"
    assert a.gaps[3]["deadline"] == T + timedelta(seconds=45)
    assert a.gaps[-1]["since"] == events[1].at
    assert a.gaps[-1]["deadline"] == T + timedelta(seconds=89)


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("pending", ["PendingCancel", "PreCancelled"])
def test_cancel_status_precedes_open_order(client, monkeypatch, pending, recovery):
    """撤单中有明确累计量，再报同量在场。原票条款迟到仍须保留撤单中的风险。"""
    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    fields = original(b, stop, 1, state="PreSubmitted", filled=0)
    ns = time.monotonic_ns()
    rest = (0, 1, 0.0, 128, 0, 0.0, 9, "", 0.0)
    updates = [
        ("orderStatus", (28, pending, *rest)),
        ("orderStatus", (28, "PreSubmitted", *rest)),
        ("openOrder", (28, *fields)),
    ]
    events = [
        Incoming(ns + i, T + timedelta(seconds=i), name, args)
        for i, (name, args) in enumerate(updates, 1)
    ]
    now = T + timedelta(seconds=4)
    deliver_receipts(client, monkeypatch, events, now, recovery=recovery)
    assert a.amounts("alpha", "XYZ") == (1, 0) and len(a.writes) == 2
    assert a.orders[fields[1].orderRef].report.state == "canceling"
    assert [g["qty"] for g in a.gaps] == [1, 0, 1]
    assert a.gaps[-1]["ns"] == events[0].ns
    update(b, 28, "Cancelled", 0, 0, at=now)
    assert a.orders[fields[1].orderRef].settled
    assert a.gaps[-1]["ns"] == events[0].ns


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
def test_status_before_repeated_confirmed_stop(client, monkeypatch, recovery, conflict):
    """足额、无改撤的原票在查单时重复确认，只有余量矛盾才开始计缺口。"""
    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    fields = original(b, stop, 1, state="PreSubmitted", filled=0)
    count = len(a.feedback["alpha"].items)
    progress = (28, "PreSubmitted", 0, 1, 0.0, 128, 0, 0.0, 9, "", 0.0)
    altered = (*progress[:3], 2, *progress[4:]) if conflict else progress
    ns = time.monotonic_ns()
    updates = [
        ("orderStatus", altered),
        ("openOrder", (28, *fields)),
        ("orderStatus", progress),
        ("openOrder", (28, *fields)),
    ]
    events = [
        Incoming(ns + i, T + timedelta(seconds=i), name, args)
        for i, (name, args) in enumerate(updates, 1)
    ]
    now = T + timedelta(seconds=5)
    deliver_receipts(client, monkeypatch, events, now, recovery=recovery)
    assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2
    assert len(a.feedback["alpha"].items) == count
    assert [g["qty"] for g in a.gaps] == [1, 0] + ([1, 0] if conflict else [])
    if conflict:
        assert a.gaps[-2]["ns"] == events[0].ns
        assert a.gaps[-1]["ns"] == events[2].ns


@pytest.mark.parametrize("change", ["same", "order", "status", "conflict"])
def test_opening_requires_stable_original(client, monkeypatch, change):
    """首次接管只能采用稳定原票。重报保持一张，同票数量或撤单状态变化须另核。"""
    from qrs.execution.ib_events import Terms

    _, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    row = b.terms.terms["9:28"]
    update(b, 28, "PreSubmitted", 0, 1)
    status = b.terms.status["9:28"]
    earlier = dict(row, quantity=2) if change == "order" else dict(row)
    final = row
    if change == "conflict":
        final = earlier = dict(row, status="PendingCancel")
    prior = dict(status, remaining=2) if change == "status" else dict(status)
    raw = dict(
        orders=[final],
        earlier_orders=[earlier],
        completed=[],
        statuses=[prior, status],
        executions=[],
        fees=[],
    )
    b.proof = {"contracts": {"XYZ": {"orders": "GTC,STP"}}}
    b.terms = Terms(b.g)
    fresh = Account(Journal(), lambda: T, b)
    fresh.prepare(b.s, "r1")
    queried(b, monkeypatch, raw, snapshot(positions={"XYZ": 1}, open_tickets=["9:28"]))
    if change == "same":
        _, facts, _ = b.refresh(fresh)
        ((report, evidence),) = facts
        assert report.state == "working" and report.ticket == "9:28"
        assert evidence["terms"] == final and evidence["status"] == status
    else:
        with pytest.raises(Denied, match="首次接管"):
            b.refresh(fresh)
    assert not fresh.orders and not fresh.writes and fresh.snapshot is None


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("middle", ["PendingCancel", "PreCancelled", "PreSubmitted"])
def test_status_correction_before_current_terms(client, monkeypatch, recovery, middle):
    """余量更正先于原票。撤单中不释放占用，重连后增加覆盖须等本次原票到齐。"""
    a, b, peer = client
    buy = protect_one(client)
    executed(b, buy, 1)
    stop = read(peer)
    fields = original(b, stop, 1, state="PreSubmitted", filled=0)
    ticket = a.orders[fields[1].orderRef]
    rest = (0.0, 128, 0, 0.0, 9, "", 0.0)
    wrong = ("orderStatus", (28, "PreSubmitted", 0, 2, *rest))
    canceling = middle != "PreSubmitted"
    left = 0 if middle == "PreCancelled" else 1
    correction = ("orderStatus", (28, middle, 0, left, *rest))
    active = ("orderStatus", (28, "PreSubmitted", 0, 1, *rest))
    updates = [wrong, correction]
    if canceling:
        updates.append(wrong)
    updates += [("openOrder", (28, *fields)), active]
    ns = time.monotonic_ns()
    events = [
        Incoming(ns + i, T + timedelta(seconds=i), name, args)
        for i, (name, args) in enumerate(updates, 1)
    ]
    now = T + timedelta(seconds=6)
    deliver_receipts(
        client, monkeypatch, events, now, recovery=recovery, matched=not canceling
    )
    assert ticket.reserved == 1 and len(a.writes) == 2
    assert a.gaps[2]["ns"] == events[0].ns
    if canceling:
        assert ticket.coverage == 0 and ticket.report.state == "canceling"
        assert ticket.confirming and len(a.gaps) == 3
        if recovery:
            assert a.mode == "HALTED"
    else:
        assert ticket.coverage == 1 and len(a.gaps) == 4
        assert a.gaps[-1]["ns"] == events[2 if recovery else 1].ns


@pytest.mark.parametrize("state", ["WarnState", "UnsupportedStatus"])
def test_missing_completed_id_rejects_unsupported_status(client, monkeypatch, state):
    """已结束单缺本地编号，警告和未知状态不能单独证明原票归属。"""
    from qrs.execution.ib_events import Terms
    from qrs.execution.service import Service

    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    _, row = completed_frame(b, buy)
    b.proof = {"contracts": {}}
    b.terms = Terms(b.g)
    notice = dict(
        ticket="9:27",
        client=9,
        perm=127,
        status=state,
        filled=0,
        remaining=0,
        parent=0,
        at=T,
    )
    raw = dict(orders=[], completed=[row], statuses=[notice], executions=[], fees=[])
    queried(b, monkeypatch, raw, snapshot())
    Service.ingest(SimpleNamespace(a=a), *b.refresh(a), flush=False)
    a.guard_recovery()
    a.commit()
    ticket = a.orders["buy1"]
    assert a.mode == "HALTED" and not a.trusted
    assert ticket.confirming and ticket.reserved == 1 and not ticket.settled
    assert not ticket.broker_ref and len(a.writes) == 1


def test_inquiry_burst_keeps_stop_and_cancellation(client, monkeypatch):
    """同连接行情额度用完后，整户核账、部分成交保护和撤余量仍各有席位。"""
    from qrs.execution import ibkr

    a, b, peer = client
    buy = protect_one(client, partial=True)
    b.account_lock = True
    b.live = ibkr.Inquiry(b.link, completed=True)
    stamp = time.monotonic()
    monkeypatch.setattr(
        ibkr,
        "time",
        SimpleNamespace(monotonic=lambda: stamp, monotonic_ns=time.monotonic_ns),
    )
    b.link.pacing[:] = [stamp] * 36
    assert not b._budget() and b._start()
    end = [OUT.CANCEL_ACCOUNT_UPDATES_MULTI, OUT.REQ_ACCT_DATA, OUT.CANCEL_POSITIONS]
    expected = end + [
        OUT.REQ_ACCT_DATA,
        OUT.REQ_ACCOUNT_UPDATES_MULTI,
        OUT.REQ_POSITIONS,
        OUT.REQ_ALL_OPEN_ORDERS,
        OUT.REQ_COMPLETED_ORDERS,
        OUT.REQ_EXECUTIONS,
    ]
    assert [outbound(peer)[0] for _ in expected] == expected
    assert len(b.link.pacing) == 45
    executed(b, buy, 1)
    stop = read(peer)
    assert stop.orderId == 28 and stop.order.totalQuantity == "1"
    assert stop.order.orderType == "STP" and stop.order.auxPrice == 95
    assert a.amounts("alpha", "XYZ") == (1, 0)
    a.cancel(
        "buy1",
        expected=a.epoch,
        operator="desk",
        action="cancel-rest",
        expires_at=T + timedelta(seconds=20),
    )
    a.flush()
    assert read(peer, cancel=True).orderId == buy.orderId
    assert len(b.link.pacing) == 47
    b.query.end()
    assert [outbound(peer)[0] for _ in end] == end
    assert len(b.link.pacing) == 50 and not b._budget(ibkr.ORDER_LIMIT)
    original(b, stop, 1, state="PreSubmitted")
    update(b, buy.orderId, "Cancelled", 1, 0)
    assert a.amounts("alpha", "XYZ") == (1, 0)
    update(b, stop.orderId, "PreSubmitted", 0, 1)
    assert a.amounts("alpha", "XYZ") == (1, 1)
    assert not a.positions["alpha", "XYZ"].gap_qty and a.budget()["reserved"] == 0
    assert len(a.writes) == 3 and not b.query.executions


def test_full_budget_rechecks_same_obligation(client, monkeypatch):
    """整秒没有可用交易额度。每次重验都沿用首笔暴露时刻和下一个可用原票号。"""
    from qrs.execution import ibkr

    a, b, peer = client
    buy = protect_one(client)
    stamp = time.monotonic()
    now = T
    a.clock = lambda: now
    monkeypatch.setattr(
        ibkr,
        "time",
        SimpleNamespace(monotonic=lambda: stamp, monotonic_ns=time.monotonic_ns),
    )
    b.link.pacing[:] = [stamp] * 50
    executed(b, buy, 1)
    lot = a.positions["alpha", "XYZ"]
    for i in range(1, 11):
        now = T + timedelta(milliseconds=i * 100)
        stamp = b.link.pacing[0] + i / 10
        a.mark()
        a.flush()
        assert lot.gap_at == T and lot.gap_qty == 1
        assert len(a.orders) == len(a.writes) == 1 and b.link.number == 28
    now += timedelta(milliseconds=20)
    stamp += 0.02
    a.mark()
    a.flush()
    stop = read(peer)
    assert stop.orderId == 28 and stop.order.totalQuantity == "1"
    assert a.orders[stop.order.orderRef].initial.expires_at == T + timedelta(seconds=30)
    assert lot.gap_at == T and not a.amounts("alpha", "XYZ")[1]
    original(b, stop, 1, state="PreSubmitted", filled=0, at=now)
    assert not lot.gap_qty and len(a.writes) == 2


@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("change", ["same", "ask", "bid"])
def test_protection_during_ticks(client, partial, change):
    """三十秒内每次写出均和行情相撞。首个完整双边即可执行，原票生效前仍有缺口。"""
    a, b, peer = client
    buy = protect_one(client, partial)
    now = T
    a.clock = lambda: now
    attempts = []

    def inject():
        """传输锁内继续送价，期间没有静默写出机会。"""
        assert b.api.conn.lock.locked()
        attempts.append(now)
        book_update(
            b,
            now,
            ask=100.01 if change == "ask" else 100,
            bid=98.99 if change == "bid" else 99,
        )

    a.before_write = inject
    executed(b, buy, 1)
    lot = a.positions["alpha", "XYZ"]
    assert a.net() == {"XYZ": 1} and lot.gap_at == T and lot.gap_qty == 1
    assert a.amounts("alpha", "XYZ") == (1, 0)
    assert len(a.writes) == len(a.orders) == 2
    stop = read(peer)
    assert stop.orderId == buy.orderId + 1
    assert (
        stop.order.orderType,
        stop.order.action,
        stop.order.auxPrice,
        stop.order.totalQuantity,
        stop.order.tif,
    ) == ("STP", "SELL", 95, "1", "GTC")
    assert not stop.order.triggerMethod and not stop.order.outsideRth
    assert a.orders[stop.order.orderRef].initial.expires_at == T + timedelta(seconds=30)
    for i in range(1, 300):
        now = T + timedelta(milliseconds=100 * i)
        book_update(b, now, ask=100.01 if i % 2 else 100)
        a.mark()
        b._drain(a)
        a.flush()
        if i < 3:
            assert lot.gap_at == T and lot.gap_qty == 1
        if i == 3:
            original(b, stop, 1, state="PreSubmitted", filled=0, at=now)
        if i >= 3:
            assert not lot.gap_qty and a.amounts("alpha", "XYZ") == (1, 1)
    assert attempts == [T] and len(a.orders) == 2 and len(a.writes) == 2
    assert len(a.fills) == 1 and a.budget()["reserved"] == (101 if partial else 0)
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize("invalid", ["zero", "crossed", "expired", "bid_only", "veto"])
def test_unwritten_stop_revalidation(client, invalid):
    """确定未写出的止损保留原身份和两个期限。撤权期间禁止任何写出。"""
    a, b, peer = client
    buy = protect_one(client)
    now = T
    a.clock = lambda: now

    def collide():
        """在原写入已经提交后注入能改变本次保护依据的事实。"""
        nonlocal now
        a.before_write = None
        if invalid == "veto":
            permit(a, all_stopped=True)
        elif invalid == "expired":
            now += timedelta(seconds=11)
        elif invalid == "bid_only":
            b.link.receipts.push(
                Incoming(time.monotonic_ns(), now, "tickPrice", (101, 1, 99, None))
            )
        else:
            book_update(
                b,
                now,
                volume=0 if invalid == "zero" else 20,
                bid=95 if invalid == "crossed" else 99,
            )

    a.before_write = collide
    executed(b, buy, 1)
    lot = a.positions["alpha", "XYZ"]
    assert lot.gap_at == T and lot.gap_deadline == T + timedelta(seconds=45)
    assert lot.gap_qty == 1 and a.amounts("alpha", "XYZ") == (0, 0)
    (ref,) = (key for key in a.orders if key != buy.order.orderRef)
    old = a.orders[ref].initial
    assert a.orders[ref].aborted and old.action not in a.writes
    b._drain(a)
    now = T + timedelta(seconds=15)
    a.mark()
    book_update(b, now, request=99)
    b._drain(a)
    a.flush()
    assert lot.gap_at == T and len(a.writes) == 1
    if invalid == "veto":
        permit(a, all_stopped=False, mode="HALTED", paused=True)
    book_update(b, now)
    b._drain(a)
    a.flush()
    stop = read(peer)
    assert (stop.order.orderRef, f"9:{stop.orderId}") == (ref, old.ticket)
    assert len(a.writes) == len(a.orders) == 2
    assert (
        a.orders[ref].initial.expires_at == old.expires_at == T + timedelta(seconds=30)
    )
    assert a.amounts("alpha", "XYZ") == (1, 0)
    original(b, stop, 1, filled=0, state="PreSubmitted", at=now)
    assert not lot.gap_qty and a.amounts("alpha", "XYZ") == (1, 1)
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


def test_congested_protection_keeps_deadline(client):
    """满额期间不分票，最后一步碰到限速也只占用一个编号，释放时重验原责任。"""
    a, b, peer = client
    buy = protect_one(client)
    b.link.pacing[:] = [time.monotonic()] * 47
    executed(b, buy, 1)
    lot = a.positions["alpha", "XYZ"]
    assert lot.gap_at == T and lot.gap_deadline == T + timedelta(seconds=45)
    assert b.link.number == 28 and len(a.orders) == len(a.command_ids) == 1
    b.link.pacing.clear()

    def congest():
        """冻结依据提交后耗尽交易端的两条紧急通道。"""
        b.link.pacing[:] = [time.monotonic()] * 47
        a.before_write = None

    a.before_write = congest
    a.flush()
    prior = lot.unwritten
    assert prior is not None and prior.ticket == "9:28"
    assert prior.expires_at == T + timedelta(seconds=30)
    assert len(a.writes) == 1 and len(a.command_ids) == 2
    for _ in range(50):
        b.link.pacing[:] = [time.monotonic()] * 47
        a.flush()
    assert len(a.command_ids) == 2 and b.link.number == 29
    now = T + timedelta(seconds=29)
    a.clock = lambda: now
    a.mark()
    b.link.pacing.clear()
    book_update(b, now)
    b._drain(a)
    a.flush()
    stop = read(peer)
    assert stop.orderId == 28 and stop.order.orderRef == prior.ref
    assert a.orders[prior.ref].pending.expires_at == prior.expires_at
    assert lot.gap_at == T and lot.gap_qty == 1
    original(b, stop, 1, state="PreSubmitted", filled=0, at=now)
    assert lot.gap_qty == 0 and a.amounts("alpha", "XYZ") == (1, 1)


@pytest.mark.parametrize("filled", [False, True])
def test_cancel_revalidates_original_before_write(client, filled):
    """写前同票成交须先核量。原样重报和其他标的缺价不剥夺撤单权。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    args = original(b, buy, 2, filled=0)
    update(b, buy.orderId, "Submitted", 0, 2)
    a.cancel(
        "buy1",
        expected=a.epoch,
        operator="desk",
        action="cancel-1",
        expires_at=T + timedelta(seconds=20),
    )
    a.quotes.clear()

    def collide():
        """传输处注入与核准结果相同或不同的原票回读。"""
        if filled:
            args = (27, "Filled", 2, 0, 100.0, 127, 0, 100.0, 9, "", 0.0)
            b.link.receipts.push(Incoming(time.monotonic_ns(), T, "orderStatus", args))
        else:
            b.link.receipts.push(event)

    event = Incoming(time.monotonic_ns(), T, "openOrder", (27, *args))
    a.before_write = collide
    a.flush()
    a.before_write = None
    b._drain(a)
    if filled:
        assert a.orders["buy1"].terminal and a.orders["buy1"].reserved == 2
        assert len(a.writes) == 1
    else:
        assert read(peer, cancel=True).orderId == 27
        assert len(a.writes) == 2 and a.orders["buy1"].pending.op == "cancel"
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


def test_conflicting_fee_in_queue_keeps_protection(client):
    """费用争议停开仓并保留首份金额。原单的下一笔成交仍须立即保护。"""
    a, b, peer = client
    buy = protect_one(client, partial=True)
    first = SimpleNamespace(
        execId="fill-27-1", commissionAndFees=1.03, currency="USD", realizedPNL=0.0
    )
    receipt(b, "commissionAndFeesReport", first)
    first.commissionAndFees = 1.04
    b.link.receipts.push(
        Incoming(time.monotonic_ns(), T, "commissionAndFeesReport", (first,))
    )
    b._drain(a)
    assert a.mode == "HALTED" and not a.trusted and not a.fills and a.cash == 10000
    executed(b, buy, 1)
    stop = read(peer)
    assert stop.order.orderType == "STP" and a.cash == Decimal("9898.97")
    original(b, stop, 1, state="PreSubmitted", filled=0)
    assert a.amounts("alpha", "XYZ") == (1, 1)
    assert len(a.fees) == len(a.fills) == 1 and not a.unassigned_fees


@pytest.mark.parametrize("quantity", [0, 1])
@pytest.mark.parametrize("first", ["execution", "terms", "status"])
def test_completed_before_final_quantity(client, first, quantity):
    """已结束单带零累计时保留原票占用，同票足额状态与逐笔可各自先到。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=8)
    b.readonly = False
    assert not ask(a, qty=1)
    packet = read(peer)
    original(b, packet, 1, filled=0)
    update(b, packet.orderId, "Submitted", 0, 1)
    order = a.orders[packet.order.orderRef]
    if first == "execution":
        executed(b, packet, 1)
    elif first == "status":
        update(b, packet.orderId, "Filled", 1, 0)
    original(b, packet, quantity, state="Filled", completed=True, filled=0)
    if first != "status":
        assert order.confirming and not order.terminal
        assert order.reserved == (0 if first == "execution" else 1)
        update(b, packet.orderId, "Filled", 1, 0, at=T + timedelta(milliseconds=2))
    assert order.terminal and not order.confirming and order.report.filled == 1
    if first != "execution":
        assert not order.settled and len(a.writes) == 1
        executed(b, packet, 1)
    assert order.settled and len(a.fills) == 1
    stop = read(peer)
    assert stop.order.orderType == "STP" and a.amounts("alpha", "XYZ") == (1, 0)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    assert len(a.writes) == 2 and a.amounts("alpha", "XYZ") == (1, 1)


@pytest.mark.parametrize("first", ["execution", "terms", "status"])
@pytest.mark.parametrize("reported", [None, 0])
def test_filled_before_cumulative(client, first, reported):
    """新终态可夹在旧累计量与新累计量之间。保护只依赖真实逐笔，待核期间原单保留占用。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    for packet in (buy, None):
        selling = packet is None
        if selling:
            packet = read(peer)
            assert packet.order.orderType == "STP" and packet.order.tif == "GTC"
        oid = packet.orderId
        original(b, packet, 1)
        update(b, oid, "Submitted", 0, 1)
        order = a.orders[packet.order.orderRef]
        if selling:
            assert a.amounts("alpha", "XYZ") == (1, 1)
        if first == "execution":
            executed(b, packet, 1)
        elif first == "status":
            update(b, oid, "Filled", 1, 0, at=T + timedelta(milliseconds=1))
        original(
            b,
            packet,
            1,
            state="Filled",
            filled=reported,
            at=T + timedelta(milliseconds=2),
        )
        if first != "status":
            assert order.confirming and not order.terminal
            if selling and first == "terms":
                assert a.amounts("alpha", "XYZ") == (1, 0)
            update(b, oid, "Filled", 1, 0, at=T + timedelta(milliseconds=3))
        assert order.terminal and not order.confirming
        if first != "execution":
            assert not order.settled and order.filled == 0
            executed(b, packet, 1)
        assert order.settled and order.filled == 1
    assert len(a.writes) == 2 and len(a.fills) == 2
    assert not a.unsettled and not a.net() and a.mode == "ACTIVE"


@pytest.mark.parametrize("cancel_first", [False, True])
@pytest.mark.parametrize("selling", [False, True])
def test_conflicting_callback_while_fill_pending(
    client, monkeypatch, selling, cancel_first
):
    """全成与零撤交错时封存冲突。实际逐笔继续到达，停单后仍可保护，卖出不重复。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=12)
    b.readonly = False
    evidence = []
    commit = a.store.commit

    def retain(items, at):
        """只留已成功提交的原件，核实争议出现的时点。"""
        result = commit(items, at)
        evidence.extend(v for k, v in items if k == "mismatch")
        return result

    monkeypatch.setattr(a.store, "commit", retain)
    assert not ask(a, qty=1)
    packet = read(peer)
    if selling:
        original(b, packet, 1, state="Filled", filled=1)
        executed(b, packet, 1)
        packet = read(peer)
    oid = packet.orderId
    ref = packet.order.orderRef
    contract, terms, state = original(b, packet, 1)
    update(b, oid, "Submitted", 0, 1)
    if not cancel_first:
        original(b, packet, 1, state="Filled", at=T + timedelta(milliseconds=1))
        assert a.orders[ref].confirming
    ns = time.monotonic_ns()
    at = T + timedelta(milliseconds=2)
    args = (oid, "Cancelled", 0, 0, 0.0, 100 + oid, 0, 0.0, 9, "", 0.0)
    b.link.receipts.push(Incoming(ns, at, "orderStatus", args))
    if cancel_first:
        state.status = "Filled"
        ns += 1
        b.link.receipts.push(
            Incoming(ns, at, "openOrder", (oid, contract, terms, state))
        )
    b._drain(a)
    assert a.mode == "HALTED" and not a.trusted
    assert a.orders[ref].confirming and a.orders[ref].reserved == 1
    assert ref in a.unsettled and not a.orders[ref].settled
    assert a.amounts("alpha", "XYZ") == (int(selling), 0)
    assert len(evidence) == 1 and evidence[0]["reason"] == "ibkr_order_conflict"
    raw = evidence[0]["raw"]
    assert raw["status"]["status"] == "Cancelled" and raw["terms"]["status"] == "Filled"
    assert raw["ns"] == ns and raw["status"]["at"] == at
    executed(b, packet, 1)
    update(b, oid, "Filled", 1, 0, at=T + timedelta(milliseconds=3))
    assert a.orders[ref].settled and not a.orders[ref].confirming
    assert a.mode == "HALTED" and len(a.writes) == 2
    if selling:
        assert not a.net() and not a.unsettled
    else:
        stop = read(peer)
        assert stop.order.orderType == "STP" and stop.order.action == "SELL"
        original(b, stop, 1, state="PreSubmitted", filled=0)
        assert a.net() == {"XYZ": 1} and a.amounts("alpha", "XYZ") == (1, 1)


@pytest.mark.parametrize("split", [False, True])
def test_queued_terminal_and_execution(client, split):
    """同批先收逐笔、新终态、同票累计量，分批时也按第一笔保护，逐笔只影响一次。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    c, order, state = original(b, buy, 1)
    update(b, 27, "Submitted", 0, 1)
    x = Execution()
    x.acctNumber = b.link.account
    x.clientId, x.orderId, x.permId = 9, 27, 127
    x.orderRef, x.side, x.execId = buy.order.orderRef, "BOT", "a.b.01.01"
    x.time = "20250106 10:00:00 US/Eastern"
    x.price, x.shares, x.cumQty = 100.0, Decimal(1), Decimal(1)
    state.status = "Filled"
    ns = time.monotonic_ns()
    b.link.receipts.push(Incoming(ns, T, "execDetails", (-1, c, x)))
    t = T + timedelta(milliseconds=1)
    b.link.receipts.push(Incoming(ns + 1, t, "openOrder", (27, c, order, state)))
    if split:
        b._drain(a)
        assert a.orders[x.orderRef].confirming and len(a.writes) == 2
    values = (27, "Filled", 1, 0, 100.0, 127, 0, 100.0, 9, "", 0.0)
    b.link.receipts.push(Incoming(ns + 2, t, "orderStatus", values))
    b.link.receipts.push(Incoming(ns + 3, t, "execDetails", (101, c, x)))
    b._drain(a)
    stop = read(peer)
    assert stop.orderId == 28 and stop.order.orderType == "STP"
    assert a.orders[x.orderRef].settled and len(a.orders) == len(a.writes) == 2
    assert len(a.fills) == 1 and a.amounts("alpha", "XYZ") == (1, 0)
    lot = a.positions["alpha", "XYZ"]
    assert lot.gap_at == T and lot.gap_ns == ns
    a.guard_recovery()
    assert a.mode == "HALTED" and a.trusted
    original(b, stop, 1, state="PreSubmitted", filled=0, at=t)
    assert a.amounts("alpha", "XYZ") == (1, 1) and not lot.gap_qty
    a.guard_recovery()
    assert a.mode == "HALTED" and len(a.writes) == 2


@pytest.mark.parametrize(
    "difference", ["none", "quantity", "price", "account", "ref", "conid", "revision"]
)
def test_queued_duplicate_at_stop(client, difference):
    """同一逐笔随查询重报仍可首挂。身份、数量、价格或修订不同须先核实。"""
    from copy import copy

    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    x = Execution()
    x.acctNumber = b.link.account
    x.clientId, x.orderId, x.permId = 9, 27, 127
    x.orderRef, x.side, x.execId = buy.order.orderRef, "BOT", "a.b.01.01"
    x.time = "20250106 10:00:00 US/Eastern"
    x.price, x.shares, x.cumQty = 100.0, Decimal(1), Decimal(1)
    queued = copy(x)
    contract = copy(b.symbols["XYZ"])
    if difference == "quantity":
        queued.shares = Decimal(2)
    if difference == "price":
        queued.price = 101.0
    if difference == "account":
        queued.acctNumber = "DU_TEST_ELSEWHERE"
    if difference == "ref":
        queued.orderRef = "outside"
    if difference == "conid":
        contract.conId += 1
    if difference == "revision":
        queued.execId = "a.b.01.02"
    a.before_write = lambda: b.link.receipts.push(
        Incoming(time.monotonic_ns(), T, "execDetails", (49, contract, queued))
    )
    receipt(b, "execDetails", -1, b.symbols["XYZ"], x)
    a.before_write = None
    assert len(a.fills) == 1 and len(b.link.receipts.items) == 1
    if difference == "none":
        assert read(peer).order.orderType == "STP" and len(a.writes) == 2
        b._drain(a)
        assert len(a.fills) == 1 and a.mode == "ACTIVE" and len(a.orders) == 2
    else:
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)


@pytest.mark.parametrize(
    "difference",
    [
        "status",
        "terms",
        "new_fill",
        "new_status",
        "new_perm",
        "new_terms",
        "new_account",
        "new_contract",
    ],
)
def test_queued_repeat_after_partial(client, difference):
    """首笔成交触发保护。已经确认的同票原件重报可通过，变更条款、状态和身份时仍先核实。"""
    from copy import copy

    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    c, o, state = original(b, buy, 2, filled=1)
    update(b, 27, "Submitted", 1, 1)
    assert a.orders["buy1"].report.filled == 1
    c = copy(c)
    if difference == "new_contract":
        c.conId += 1
    if difference == "new_account":
        o.account = "DU_OTHER"
    if difference == "new_terms":
        o.lmtPrice -= 0.01
    if difference in {"terms", "new_terms", "new_contract", "new_account"}:
        name, args = "openOrder", (27, c, o, state)
    else:
        status = "Cancelled" if difference == "new_status" else "Submitted"
        filled = Decimal(2 if difference == "new_fill" else 1)
        perm = 128 if difference == "new_perm" else 127
        name, args = (
            "orderStatus",
            (27, status, filled, 2 - filled, 100.0, perm, 0, 100.0, 9, "", 0.0),
        )
    a.before_write = lambda: b.link.receipts.push(
        Incoming(time.monotonic_ns(), T, name, args)
    )
    executed(b, buy, 1)
    a.before_write = None
    assert len(b.link.receipts.items) == 1
    if difference in {"status", "terms"}:
        assert read(peer).order.orderType == "STP" and len(a.writes) == 2
        b._drain(a)
        assert len(a.fills) == 1 and len(a.orders) == 2 and a.mode == "ACTIVE"
    else:
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)


@pytest.mark.parametrize("status", ["PreCancelled", "PendingCancel"])
@pytest.mark.parametrize("left", [0, 2])
def test_cancel_is_unconfirmed_until_final(client, status, left):
    """撤单请求或目的地未确认均须预留。迟到的一股先保护，零余量不能替代最终回报。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    original(b, buy, 2, filled=0)
    update(b, 27, status, 0, left)
    order = a.orders["buy1"]
    assert order.report.state == "canceling" and not order.settled
    assert order.reserved == 2 and a.budget()["reserved"] == 201
    executed(b, buy, 1)
    stop = read(peer)
    assert stop.order.orderType == "STP" and int(stop.order.totalQuantity) == 1
    assert order.reserved == 1 and order.filled == 1
    update(b, 27, "Cancelled", 1, 0)
    assert order.settled and not order.reserved and a.net() == {"XYZ": 1}
    original(b, stop, 1, state="PreSubmitted", filled=0)
    assert a.amounts("alpha", "XYZ") == (1, 1)


@pytest.mark.parametrize("source", ["terms", "status"])
def test_ibkr_order_warning_keeps_responsibility(client, source):
    """警告不证明订单已撤、可成交或足额在场。核实原票后保持停单。"""
    a, b, peer = client
    b.readonly = False
    a.clock = lambda: T + timedelta(milliseconds=10)
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    assert a.amounts("alpha", "XYZ") == (1, 1)
    at = T + timedelta(milliseconds=1)
    if source == "status":
        update(b, stop.orderId, "WarnState", 0, 1, at=at)
    else:
        original(b, stop, 1, state="WarnState", filled=0, at=at)
    assert a.mode == "HALTED" and a.reason == "ibkr_order_warning"
    assert a.amounts("alpha", "XYZ") == (1, 0)
    assert a.positions["alpha", "XYZ"].gap_at == at
    update(b, stop.orderId, "PreSubmitted", 0, 1, at=T + timedelta(milliseconds=2))
    assert a.mode == "HALTED" and len(a.writes) == 2
    assert a.amounts("alpha", "XYZ") == (1, 1)


@pytest.mark.parametrize(
    "status,method",
    [
        ("WarnState", "terms"),
        ("PreCancelled", "terms"),
        ("PendingCancel", "terms"),
        ("UnsupportedStatus", "terms"),
        ("UnsupportedStatus", "status"),
    ],
)
def test_uncertain_stop_needs_current_receipt(client, status, method):
    """缺少累计量或出现未知状态时保留原件和潜在卖量，恢复同票不重复通知策略。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    prior = len(a.feedback["alpha"].items)
    at = T + timedelta(milliseconds=1)
    if method == "terms":
        original(b, stop, 1, state=status, at=at)
    else:
        update(b, stop.orderId, status, 0, 1, at=at)
    ticket = a.orders[stop.order.orderRef]
    assert ticket.confirming and not ticket.settled
    assert a.amounts("alpha", "XYZ") == (1, 0)
    assert a.positions["alpha", "XYZ"].gap_at == at and len(a.writes) == 2
    if status in {"WarnState", "UnsupportedStatus"}:
        assert a.mode == "HALTED" and not a.trusted
    original(
        b, stop, 1, state="PreSubmitted", filled=0, at=T + timedelta(milliseconds=2)
    )
    assert not ticket.confirming and a.amounts("alpha", "XYZ") == (1, 1)
    assert not a.positions["alpha", "XYZ"].gap_qty and len(a.writes) == 2
    assert len(a.feedback["alpha"].items) == prior


@pytest.mark.parametrize(
    "status",
    [
        "UnsupportedStatus",
        "WarnState",
        "PreCancelled",
        "Filled",
        "conflict",
        "status_only",
    ],
)
def test_refresh_uncertain_stop(client, monkeypatch, status):
    """重连时原票不全或冲突。按实际余仓保留责任，继续核对，禁止多挂一张。"""
    from qrs.execution.ib_events import Terms

    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=20)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    ticket = a.orders[stop.order.orderRef]
    at = T + timedelta(milliseconds=4)
    raw = dict(orders=[], completed=[], statuses=[], executions=[], fees=[])
    if status == "status_only":
        raw["statuses"].append(
            dict(
                ticket="9:28",
                client=9,
                perm=128,
                parent=0,
                status="Filled",
                filled=1,
                remaining=0,
                at=at,
            )
        )
    else:
        row = dict(b.terms.terms["9:28"], status=status, filled=None, at=at)
        if status == "conflict":
            original(b, stop, 1, state="Filled", at=T + timedelta(milliseconds=1))
            row.update(status="Cancelled", filled=0)
        raw["orders"].append(row)
    b.proof = {"contracts": {"XYZ": {"orders": "GTC,STP"}}}
    b.terms = Terms(b.g)
    snap = snapshot(
        at=at,
        cash_unit=Decimal(".0001"),
        cash=9900,
        positions={"XYZ": 1},
        open_tickets=[r["ticket"] for r in raw["orders"]],
    )
    queried(b, monkeypatch, raw, snap)
    ns, facts, current = b.refresh(a)
    for fact, source, received, arrived in facts:
        a.mark(received)
        a.receive(fact, source, arrived_at=arrived)
    a.mark(ns)
    assert not a.reconcile(current)
    a.guard_recovery()
    a.flush()
    assert a.mode == "HALTED" and ticket.confirming
    assert a.amounts("alpha", "XYZ") == (1, 0) and len(a.writes) == 2
    assert a.positions["alpha", "XYZ"].gap_at == (
        T + timedelta(milliseconds=1) if status == "conflict" else at
    )
    original(
        b, stop, 1, state="PreSubmitted", filled=0, at=at + timedelta(milliseconds=1)
    )
    if status in {"Filled", "conflict", "status_only"}:
        if status == "status_only":
            # 此前已有足额累计量，补到同票条款即可确认终态，仍须等待独立逐笔。
            assert ticket.terminal and ticket.report.state == "filled"
            assert ticket.report.filled == 1 and ticket.filled == 0
        else:
            assert ticket.confirming
        assert not ticket.settled and a.amounts("alpha", "XYZ") == (1, 0)
        update(b, 28, "Filled", 1, 0, at=at + timedelta(milliseconds=2))
        executed(b, stop, 1)
        assert ticket.settled and not a.net()
    else:
        assert not ticket.confirming and a.amounts("alpha", "XYZ") == (1, 1)
    assert a.mode == "HALTED" and len(a.writes) == 2


def test_repeat_requires_same_effective_terms(client):
    """同一份旧条款晚于撤单状态重报，重算含义改变时不得跳过，也不能改动队首事实。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    args = original(b, buy, 2, filled=0)
    update(b, 27, "Submitted", 0, 2)
    event = Incoming(
        time.monotonic_ns(), T + timedelta(seconds=1), "openOrder", (27, *args)
    )
    assert b._confirmed_repeat(event)
    update(b, 27, "PendingCancel", 0, 2)
    assert a.orders["buy1"].report.state == "canceling"
    assert not b._confirmed_repeat(event)
    assert b.terms.terms["9:27"]["at"] == T
    assert b.terms.status["9:27"]["status"] == "PendingCancel"


@pytest.mark.parametrize("key", ["ticket", "execution", "correction", "order", "other"])
def test_crossed_identity_before_protection(client, key):
    """另一只证券的回报若同时指向本仓原票或已入账逐笔，须在写出前发现归属争议。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    entry = "cross.test.01.01"

    def arrive():
        """新回报宣称是另一只股票，同时保留一个可以追溯到旧仓的编号。"""
        a.before_write = None
        contract = b.symbols["ABC"]
        if key == "order":
            o = Order()
            o.account = b.link.account
            o.clientId, o.orderId, o.permId = 9, buy.orderId, 2891
            o.orderRef, o.action, o.orderType, o.tif = "outside", "SELL", "LMT", "DAY"
            o.filledQuantity, o.totalQuantity, o.lmtPrice = Decimal(0), Decimal(1), 99.0
            state = OrderState()
            state.status = "Submitted"
            b.link.receipts.openOrder(o.orderId, contract, o, state)
            return
        x = Execution()
        x.acctNumber = b.link.account
        x.clientId, x.orderId = (9, buy.orderId) if key == "ticket" else (44, 12)
        x.execId = {"execution": entry, "correction": "cross.test.01.02"}.get(
            key, "separate.test.01.01"
        )
        x.orderRef, x.side, x.permId = "outside", "BOT", 2891
        x.time = "20250106 10:00:00 US/Eastern"
        x.price, x.shares, x.cumQty = 99.0, Decimal(1), Decimal(1)
        b.link.receipts.execDetails(-1, contract, x)

    a.before_write = arrive
    executed(b, buy, 1, entry=entry)
    if key == "other":
        assert read(peer).order.orderType == "STP"
    else:
        assert len(a.writes) == 1
    b._drain(a)
    a.mark()
    a.flush()
    assert a.mode == "HALTED" and not a.trusted
    assert a.net() == {"XYZ": 1} and set(a.fills) == {entry}
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)
    if key != "other":
        assert a.quantity_review["XYZ"] == ("order" if key == "order" else "fill")
        assert a.waiting["alpha", "XYZ"] == "quantity_unverified"


@pytest.mark.parametrize("kind", ["fill", "order", "elsewhere", "prior", "buy"])
def test_pending_sale(client, kind):
    """写前已到达外部卖出回报。同标的先核清数量，其他证券及前日成交不阻断原仓保护。"""
    a, b, peer = client
    b.readonly = False
    if kind != "buy":
        assert not ask(a, qty=1)
        buy = read(peer)
        original(b, buy, 1, state="Filled", filled=1)
    symbol = "ABC" if kind == "elsewhere" else "XYZ"
    contract = b.symbols[symbol]

    def arriving():
        """在写入连接的最终检查处投递未归属的原生回报。"""
        a.before_write = None
        if kind == "order":
            o = Order()
            o.account = b.link.account
            o.clientId, o.orderId, o.permId = 44, 12, 2891
            o.orderRef, o.action, o.orderType, o.tif = "outside", "SELL", "LMT", "DAY"
            o.filledQuantity, o.totalQuantity, o.lmtPrice = Decimal(0), Decimal(1), 99.0
            state = OrderState()
            state.status = "Submitted"
            b.link.receipts.openOrder(o.orderId, contract, o, state)
            return
        x = Execution()
        x.acctNumber = b.link.account
        x.clientId, x.orderId, x.permId = 44, 12, 2891
        x.orderRef, x.side, x.execId = "outside", "SLD", "a.b.01.01"
        x.time = (
            "20250103" if kind == "prior" else "20250106"
        ) + " 10:00:00 US/Eastern"
        x.price, x.shares, x.cumQty = 99.0, Decimal(1), Decimal(1)
        b.link.receipts.execDetails(-1, contract, x)

    a.before_write = arriving
    if kind == "buy":
        assert not ask(a)
    else:
        executed(b, buy, 1)
    if kind == "elsewhere":
        assert read(peer).order.orderType == "STP"
    else:
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)
    b._drain(a)
    a.mark()
    a.flush()
    if kind == "prior":
        assert read(peer).order.orderType == "STP" and a.mode == "ACTIVE"
        return
    assert a.mode == "HALTED" and not a.trusted
    if kind in ("order", "fill"):
        assert a.amounts("alpha", "XYZ") == (0, 0)
        assert a.waiting["alpha", "XYZ"] == "quantity_unverified"
        assert ask(a, "manual", qty=-1, manual=True, ttl=15)
        clean = snapshot(positions={"XYZ": 1}, cash="9900", cash_unit=".0001")
        assert a.reconcile(clean) == (kind == "order")
        a.flush()
        if kind == "order":
            assert read(peer).order.orderType == "STP" and a.mode == "HALTED"
        else:
            with pytest.raises(BlockingIOError):
                peer.recv(1)
    elif kind == "buy":
        assert not a.writes


@pytest.mark.parametrize("route", ["stream", "restart", "same_batch", "distinct"])
def test_execution_correction(client, monkeypatch, route):
    """股票成交末段更正须冻结核账。独立分笔、重报和断线后补发分别处理。"""
    from qrs.execution.ib_events import Terms

    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    original_id = "000000a1.000000b2.01.01"
    revised_id = "000000a1.000000b2.01.02"
    executed(b, buy, 1, entry=original_id)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted")
    update(b, 28, "PreSubmitted", 0, 1)
    executed(b, buy, 1, entry=original_id)
    assert a.amounts("alpha", "XYZ") == (1, 1) and a.mode == "ACTIVE"
    if route == "distinct":
        executed(b, buy, 2, entry="000000a1.000000b2.02.01")
        assert len(a.fills) == 2 and a.mode == "ACTIVE"
        assert int(read(peer).order.totalQuantity) == 2
        return
    if route == "stream":
        original(b, buy, 2, filled=1)
        old = snapshot(
            positions={"XYZ": 1},
            cash="9900",
            cash_unit=".0001",
            open_tickets=["9:27", "9:28"],
        )
        assert a.reconcile(old)
        executed(b, buy, 1, entry=revised_id)
        assert a.mode == "HALTED" and not a.trusted
        assert not a.reconcile(old)
        assert ask(a, "sell", qty=-1, manual=True, ttl=15)
    else:
        b.proof = {"contracts": {"XYZ": {"orders": "LMT,STP,GTC"}}}
        b.terms = Terms(b.g)
        prior = a.original_fills[original_id]
        rows = [dict(prior, entry=revised_id)]
        if route == "same_batch":
            rows = [
                dict(prior, entry="000000a1.000000b2.02.01"),
                dict(prior, entry="000000a1.000000b2.02.02"),
            ]
        raw = dict(orders=[], completed=[], statuses=[], executions=rows, fees=[])
        queried(b, monkeypatch, raw, snapshot())
        with pytest.raises(Denied, match="更正"):
            b.refresh(a)
    assert a.cash == 9900 and list(a.fills) == [original_id]
    assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2


def completed_frame(b, buy, *, filled=0, perm=127, client=0, number=0):
    """用官方解码器读缺客户号或本地单号的已结束原票。保留永久编号与客户引用。"""
    from ibapi.decoder import CompletedOrderProto, Decoder

    msg = CompletedOrderProto(
        order=buy.order,
        contract=buy.contract,
        orderState=dict(status="Filled" if filled else "Cancelled"),
    )
    msg.order.ClearField("clientId")
    msg.order.ClearField("orderId")
    if client:
        msg.order.clientId = client
    if number:
        msg.order.orderId = number
    msg.order.permId = perm
    msg.order.filledQuantity = str(filled)
    msg.order.totalQuantity = "0"
    Decoder(b.link.receipts, 226).processCompletedOrderMsgProtoBuf(
        msg.SerializeToString()
    )
    (e,) = b.link.batch()
    assert e.name == "completedOrder"
    e = Incoming(e.ns, T, e.name, e.args)
    row = b._parse(e)
    assert (row["client"], row["order"]) == (client, number)
    return e, row


@pytest.mark.parametrize("source", ["history", "live", "execution", "status"])
def test_missing_completed_ids(client, monkeypatch, source):
    """只有可回查的永久编号与原引用同时吻合，才用本地原票核销已结束单。"""
    from qrs.execution.ib_events import Terms

    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    if source in {"history", "live"}:
        original(b, buy, 1, filled=0)
    e, row = completed_frame(b, buy, filled=int(source == "execution"))
    if source == "live":
        b._handle_order(a, e, row)
        assert a.orders["buy1"].settled and a.orders["buy1"].ticket == "9:27"
    else:
        b.proof = {"contracts": {}}
        b.terms = Terms(b.g)
        raw = dict(orders=[], completed=[row], statuses=[], executions=[], fees=[])
        if source == "execution":
            raw["executions"].append(
                dict(
                    ref="buy1",
                    ticket="9:27",
                    client=9,
                    order=27,
                    perm=127,
                    entry="trade-27",
                    side="BOT",
                    quantity=1,
                    price=100,
                    time="20250106 10:00:00 US/Eastern",
                    contract=row["contract"],
                    at=T,
                    cumulative=1,
                )
            )
        elif source == "status":
            raw["statuses"].append(
                dict(
                    ticket="9:27",
                    client=9,
                    perm=127,
                    status="Cancelled",
                    filled=0,
                    remaining=0,
                    parent=0,
                    at=T,
                )
            )
        queried(b, monkeypatch, raw, snapshot())
        _, facts, _ = b.refresh(a)
        report, evidence, received, arrived = next(iter(facts))
        required = [row, *raw["executions"], *raw["statuses"]]
        assert arrived == T and received == max(r["ns"] for r in required)
        assert report.ticket == "9:27" and report.broker_ref == "127"
        assert report.state == ("filled" if source == "execution" else "canceled")
        assert evidence["terms"]["ticket"] == "0:0"
        assert (
            evidence["identity_source"]
            == {
                "execution": "execDetails",
                "history": "ledger",
                "status": "orderStatus",
            }[source]
        )
    assert row["ticket"] == "0:0" and len(a.writes) == 1


@pytest.mark.parametrize(
    "case", ["unknown", "client", "number", "perm", "contract", "conflict"]
)
def test_completed_requires_proof(client, case):
    """不按相似订单猜测，身份未定或冲突均不能据此释放原单。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    e, row = completed_frame(
        b,
        buy,
        client=11 if case == "client" else 0,
        number=91 if case == "number" else 0,
        perm=128 if case == "perm" else 127,
    )
    if case == "unknown":
        b._handle_order(a, e, row)
        assert a.orders["buy1"].pending is not None
    elif case == "conflict":
        from qrs.execution.ibkr import Inquiry

        q = Inquiry(b.link, completed=True)
        q.accept(e, row)
        q.accept(e, row)
        with pytest.raises(ValueError, match="已结束单"):
            q.accept(e, dict(row, ref="another"))
    else:
        original(b, buy, 1, filled=0)
        if case == "contract":
            row = dict(row, contract=dict(row["contract"], con_id=999))
        with pytest.raises(ValueError, match="冲突|合约"):
            b._handle_order(a, e, row)
    assert not a.orders["buy1"].settled and a.orders["buy1"].reserved == 1
    assert len(a.writes) == 1


def test_refresh_keeps_fee_for_execution_not_yet_seen(client, monkeypatch):
    """重连回读先拿到费用。开账前已知的旧逐笔留在原件，新费用等逐笔确认。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    order = read(peer)
    b.proof = {"contracts": {}}
    fee = dict(entry="fill-27-1", amount=1.03, currency="USD", at=T, realized=0.0)
    raw = dict(
        orders=[],
        completed=[],
        statuses=[],
        executions=[
            dict(entry="old", ref="before", time="20250103 15:59:00 US/Eastern")
        ],
        fees=[dict(fee, entry="old"), fee],
    )
    queried(b, monkeypatch, raw, snapshot())
    _, facts, _ = b.refresh(a)
    ((item, original_fee, ns, at),) = facts
    assert at == T and ns == fee["ns"]
    assert original_fee == fee
    assert a.receive(item, original_fee)
    a.commit()
    assert a.cash == 10000 and not a.fees
    executed(b, order, 1)
    assert a.cash == Decimal("9898.97") and not a.unassigned_fees
    assert read(peer).order.orderType == "STP"


@pytest.mark.parametrize("first", ["fee", "prior", "baseline", "restart"])
def test_prior_session_fee_does_not_enter_new_account(client, monkeypatch, first):
    """网关查询重放前日逐笔和费用。新库按原币开账，既不重复扣费，也不遗留假待核。"""
    a, b, _ = client
    old = dict(entry="previous.1", ref="other", time="20250103 15:59:00 US/Eastern")
    fee = dict(entry=old["entry"], amount=1.01, currency="USD", at=T, realized=12.0)

    def feed(name, row):
        """按时间和归属先后交付同一对原件。"""
        b._handle_order(a, Incoming(time.monotonic_ns(), T, name, ()), row)

    if first in {"fee", "restart"}:
        feed("commissionAndFeesReport", fee)
        assert old["entry"] in a.unassigned_fees and a.cash == 10000
    if first in {"baseline", "restart"}:
        b.proof = {"contracts": {}}
        raw = dict(orders=[], completed=[], statuses=[], executions=[old], fees=[fee])
        queried(b, monkeypatch, raw, snapshot())
        _, facts, _ = b.refresh(a)
        assert not list(facts)
    else:
        feed("execDetails", old)
    for _ in range(2):
        feed("commissionAndFeesReport", fee)
        feed("execDetails", old)
    assert not a.fees and not a.unassigned_fees and not a.fills
    assert a.cash == 10000 and not a.feedback["alpha"].items
    with pytest.raises(ValueError, match="费用"):
        feed("commissionAndFeesReport", dict(fee, amount=1.12))


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "late",
        "unrelated",
        "today",
        "fee_changed",
        "trade_changed",
        "again",
        "changed_currency",
        "duplicate_fee",
        "duplicate_trade",
        "no_first_fee",
    ],
)
def test_opening_proof_survives_broker_history_cutoff(
    client, tmp_path, monkeypatch, case
):
    """券商次日可见期缩短时，用开账原件核实旧费。孤费和冲突不能推定为已核。"""
    from contextlib import closing

    active, b, _ = client
    old = dict(entry="old.1", ref="yesterday", time="20250103 15:59:00 US/Eastern")
    if case == "today":
        old["time"] = "20250106 10:00:00 US/Eastern"
    fee = dict(entry=old["entry"], amount=1.01, currency="USD", at=T, realized=12.0)
    opening = dict(executions=[old], fees=[fee])
    if case == "unrelated":
        opening["executions"] = []
    if case == "duplicate_trade":
        opening["executions"].append(old)
    if case == "duplicate_fee":
        opening["fees"].append(fee)
    if case == "no_first_fee":
        opening["fees"] = []
    empty = dict(orders=[], completed=[], statuses=[], executions=[], fees=[])
    path = tmp_path / "first.journal"
    with closing(Journal(path, create=True)) as j:
        a = Account(j, active.clock, b)
        a.prepare(active.scope, "r1")
        a.record("evidence", operation="claim", original=opening)
        a.claim(snapshot())
        if case != "late":
            # 早期版本保留了原件，却没有把迟来的费用与开账前逐笔关联。
            pending = dict(fee, at=T + timedelta(seconds=4))
            if case == "fee_changed":
                pending["amount"] = 0.91
            a.receive(b.terms.fee(pending), pending)
        a.record("evidence", operation="resume", original=empty)
        a.commit()
    b.proof = {"contracts": {}}
    if case == "trade_changed":
        empty["executions"] = [dict(old, ref="replaced")]
    if case == "again":
        empty["executions"] = [dict(old, request=49, at=T)]
        empty["fees"] = [dict(fee, at=T + timedelta(seconds=9))]
    if case == "changed_currency":
        empty["fees"] = [dict(fee, currency="HKD")]
    queried(b, monkeypatch, empty, snapshot())
    with closing(Journal(path)) as j:
        a = Account(j, active.clock, b)
        if case in {
            "today",
            "fee_changed",
            "trade_changed",
            "duplicate_fee",
            "duplicate_trade",
            "changed_currency",
        }:
            with pytest.raises((Denied, ValueError)):
                b.refresh(a)
            assert old["entry"] in a.unassigned_fees and not a.prior_fees
            assert not a.staged and not j.failed
            return
        _, facts, _ = b.refresh(a)
        assert not list(facts)
        if case == "unrelated":
            assert old["entry"] in a.unassigned_fees and not a.prior_fees
            return
        b._handle_order(a, Incoming(1, T, "commissionAndFeesReport", ()), fee)
        assert not a.unassigned_fees and len(a.prior_fees) == 1
        assert a.cash == 10000 and not a.feedback["alpha"].items
        a.commit()
    with closing(Journal(path, readonly=True)) as j:
        a = Account(j, active.clock, b)
        assert a.cash == 10000 and not a.unassigned_fees and not a.fees
        assert a.prior_fees[old["entry"]].amount == Decimal("1.01")


def test_fee_conflict_before_execution(client):
    """同一逐笔的费用先到，重复回放不得改变金额，未核明归属前不影响现金。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    order = read(peer)
    early = SimpleNamespace(
        execId="fill-27-1", commissionAndFees=1.03, currency="USD", realizedPNL=0.0
    )
    receipt(b, "commissionAndFeesReport", early)
    receipt(b, "commissionAndFeesReport", early)
    assert a.cash == 10000 and not a.fees and not a.feedback["alpha"].items
    early.commissionAndFees = 1.04
    with pytest.raises(ValueError, match="费用"):
        receipt(b, "commissionAndFeesReport", early)
    executed(b, order, 1)
    stop = read(peer)
    assert stop.order.orderType == "STP" and int(stop.order.totalQuantity) == 1
    assert a.cash == Decimal("9898.97") and not a.unassigned_fees
    assert a.fees["fill-27-1"].amount == Decimal("1.03")
    assert [type(f).__name__ for f in a.feedback["alpha"].items] == ["Fill", "Fee"]


def test_ibkr_frames_and_quantity(client):
    """先到逐笔立即保护，下一笔增量同票补量，旧票和迟到费用均不重复出售。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    order = read(peer)
    assert (
        order.orderId == 27
        and order.contract.conId == 410
        and order.order.account == b.link.account
    )
    assert (
        order.order.orderRef == "buy1"
        and order.order.orderType == "LMT"
        and order.order.tif == "DAY"
    )
    assert not order.order.outsideRth and int(order.order.totalQuantity) == 2
    assert a.orders["buy1"].ticket == "9:27" and len(a.writes) == 1
    executed(b, order, 1)
    stop = read(peer)
    assert stop.orderId == 28 and stop.order.action == "SELL"
    assert (stop.order.orderType, stop.order.auxPrice, stop.order.tif) == (
        "STP",
        95,
        "GTC",
    )
    assert int(stop.order.totalQuantity) == 1 and a.amounts("alpha", "XYZ") == (1, 0)
    original(b, stop, 1, perm=0)
    assert a.amounts("alpha", "XYZ") == (1, 0)
    update(b, 28, "PreSubmitted", 0, 1)
    original(b, stop, 1, state="PreSubmitted")
    assert a.amounts("alpha", "XYZ") == (1, 1)
    update(b, 27, "Filled", 2, 0)
    original(b, order, 2, state="Filled")
    assert a.orders["buy1"].terminal and "buy1" in a.unsettled
    executed(b, order, 1)
    executed(b, order, 2)
    increased = read(peer)
    assert increased.orderId == 28 and increased.order.orderRef == stop.order.orderRef
    assert int(increased.order.totalQuantity) == 2
    assert a.amounts("alpha", "XYZ") == (2, 0)
    original(b, stop, 1, state="PreSubmitted")
    assert a.amounts("alpha", "XYZ") == (2, 0)
    original(b, increased, 2, state="PreSubmitted")
    update(b, 28, "PreSubmitted", 0, 2)
    assert a.amounts("alpha", "XYZ") == (2, 2) and len(a.writes) == 3
    original(b, increased, 0, state="Filled", filled=2, completed=True)
    executed(b, increased, 1)
    executed(b, increased, 2)
    assert not a.unsettled and not a.net() and len(a.fills) == 4 and not a.fees
    fee = SimpleNamespace(
        execId="fill-27-1", commissionAndFees=1.03, currency="USD", realizedPNL=0.0
    )
    receipt(b, "commissionAndFeesReport", fee)
    receipt(b, "commissionAndFeesReport", fee)
    assert a.cash == Decimal("9984.97") and len(a.fees) == 1 and len(a.writes) == 3


def test_prior_fills_outside_current_contracts(client, tmp_path):
    """跨日移出已平证券后，按持久原件核对重复成交，拒绝新逐笔或合约变化。"""
    from qrs.execution.ib_events import Terms

    a, b, peer = client
    path = tmp_path / "original.journal"
    a.store.close()
    a = b.account = Account(Journal(path, create=True), lambda: T, b)
    try:
        a.prepare(b.s, "r1")
        a.claim(snapshot())
        permit(a, mode="ACTIVE", paused=False)
        a.receive(top())
        b.readonly = False
        assert not ask(a, qty=1)
        buy = read(peer)
        executed(b, buy, 1)
        stop = read(peer)
        original(b, buy, 1, state="Filled")
        update(b, 27, "Filled", 1, 0)
        original(b, stop, 0, state="Filled", filled=1, completed=True)
        executed(b, stop, 1)
        assert not a.net() and not a.unsettled and len(a.fills) == 2
        before = a.cash
        a.commit()
    finally:
        a.store.close()
    a = b.account = Account(Journal(path), lambda: T, b)
    b.terms = Terms(b.g.model_copy(update={"contracts": {"ABC": 411}}))
    try:
        executed(b, buy, 1)
        executed(b, stop, 1)
        assert not a.net() and a.cash == before and len(a.fills) == 2
        with pytest.raises(ValueError, match="合约"):
            executed(b, stop, 2)
        b.symbols["XYZ"].conId = 512
        with pytest.raises(ValueError, match="合约"):
            executed(b, buy, 1)
    finally:
        a.store.close()


@pytest.mark.parametrize("trigger", [2, 4])
@pytest.mark.parametrize("confirmed", [True, False])
def test_stop_trigger_readback(client, trigger, confirmed):
    """到站回报与已核清原票均须对照触发约定，净仓和票号相同不能掩盖触发方式变化。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    assert (
        stop.order.orderType == "STP"
        and stop.order.triggerMethod == 0
        and not stop.order.outsideRth
    )
    if confirmed:
        original(b, stop, 1, state="PreSubmitted", filled=0)
        assert a.amounts("alpha", "XYZ") == (1, 1)
    original(b, stop, 1, state="PreSubmitted", filled=0, trigger=trigger)
    assert a.mode == "HALTED" and a.amounts("alpha", "XYZ") == (1, 0)
    assert b.terms.terms["9:28"]["trigger_method"] == trigger
    check = snapshot(
        cash_unit=Decimal(".0001"),
        positions={"XYZ": 1},
        position_values={"XYZ": 100},
        cash=a.cash,
        open_tickets=["9:28"],
    )
    assert a.cash_check(check) is not None and not a.reconcile(check)
    update(b, 28, "PreSubmitted", 0, 1)
    assert a.amounts("alpha", "XYZ") == (1, 0) and len(a.writes) == 2
    original(b, stop, 1, state="PreSubmitted", filled=0)
    assert a.reconcile(check)
    a.flush()
    assert a.mode == "HALTED" and a.amounts("alpha", "XYZ") == (1, 1)
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize(
    "bid,offer,last",
    [(94.99, 95.03, 95.02), (95.01, 95.03, 94.99), (93, 100, 99)],
)
def test_raw_prices_never_fill_broker_stop(client, bid, offer, last):
    """买一先穿、成交先穿或价差扩大时，只认原票逐笔，行情不能替券商成交或再次卖出。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    assert stop.order.auxPrice == 95 and not stop.order.outsideRth
    original(b, stop, 1, state="PreSubmitted", filled=0)
    b.market.subscribe(("quote", "XYZ"), 101, 0)
    for name, args in (
        ("marketDataType", (1,)),
        ("tickPrice", (4, last, None)),
        ("tickPrice", (1, bid, None)),
        ("tickSize", (0, Decimal(1))),
        ("tickPrice", (2, offer, None)),
        ("tickSize", (3, Decimal(1))),
    ):
        b._data(Incoming(time.monotonic_ns(), T, name, (101, *args)), a)
        a.flush()
        assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2
    assert a.quotes["XYZ"].bid == Decimal(str(bid))
    original(b, stop, 1, state="Filled", filled=1)
    assert a.positions["alpha", "XYZ"].qty == 1
    executed(b, stop, 1)
    assert a.positions["alpha", "XYZ"].qty == 0 and len(a.writes) == 2
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


def test_ibkr_cancel(client):
    """只允许同一客户撤同一原票，撤单真实写出后仍等终态确认。"""
    a, b, peer = client
    b.readonly = False
    ask(a)
    order = read(peer)
    args = original(b, order, 2)
    update(b, 27, "Submitted", 0, 2)
    event = Incoming(time.monotonic_ns(), T, "openOrder", (27, *args))
    assert b._confirmed_repeat(event)
    a.cancel(
        "buy1",
        expected=a.epoch,
        operator="desk",
        action="cancel-1",
        expires_at=T + timedelta(seconds=20),
    )
    a.flush()
    assert read(peer, cancel=True).orderId == 27
    assert a.orders["buy1"].pending.op == "cancel" and a.budget()["reserved"] == 201
    assert not b._confirmed_repeat(event)
    update(b, 27, "Cancelled", 0, 0)
    assert not a.unsettled and a.budget()["reserved"] == 0


@pytest.mark.parametrize(
    "case",
    [
        "both",
        "notice",
        "status",
        "cash",
        "absent",
        "extra",
        "overdue",
        "halt",
        "restart",
    ],
)
def test_inquiry_during_acknowledged_cancel(client, case):
    """撤单已写出，券商尚在处理。等待期间冻结新增，独立账差和超期仍停单。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    original(b, buy, 2, filled=0)
    a.cancel(
        "buy1",
        expected=a.epoch,
        operator="desk",
        action="cancel-1",
        expires_at=T + timedelta(seconds=20),
    )
    a.flush()
    assert read(peer, cancel=True).orderId == 27
    now = T + timedelta(milliseconds=53)
    a.clock = lambda: now
    if case != "notice":
        update(b, 27, "PendingCancel", 0, 2)
    if case != "status":
        b._error(trading_error(27, 202), a)
    if case == "halt":
        permit(a, mode="HALTED")
    if case == "overdue":
        now = T + timedelta(seconds=a.scope.max_age)
        b._error(trading_error(27, 202, ms=9999), a)
    a.mark()
    epoch = a.epoch
    ids = {"absent": [], "extra": ["9:27", "9:28"]}.get(case, ["9:27"])
    check = snapshot(
        at=now,
        open_tickets=ids,
        cash=9999 if case == "cash" else 10000,
        cash_unit=Decimal(".0001"),
    )
    assert not a.reconcile(check)
    a.commit()
    assert not a.trusted and a.budget()["reserved"] == 201
    assert len(a.writes) == 2 and a.unsettled == {"buy1"}
    if case == "restart":
        a.guard_recovery()
    hold = case in {"cash", "absent", "extra", "overdue", "halt", "restart"}
    assert a.mode == ("HALTED" if hold else "ACTIVE")
    if not hold:
        assert a.epoch == epoch and ask(a, "blocked", symbol="ABC")
        assert len(a.writes) == 2
    now += timedelta(milliseconds=156)
    update(b, 27, "Cancelled", 0, 0, at=now)
    assert not a.unsettled and not a.trusted and a.budget()["reserved"] == 0
    assert a.reconcile(snapshot(at=now, cash_unit=Decimal(".0001")))
    assert a.mode == ("HALTED" if hold else "ACTIVE")


def test_ibkr_veto_inside_socket_lock(client):
    """写前最后时刻收到总禁令，实际对端零字节。"""
    a, b, peer = client
    b.readonly = False

    def forbid():
        """锁内重新读取控制。"""
        assert b.api.conn.lock.locked()
        permit(a, all_stopped=True)

    a.before_write = forbid
    ask(a)
    assert not a.writes and not a.unsettled and a.all_stopped
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize(
    "source,case,submit",
    [
        ("ibkr", "halt", False),
        ("ibkr", "other", True),
        ("ibkr", "delayed", False),
        ("ibkr", "lost_bid", False),
        ("ibkr", "zero_bid", False),
        ("ibkr", "zero_ask", False),
        ("ibkr", "pending_size", False),
        ("ibkr", "larger", True),
        ("ibkr", "same", True),
        ("ibkr", "updated", False),
        ("alpaca_iex", "disconnected", False),
        ("alpaca_iex", "invalid", False),
        ("alpaca_iex", "other", True),
        ("alpaca_iex", "same", True),
        ("alpaca_iex", "updated", False),
    ],
)
def test_invalidation_before_write(client, source, case, submit):
    """解码线程在最后一刻收到失效证据，只有依赖失效报价的交易被阻断。"""
    a, b, peer = client
    b.readonly = False
    b.g = b.g.model_copy(update={"quotes": source})
    a.receive(top().model_copy(update={"bid": Decimal("99.01")}))
    if source == "ibkr":
        b.market.subscribe(("quote", "XYZ"), 100, 0)
        b.market.subscribe(("quote", "ABC"), 101, 0)
        b.link.receipts.push(
            Incoming(time.monotonic_ns(), T, "marketDataType", (100, 1))
        )
        book_update(b, T, request=100, bid=99.01)
        b._drain(a)
    else:
        b.stream = SimpleNamespace(failure=None, received_ns=1)

    def interrupt():
        """在真实传输锁内插入回报，留在正常队列中供账户稍后处理。"""
        assert b.api.conn.lock.locked()
        a.before_write = None
        if source == "alpaca_iex":
            if case == "disconnected":
                b.stream.failure = "disconnected"
            elif case in {"same", "updated"}:
                from qrs.data.instruments.market_data_contracts import MarketQuote

                tick = MarketQuote(
                    instrument_id="XYZ",
                    market_at=T,
                    received_at=T,
                    feed="iex",
                    provider="alpaca",
                    coverage="single_venue_iex",
                    bid_lots=1,
                    ask_lots=2,
                    bid=99.01 if case == "same" else 99.02,
                    ask=100.0,
                )
                b.link.receipts.push(
                    Incoming(time.monotonic_ns(), T, "iex", ("quote", tick))
                )
            else:
                b.put(
                    (
                        "market_invalid_quote",
                        {"symbol": "ABC" if case == "other" else "XYZ"},
                    ),
                    1,
                )
        elif case == "delayed":
            b.link.receipts.marketDataType(100, 3)
        elif case == "lost_bid":
            b.link.receipts.tickPrice(100, 1, -1, None)
        elif case in {"zero_bid", "zero_ask", "larger"}:
            b.link.receipts.push(
                Incoming(
                    time.monotonic_ns(),
                    T,
                    "tickSize",
                    (
                        100,
                        3 if case == "zero_ask" else 0,
                        Decimal(70 if case == "larger" else 0),
                    ),
                )
            )
        elif case in {"same", "updated", "pending_size"}:
            b.link.receipts.push(
                Incoming(
                    time.monotonic_ns(),
                    T,
                    "tickPrice",
                    (100, 1, 99.02 if case == "updated" else 99.01, None),
                )
            )
            if case != "pending_size":
                b.link.receipts.push(
                    Incoming(time.monotonic_ns(), T, "tickSize", (100, 0, Decimal(50)))
                )
        else:
            b.link.receipts.error(
                101 if case == "other" else 100, 0, 10197, "market conflict", ""
            )

    a.before_write = interrupt
    assert not ask(a)
    assert bool(a.writes) == submit and a.mode == "ACTIVE"
    if submit:
        assert read(peer).order.orderRef == "buy1"
    else:
        assert (
            not a.unsettled and not a.proposals and not a.positions["alpha", "XYZ"].qty
        )
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)


@pytest.mark.parametrize(
    "trigger",
    [
        "age",
        "near_expiry",
        "prefetch",
        "idle",
        "paused",
        "position",
        "cash",
        "disabled",
        "write",
        "untrusted",
        "inflight",
        "queued",
        "after_read",
        "total_cash",
    ],
)
def test_account_subscription(client, monkeypatch, trigger):
    """两秒观察复用尚有效的原回读。订阅推送一旦否定前值或水位超龄，须重查。"""
    a, b, peer = client
    b.account_lock = True
    b._start(completed=True)
    request = b.query
    request.at = T
    who = b.link.account
    stream = b.link.receipts
    stream.updateAccountValue("AccountReady", "true", "", who)
    stream.updateAccountValue("NetLiquidation", "10000", "USD", who)
    stream.accountUpdateMulti(request.cash_id, who, "", "CashBalance", "10000", "USD")
    stream.accountDownloadEnd(who)
    stream.accountUpdateMultiEnd(request.cash_id)
    stream.positionEnd()
    stream.openOrderEnd()
    stream.execDetailsEnd(request.fill_id)
    stream.completedOrdersEnd()
    assert peer.recv(4096)
    peer.setblocking(False)
    monkeypatch.setattr(b, "_schedule", lambda *args: None)
    service = SimpleNamespace(a=a)
    b.pump(service)
    assert a.trusted and b.query is None

    def step(second):
        """只向前移动业务时钟，原回读时刻保持不变。"""
        a.clock = lambda: T + timedelta(seconds=second)
        a.mark()
        return b.sample(
            service,
            SimpleNamespace(event_id=f"at-{second}", quote_symbols=()),
            second * 10**9,
        )

    if trigger == "idle":
        a.clock = lambda: T + timedelta(seconds=12)
        a.mark()
        b.next_check = 0
        b.pump(service)
        assert b.query is None
        with pytest.raises(BlockingIOError):
            peer.recv(1)
        return
    for seconds in (2, 4, 6, 8):
        assert step(seconds) == seconds * 10**9 and a.snapshot.at == T
        assert b.query is None
    with pytest.raises(BlockingIOError):
        peer.recv(1)
    if trigger in {"prefetch", "paused"}:
        if trigger == "paused":
            permit(a, paused=True)
        a.clock = lambda: T + timedelta(seconds=9.1)
        a.mark()
        b.next_check = 0
        b.pump(service)
        if trigger == "paused":
            assert b.query is None
            with pytest.raises(BlockingIOError):
                peer.recv(1)
            return
        assert b.query and not b.query.complete and peer.recv(4096)
        assert step(10) is None and a.snapshot.at == T
        return
    if trigger == "near_expiry":
        assert step(9.9999) is None and b.query and peer.recv(4096)
        assert a.snapshot.at == T and not a.writes
        return
    if trigger in {"inflight", "queued"}:
        b.readonly = False
        a.receive(top(a.at))
        if trigger == "inflight":
            b._start(completed=True)
            assert peer.recv(4096)
        else:
            stream.accountUpdateMulti(
                request.cash_id, who, "", "CashBalance", "9999", "USD"
            )
        assert not ask(a)
        assert a.mode == "ACTIVE" and not a.writes and not a.unsettled
        with pytest.raises(BlockingIOError):
            peer.recv(1)
        return
    if trigger == "position":
        stream.position(who, b.symbols["XYZ"], 2, 99)
    elif trigger == "after_read":
        b.last_sample = "at-9", 9 * 10**9
        b.latest_change = T + timedelta(seconds=8)
    elif trigger == "total_cash":
        stream.updateAccountValue("TotalCashValue", "9999", "USD", who)
    elif trigger == "cash":
        stream.accountUpdateMulti(
            request.cash_id, who, "", "CashBalance", "9999", "USD"
        )
    elif trigger == "disabled":
        stream.updateAccountValue("AccountReady", "false", "", who)
    elif trigger == "write":
        b.latest_change = T + timedelta(seconds=8)
    elif trigger == "untrusted":
        a.mismatch("unknown", {})
    b._drain(a)
    if trigger == "disabled":
        assert not a.trusted and a.mode == "HALTED"
    assert step(10 if trigger == "age" else 9) is None
    assert (
        b.query is not None and b.query.cash_id != request.cash_id and peer.recv(4096)
    )
    assert a.snapshot.at == T


@pytest.mark.parametrize(
    "scenario", ["ack", "duplicate", "prior", "late", "outside", "occupied"]
)
def test_unsubscribe_notice(client, monkeypatch, scenario):
    """本地退订后只有一条对应通知可接受。旧通知、丢订阅和其他账户占用均要停单。"""
    from qrs.execution.ibkr import Inquiry

    a, b, peer = client
    monkeypatch.setattr(b, "_schedule", lambda *args: None)
    b.account_lock = True
    b.live = Inquiry(b.link, completed=False)
    stream = b.link.receipts
    if scenario == "prior":
        stream.error(-1, 0, 2100, "unsubscribed", "")
    if scenario != "outside":
        b._start(completed=True)
        assert peer.recv(4096)
    if scenario == "late":
        stream.accountDownloadEnd(b.link.account)
    if scenario == "occupied":
        stream.error(-1, 0, 2101, "another client", "")
    elif scenario != "prior":
        stream.error(-1, 0, 2100, "unsubscribed", "")
        if scenario == "duplicate":
            stream.error(-1, 0, 2100, "unsubscribed", "")
    b._drain(a)
    if scenario == "ack":
        assert a.mode == "ACTIVE" and b.query and a.trusted
        assert "accountDownloadEnd" in b.query.required
        return
    assert a.connected and not a.trusted and a.mode == "HALTED"
    assert not b.query and not b.live and not a.writes
    peer.setblocking(False)
    assert peer.recv(4096)
    b.next_check = 0
    b.pump(SimpleNamespace(a=a))
    assert not b.query
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize("code", [2100, 2101])
def test_subscription_loss_before_wire(client, code):
    """最后闸门还没有让出控制时，刚收到的退订也能阻止新增。"""
    a, b, peer = client
    b.readonly = False
    a.before_write = lambda: b.link.receipts.error(-1, 0, code, "unavailable", "")
    assert not ask(a)
    assert not a.writes and not a.unsettled
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


def trading_error(ticket, code, ms=1):
    """官方委托错误与订单状态走不同回调，不把报文里的自然语言当作数量。"""
    return Incoming(
        time.monotonic_ns(),
        T + timedelta(milliseconds=ms),
        "error",
        (ticket, 0, code, "DU_SAMPLE warning", ""),
    )


@pytest.mark.parametrize("code", [104, 201, 202, 2137, 10147, 10148, 2109])
def test_order_error_before_transport(client, code):
    """已授权买单进入传输锁时，旧票刚收到决定其余量的错误。只允许无关的时段提示。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    a.receive(top(symbol="ABC"))
    a.before_write = lambda: b.link.receipts.push(trading_error(28, code))
    assert not ask(a, ref="next", qty=1, symbol="ABC")
    assert len(b.link.receipts.items) == 1
    if code == 2109:
        assert read(peer).order.orderRef == "next" and len(a.writes) == 3
        return
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)
    assert len(a.writes) == 2


@pytest.mark.parametrize("code", [104, 201, 202, 2137, 10147, 10148, 2109])
def test_error_does_not_prove_coverage_or_unique_exit(client, code):
    """单独的错误不能生成成交、释放未知余量或继续沿用原覆盖。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    b.link.receipts.push(trading_error(28, code))
    b._drain(a)
    o = a.orders[stop.order.orderRef]
    if code == 2109:
        assert a.mode == "ACTIVE" and a.amounts("alpha", "XYZ") == (1, 1)
        return
    assert o.confirming and o.reserved == 1 and a.amounts("alpha", "XYZ") == (1, 0)
    assert len(a.writes) == 2 and len(a.fills) == 1 and a.net() == {"XYZ": 1}
    assert a.positions["alpha", "XYZ"].gap_at == T + timedelta(milliseconds=1)
    if code != 202:
        assert a.mode == "HALTED" and not a.trusted
    update(b, 28, "PreSubmitted", 0, 1, at=T + timedelta(milliseconds=2))
    if code in {104, 10148, 202}:
        assert o.confirming and a.amounts("alpha", "XYZ") == (1, 0)
        if code == 202:
            update(b, 28, "Cancelled", 0, 0, at=T + timedelta(milliseconds=3))
            replacement = read(peer)
            assert replacement.orderId == 29 and replacement.order.orderType == "STP"
            original(b, replacement, 1, state="PreSubmitted", filled=0)
            assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 3
        else:
            executed(b, stop, 1)
            update(b, 28, "Filled", 1, 0, at=T + timedelta(milliseconds=3))
            assert not a.net() and o.settled and len(a.writes) == 2
    else:
        assert not o.confirming and a.amounts("alpha", "XYZ") == (1, 1)
        assert len(a.writes) == 2 and a.mode == "HALTED"


@pytest.mark.parametrize("state", ["Inactive", "Cancelled"])
def test_rejected_order_followed_by_zero_terminal(client, state):
    """服务器明确拒绝后再报零成失效或撤销，只产生一次拒绝反馈。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    b._error(trading_error(27, 201), a)
    assert a.orders["buy1"].aborted and not a.unsettled
    original(b, buy, 1, state=state, filled=0, at=T + timedelta(milliseconds=2))
    assert not a.unsettled and not a.net() and a.budget()["reserved"] == 0
    (report,) = a.feedback["alpha"].items
    assert report.state == "rejected" and len(a.writes) == 1


@pytest.mark.parametrize("code", [104, 10148])
def test_fill_error_after_zero_cancel(client, code):
    """零撤后再报可能已成交，重新冻结原额，不根据错误推算逐笔。"""
    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Cancelled", filled=0)
    assert not a.unsettled
    b._error(trading_error(27, code), a)
    assert a.mode == "HALTED" and a.orders["buy1"].confirming
    assert a.budget()["reserved"] == 101 and not a.net()
    update(b, 27, "Filled", 1, 0, at=T + timedelta(milliseconds=2))
    executed(b, buy, 1)
    stop = read(peer)
    assert stop.order.orderType == "STP" and int(stop.order.totalQuantity) == 1
    assert a.orders["buy1"].settled and a.mode == "HALTED"


@pytest.mark.parametrize("source", ["live", "recovery", "status"])
@pytest.mark.parametrize("changed", [False, True])
def test_completed_after_settled_cancel(client, monkeypatch, source, changed):
    """完整终态与早先零撤冲突时重新占用。回读和实时使用同一条款，重复原件不新增回调。"""
    from qrs.execution.ib_events import Terms

    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Cancelled", filled=0)
    assert a.trusted and not a.unsettled and a.budget()["reserved"] == 0
    count = len(a.feedback["alpha"].items)
    event, row = completed_frame(b, buy, filled=int(changed))
    if source == "recovery":
        b.terms = Terms(b.g)
        b.proof = {"contracts": {}}
        raw = dict(orders=[], completed=[row], statuses=[], executions=[], fees=[])
        queried(b, monkeypatch, raw, snapshot())
        _, facts, _ = b.refresh(a)
        for item, original_row, ns, at in facts:
            a.mark(ns)
            a.receive(item, original_row, arrived_at=at)
    elif source == "live":
        b._handle_order(a, event, row)
    else:
        update(b, 27, "Filled" if changed else "Cancelled", int(changed), 0)
    order = a.orders["buy1"]
    if not changed:
        assert a.trusted and a.mode == "ACTIVE" and not a.unsettled
        assert order.settled and len(a.feedback["alpha"].items) == count
        return
    assert a.mode == "HALTED" and not a.trusted and a.unsettled == {"buy1"}
    assert a.budget()["reserved"] == 101 and not a.net()
    assert order.report.state == "filled" and not order.settled
    executed(b, buy, 1)
    assert order.settled and a.net() == {"XYZ": 1}
    stop = read(peer)
    assert stop.order.orderType == "STP" and int(stop.order.totalQuantity) == 1
    assert a.mode == "HALTED" and len(a.writes) == 2


@pytest.mark.parametrize("first", ["terms", "completed", "execution"])
def test_new_fills_disagree_with_canceled_total(client, first):
    """两股零撤后出现真实逐笔。直到新终态核清前，原票继续占用剩余一股。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    original(b, buy, 2, state="Submitted", filled=0)
    if first == "completed":
        event, row = completed_frame(b, buy)
        b._handle_order(a, event, row)
    elif first == "terms":
        original(b, buy, 2, filled=0, state="Cancelled")
    else:
        update(b, 27, "Cancelled", 0, 0)
    order = a.orders["buy1"]
    assert order.settled and not a.unsettled
    if first != "execution":
        update(b, 27, "Filled", 2, 0)
        assert order.report.state == "filled" and a.mode == "HALTED"
    executed(b, buy, 1)
    stop = read(peer)
    assert a.mode == "HALTED" and not a.trusted
    assert order.reserved == 1 and not order.settled
    assert a.net() == {"XYZ": 1} and int(stop.order.totalQuantity) == 1
    assert a.budget()["reserved"] == 101
    original(b, stop, 1, state="PreSubmitted", filled=0)
    if first == "execution":
        assert order.confirming
        update(b, 27, "Cancelled", 1, 0)
        assert order.settled and a.budget()["reserved"] == 0
    else:
        executed(b, buy, 2)
        raised = read(peer)
        assert raised.orderId == stop.orderId and int(raised.order.totalQuantity) == 2
        assert order.settled and a.budget()["reserved"] == 0


def test_zero_cancel_after_independent_fill(client):
    """实际先成一股，迟到零撤时仍冻结另一股。正确的部分成交撤单只解冻一次。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a)
    buy = read(peer)
    original(b, buy, 2, filled=0)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, stop, 1, state="PreSubmitted", filled=0)
    update(b, 27, "Cancelled", 0, 0)
    order = a.orders["buy1"]
    assert a.mode == "HALTED" and order.confirming and order.reserved == 1
    assert a.net() == {"XYZ": 1} and a.budget()["reserved"] == 101
    update(b, 27, "Cancelled", 1, 0)
    assert order.settled and not order.confirming and a.budget()["reserved"] == 0
    assert a.amounts("alpha", "XYZ") == (1, 1) and len(a.writes) == 2
    assert a.mode == "HALTED"


def test_fatal_receipt_retains_original_before_exit(client, monkeypatch):
    """已结束单违反原授权时明确报错。退出前持久保留回调原件、停单和未决原票。"""
    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, filled=0)
    update(b, 27, "Submitted", 0, 1)
    event, raw = completed_frame(b, buy, filled=2)
    retained = []
    original_commit = a.store.commit

    def collect(items, at):
        """只认已提交的故障证据。"""
        original_commit(items, at)
        retained.extend(d for k, d in items if k == "mismatch")

    monkeypatch.setattr(a.store, "commit", collect)
    b.link.receipts.push(event)
    with pytest.raises(ValueError, match="未授权的订单条款"):
        b._drain(a)
    assert a.mode == "HALTED" and not a.trusted and a.unsettled == {"buy1"}
    (mismatch,) = retained
    evidence = mismatch["raw"]
    assert evidence["event"] == "completedOrder" and evidence["ns"] == event.ns
    assert evidence["arrival"] == raw and evidence["arrival"]["filled"] == 2
    assert evidence["status"]["filled"] == 0 and evidence["status"]["remaining"] == 1
    assert b.link.account not in str(evidence)
    assert len(a.writes) == 1 and not a.net() and not a.fills


@pytest.mark.parametrize("state", ["Cancelled", "Filled"])
@pytest.mark.parametrize("missing", ["filled", "remaining", "completed", "stale"])
def test_absent_status_quantities(client, state, missing):
    """累计量未知的撤单、全成始终占用原额，补回在场状态也不能取消待核终态。"""
    from ibapi.const import UNSET_DECIMAL

    a, b, peer = client
    a.clock = lambda: T + timedelta(milliseconds=10)
    b.readonly = False
    assert not ask(a, qty=1)
    packet = read(peer)
    original(b, packet, 1, filled=0)
    at = T + timedelta(milliseconds=1)
    if missing == "completed":
        original(b, packet, 1, state=state, completed=True)
    elif missing == "stale":
        update(b, 27, "Submitted", 0, 1)
        original(b, packet, 1, state=state, at=at)
    else:
        update(
            b,
            27,
            state,
            UNSET_DECIMAL if missing == "filled" else int(state == "Filled"),
            UNSET_DECIMAL if missing == "remaining" else 0,
            at=at,
        )
    o = a.orders["buy1"]
    assert o.confirming and not o.settled and a.budget()["reserved"] == 101
    original(
        b, packet, 1, state="Submitted", filled=0, at=at + timedelta(milliseconds=1)
    )
    assert o.confirming and not a.net() and len(a.writes) == 1
    update(b, 27, state, int(state == "Filled"), 0, at=at + timedelta(milliseconds=2))
    assert o.terminal and not o.confirming
    if state == "Filled":
        assert not o.settled and not a.net()
        executed(b, packet, 1)
        assert read(peer).order.orderType == "STP"
    else:
        assert not a.unsettled and not a.net()
    assert o.settled


def test_bid_ask_sizes(client):
    """官方价格回调先于数量，换价须等本次量，零量撤销且单独更新数量不能刷新价格。"""
    a, b, _ = client
    b.market.subscribe(("quote", "XYZ"), 101, 0)

    def data(name, *args, seconds=0):
        """逐项投递，保留价格回调的原始时刻。"""
        b._data(
            Incoming(
                seconds * 10**9, T + timedelta(seconds=seconds), name, (101, *args)
            ),
            a,
        )
        return a.quotes.get("XYZ")

    assert not data("marketDataType", 1)
    assert not data("tickPrice", 1, 100, None)
    assert not data("tickSize", 0, Decimal(12))
    assert not data("tickPrice", 2, 101, None)
    q = data("tickSize", 3, Decimal(40), seconds=1)
    assert (q.bid_size, q.ask_size, q.bid_at, q.ask_at) == (12, 40, T, T)
    assert not data("tickPrice", 2, 102, None, seconds=2)
    assert not data("tickSize", 3, Decimal(0), seconds=2)
    assert not data("tickPrice", 2, 103, None, seconds=3)
    assert data("tickSize", 3, Decimal(40), seconds=4).ask_at == T + timedelta(
        seconds=3
    )
    assert data("tickSize", 0, Decimal(30), seconds=8).bid_at == T
    assert not data("tickSize", 0, Decimal(35), seconds=11)
    assert "XYZ" not in b.market.quotes


def test_ibkr_conflict(client):
    """保留客户冲突诊断；接受迟到取消错误，不干扰另一只股票。"""
    a, b, peer = client

    def error(n, code, sec=1):
        """官方错误回调。"""
        b._error(Incoming(sec * 10**9, T, "error", (n, 0, code, "condition", "")), a)

    with pytest.raises(ConnectionError, match="326"):
        error(-1, 326)
    b.market.subscribe(("quote", "XYZ"), 100, 0)
    b.market.subscribe(("quote", "ABC"), 101, 0)
    for field, value in [
        ("type", 1),
        ("bid", 88),
        ("bid_size", 3),
        ("ask", 89),
        ("ask_size", 4),
    ]:
        b.market.price(101, field, value, T, 0)
    error(100, 10089)
    assert b.market.retry["quote", "XYZ"] == float("inf")
    error(100, 300)
    assert list(a.quotes) == ["ABC"]
    b.market.drop(101, 1)
    b.market.subscribe(("quote", "ABC"), 102, 1)
    error(102, 10197, 2)
    assert not b.market.lines and b.market.retry["quote", "ABC"] == 4
    assert a.mode == "ACTIVE" and not a.quotes
    assert [r["code"] for r in b.data_events if r["kind"] == "market_error"] == [
        10089,
        10197,
    ]


@pytest.mark.parametrize(
    "message",
    [
        "Invalid Real-time Query:No market data permissions for ISLAND STK.",
        "Requested market data requires additional subscription for API.",
        "Invalid Real-time Query: pacing violation",
    ],
)
def test_realtime_bars_rejection_retires_request(client, message):
    """无效实时线查询已由券商拒绝。避免耗费十分钟新增配额和重复撤销。"""
    _, b, peer = client
    b.g = b.g.model_copy(update={"bars": ("XYZ",)})
    b.market.configure(b.g, 10)
    b.market.subscribe(("bar", "XYZ"), 88, 0)
    b.market.subscribe(("quote", "ABC"), 89, 0)
    b._error(Incoming(10**9, T, "error", (88, 0, 420, message, "")), None)
    assert b.market.retry["bar", "XYZ"] == float("inf")
    assert b.market.requests == {89: ("quote", "ABC")}
    b._error(Incoming(2 * 10**9, T, "error", (88, 0, 420, message, "")), None)
    assert b.data_events[-1]["kind"] == "retired"
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize(
    "defect",
    ["overlap", "unassigned", "alias", "duplicate", "foreign", "no_slot", "iex"],
)
def test_record_only_permissions(client, defect):
    """每只合约只属一个用途。只读池也要独立计入席位及合约核验。"""
    _, b, _ = client
    plan = b.plan.model_dump()
    g = plan["gateway"]
    g.update(
        contracts={"XYZ": 410, "ABC": 411, "DEF": 412},
        record_only=["DEF"],
        priority=["XYZ"],
    )
    Deployment.model_validate(plan)
    if defect == "overlap":
        g["record_only"].append("ABC")
    elif defect == "unassigned":
        g["record_only"] = []
    elif defect == "alias":
        g["contracts"]["DEF"] = 411
    elif defect == "duplicate":
        g["record_only"].append("DEF")
    elif defect == "foreign":
        g["record_only"].append("MISSING")
    elif defect == "no_slot":
        g["lines"] = 1
    else:
        g["quotes"] = "alpaca_iex"
        g["priority"] = []
        del g["contracts"]["ABC"]
        plan["scope"]["symbols"] = ["XYZ"]
    with pytest.raises(ValueError):
        Deployment.model_validate(plan)


@pytest.mark.parametrize("mixed", [True, False])
def test_record_only_flow(client, mixed):
    """一套连接可保留额外行情，交易时钟、原票、策略特征和累计量只接收授权标的。"""
    from qrs.execution.ibkr import stock
    from qrs.execution.market import Market

    a, b, peer = client
    plan = b.plan.model_dump()
    plan["gateway"].update(
        contracts={"XYZ": 410, "ABC": 411, "DEF": 412},
        record_only=["DEF"],
        priority=["XYZ"],
        lines=4,
        bars=["XYZ", "DEF"] if mixed else ["DEF"],
    )
    b.plan = Deployment.model_validate(plan)
    b.g = b.plan.gateway
    b.symbols["DEF"] = stock("DEF", 412)
    b.market = Market(b.g, b.s.max_age)
    b.readonly = False
    b.market.subscribe(("quote", "DEF"), 101, 0)
    for name, args in (
        ("marketDataType", (1,)),
        ("tickPrice", (1, 100, None)),
        ("tickSize", (0, Decimal(5))),
        ("tickPrice", (2, 101, None)),
        ("tickSize", (3, Decimal(7))),
    ):
        b._data(Incoming(0, T, name, (101, *args)), a)
    assert [v["field"] for v in b.data_events] == [
        "type",
        "bid",
        "bid_size",
        "ask",
        "ask_size",
    ]
    assert "DEF" in b.market.quotes and "DEF" not in a.quotes
    assert "DEF" not in b._strategy_quotes()
    assert b._coverage(0, T)["valid"] == ["DEF"]
    b.opens = T
    b.minute_end = b.closes = T + timedelta(minutes=1)
    for symbol in b.g.bars:
        for sec in range(0, 60, 5):
            b.minutes.receive(
                symbol,
                dict(
                    time=int(T.timestamp()) + sec,
                    close=101,
                    open=100,
                    high=102,
                    low=99,
                    volume=2,
                ),
                b.closes,
            )
    b._finish_minutes(now=b.closes + timedelta(seconds=3))
    a.commit()
    assert set(b.data_events[-1]["received"]) == set(b.g.bars)
    row = MarketInput(
        event_id="read", decision=Decision(available_at=b.closes, features={})
    )
    features = b.with_minute(row).decision.features
    if mixed:
        assert set(features["closing"]) == set(features["minute"]["bars"]) == {"XYZ"}
        assert features["minute"]["allocation"]["expected"] == ["XYZ"]
        assert set(a.session_bars["contracts"]) == {"XYZ"}
    else:
        assert features == {} and not a.session_bars
    with pytest.raises(Denied):
        b.with_minute(row.model_copy(update={"quote_symbols": ("DEF",)}))
    for op in ("submit", "replace", "cancel"):
        cmd = SimpleNamespace(symbol="DEF", op=op, ticket="9:27")
        if op == "submit":
            with pytest.raises(Denied):
                b.allocate(cmd)
            assert b.link.number == 27
        with pytest.raises(Denied):
            b.write(cmd, None, None)
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize("interrupt", ["refresh", "change", "lost", "timeout"])
def test_read_only_valuation_barrier(client, monkeypatch, interrupt):
    """只读核账以结束屏障推进，估值变化撤销旧值，行情不中断，协议层拒绝交易。"""
    a, b, peer = client
    b.account = None
    b.account_lock = True
    monkeypatch.setattr(b, "connect", lambda: None)
    watcher = b.watch(45, valuation=True)
    assert next(watcher)["kind"] == "start"
    assert b.api.query_only and not b.api.market_only
    for op in (
        OUT.PLACE_ORDER,
        OUT.CANCEL_ORDER,
        OUT.REQ_GLOBAL_CANCEL,
        OUT.REQ_AUTO_OPEN_ORDERS,
    ):
        with pytest.raises(PermissionError, match="只读"):
            b.api.sendMsg(op, b"")
        with pytest.raises(PermissionError, match="只读"):
            b.api.sendMsgProtoBuf(PROTOBUF_MSG_ID + op, b"")
    with pytest.raises(PermissionError, match="只读"):
        b.api.encode(27, None, None, None)
    with pytest.raises(PermissionError, match="只读"):
        b.api.transmit(b"blocked", lambda: None, lambda: None)
    b._valuation(time.monotonic())
    query = b.query
    who = b.link.account
    stream = b.link.receipts
    stream.updateAccountValue("AccountReady", "true", "", who)
    stream.updateAccountValue("NetLiquidation", "10000", "USD", who)
    stream.accountUpdateMulti(query.cash_id, who, "", "CashBalance", "10000", "USD")
    stream.accountDownloadEnd(who)
    stream.accountUpdateMultiEnd(query.cash_id)
    stream.positionEnd()
    stream.openOrderEnd()
    stream.execDetailsEnd(query.fill_id)
    b.market.subscribe(("quote", "XYZ"), 101, 0)
    stream.marketDataType(101, 1)
    book_update(b, T)
    b._drain(None)
    b._valuation(time.monotonic())
    assert b.query is query and not b.live and "XYZ" in b.market.quotes
    assert {row["kind"] for row in b.data_events} == {"price", "valuation_pending"}
    if interrupt == "timeout":
        with pytest.raises(TimeoutError, match="completedOrdersEnd"):
            b._valuation(query.deadline)
        assert b.query and not b.live
    else:
        stream.completedOrdersEnd()
        b._drain(None)
        b._valuation(time.monotonic())
        row = b.data_events[-1]
        assert row["kind"] == "valuation" and row["snapshot"].at == query.at
        assert row["raw"]["completed"] == [] and row["snapshot"].cash == 10000
        assert b.live is query and not b.query
        if interrupt == "change":
            stream.updateAccountValue("NetLiquidation", "9999", "USD", who)
            b._drain(None)
            assert b.data_events[-1]["kind"] == "account_change" and b.account_changed
            b._valuation(time.monotonic())
            assert b.query.complete
        elif interrupt == "refresh":
            b._valuation(b.next_check - 0.001)
            assert b.live is query and not b.query
            b._valuation(b.next_check)
            assert b.query is not None and not b.query.complete
        else:
            stream.error(-1, 0, 1100, "broken", "")
            b._drain(None)
            with pytest.raises(ConnectionError, match="中断"):
                b._valuation(time.monotonic())
    watcher.close()
    b._end_inquiry()
    (trade,) = b.traffic()
    assert (
        trade["account_requests"] > 0 and trade["transactions"] == 0 and peer.recv(4096)
    )
    assert not b.live and not b.query and not a.writes and not a.orders


@pytest.mark.parametrize("response", ["complete", "time", "timeout"])
def test_valuation_history_preserves_missing_minute(client, monkeypatch, response):
    """连续核账可回补收盘累计量。始终保留原始缺片，保持原账户进度不动。"""
    from qrs.execution import ibkr

    a, b, peer = client
    sequence = a.store.sequence
    b.account = None
    b.g = b.g.model_copy(update={"recover_minutes": True, "bars": ("XYZ",)})
    stamp = b.opens = T
    b.closes = T + timedelta(minutes=1)

    class Clock(ibkr.datetime):
        """按实收、迟到和超时控制隔离时钟。"""

        @classmethod
        def now(cls, tz):
            """只控制本例中的盈透连接。"""
            return stamp

    monkeypatch.setattr(ibkr, "datetime", Clock)
    monkeypatch.setattr(b, "connect", lambda: None)
    watcher = b.watch(100, valuation=True)
    assert next(watcher)["kind"] == "start" and b.archive
    stamp = b.closes + timedelta(seconds=4)
    b._finish_minutes(now=stamp)
    m, baseline = b.data_events
    assert m["kind"] == "minute" and "XYZ" in m["missing"]
    assert baseline["kind"] == "session_bars" and not baseline["complete"]
    b._schedule_history(time.monotonic())
    (k,) = b.history
    bar = SimpleNamespace(
        date=str(int(T.timestamp()) + (60 if response == "time" else 0)),
        open=99,
        low=97,
        high=104,
        close=101,
        volume=15,
    )
    b._historical(Incoming(time.monotonic_ns(), stamp, "historicalData", (k, bar)))
    assert b.archive.through["XYZ"] == T
    if response == "timeout":
        deadline = b.history[k]["deadline"]
        with monkeypatch.context() as patch:
            patch.setattr(time, "monotonic", lambda: deadline)
            b._schedule_history(deadline)
            assert b.history_failures["XYZ", T] == (1, deadline + 20)
    b._historical(
        Incoming(time.monotonic_ns(), stamp, "historicalDataEnd", (k, "", ""))
    )
    saved = [r for r in b.data_events if r["kind"] == "session_bars"]
    if response == "complete":
        assert saved[1]["complete"] == {"XYZ": dict(close=101, volume=Decimal(15))}
        assert saved[1]["historical_minutes"] == {"XYZ": 1}
    else:
        assert saved == [baseline] and b.archive.through["XYZ"] == T
    assert b.latest_minute[1]["missing"] == ["XYZ"] and not b.history
    assert not a.session_bars and not a.writes and a.store.sequence == sequence
    watcher.close()
    (traffic,) = b.traffic()
    assert not traffic["transactions"] and peer.recv(4096)
    assert traffic["requests"]["REQ_HISTORICAL_DATA"] == 1


def test_watch_full_regular_session_with_no_account(client, monkeypatch):
    """盘前到收盘共用一次握手。纯观察每一行仅来自行情，不从原账补分钟。"""
    from qrs.execution.market import MAX_WATCH_SECONDS

    _, b, peer = client
    b.account = None
    b.g = b.g.model_copy(update={"recover_minutes": True, "bars": ("XYZ",)})
    b.opens, b.closes = T, T + timedelta(hours=6, minutes=30)
    calls = []

    def connect():
        """只借用已建立的本机匿名套接字。"""
        calls.append(1)

    monkeypatch.setattr(b, "connect", connect)
    for duration in (0, MAX_WATCH_SECONDS + 1):
        with pytest.raises(Denied, match="观察时段"):
            next(b.watch(duration))
    assert not calls
    watcher = b.watch(7 * 3600)
    assert next(watcher)["kind"] == "start" and calls == [1] and b.archive is None
    watcher.close()
    (traffic,) = b.traffic()
    assert (
        traffic["market_only"]
        and traffic["account_requests"] == traffic["transactions"] == 0
    )
    assert traffic["requests"] == {"REQ_MARKET_DATA_TYPE": 1} and peer.recv(4096)


def test_watcher_never_becomes_sender(client):
    """行情专用配置在授权或编码之前拒绝账户订阅和交易。"""
    a, b, peer = client
    b.g = b.g.model_copy(update={"market_only": True})
    b.readonly = False
    with pytest.raises(Denied, match="禁止订阅"):
        b._start()
    assert not ask(a)
    assert not a.writes and not a.unsettled and not a.proposals
    assert a.feedback["alpha"].items[-1].state == "rejected"
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


@pytest.mark.parametrize(
    "invalid",
    [
        {"bp": 0},
        {"bp": True},
        {"ap": 98},
        {"ap": float("inf")},
        {"bp": float("nan")},
        {"bs": 0},
        {"bs": True},
        {"as": -1},
        {"as": None},
        {"bs": 0.5},
        {"t": "2025-01-06T15:00:00"},
        {"t": "2025-01-06T15:00:05Z"},
        {"t": "2025-01-06T14:59:59.000000018Z"},
    ],
)
def test_iex_raw_invalidation_and_recovery(client, invalid):
    """真实字段先经行情解析再入账户。无量、旧帧和非法值均撤掉双边，另一合约不受牵连。"""
    from queue import Queue

    from qrs.data.instruments.subscription import InstrumentSubscription
    from qrs.data.sources.us.alpaca.stream import AlpacaMarketData, MarketDataConfig
    from qrs.execution.journal import as_bytes

    a, b, _ = client
    b.g = b.g.model_copy(update={"quotes": "alpaca_iex"})
    b.stream = stream = AlpacaMarketData(MarketDataConfig(), Queue(), quotes_only=True)
    stream.instruments = {
        s: InstrumentSubscription(symbol=s, instrument_id=s, con_id=k)
        for s, k in b.g.contracts.items()
    }
    raw = {
        "S": "XYZ",
        "T": "q",
        "bp": 99,
        "ap": 100,
        "bs": 2,
        "as": 1,
        "t": "2025-01-06T14:59:59.000000019Z",
    }

    def deliver(change, at=T):
        """保留时序、到达时刻和可持久化原件。"""
        stream._quote(raw | change, at)
        item = stream.output.get_nowait()
        b._iex(Incoming(time.monotonic_ns(), at, "iex", item), a)
        assert as_bytes(b.data_events[-1])
        return item

    deliver({"S": "ABC"})
    _, q = deliver({})
    assert q.exchange_stamp == raw["t"] and (q.bid_lots, q.ask_lots) == (2, 1)
    assert a.quotes["XYZ"].bid_size is None
    kind, detail = deliver(invalid)
    assert kind == "market_invalid_quote" and detail["reason"]
    assert set(a.quotes) == set(a.quote_ns) == set(b.market.quotes) == {"ABC"}
    deliver({"t": "2025-01-06T15:00:00Z"})
    assert a.quotes["XYZ"].bid_at == T and "XYZ" in b.market.quotes
    deliver({"t": "2025-01-06T15:00:00Z"}, T + timedelta(seconds=11))
    assert "XYZ" not in a.quotes and "XYZ" not in b.market.quotes


@pytest.mark.parametrize("change", ["fresh", "zero", "old", "lost", "subscription"])
def test_iex_protection_at_gate(client, change):
    """独立源在写出前变价可立即重验，失效时禁止用缓存首挂，交易端继续处理回报。"""
    from qrs.data.instruments.market_data_contracts import MarketQuote

    a, b, peer = client
    b.g = b.g.model_copy(update={"quotes": "alpaca_iex"})
    b.stream = SimpleNamespace(failure=None)
    b.readonly = False
    quote = MarketQuote(
        instrument_id="XYZ",
        market_at=T,
        received_at=T,
        feed="iex",
        provider="alpaca",
        coverage="single_venue_iex",
        bid=99,
        ask=100,
        bid_lots=3,
        ask_lots=4,
    )
    b._iex(Incoming(time.monotonic_ns(), T, "iex", ("quote", quote)), a)
    assert not ask(a, qty=1)
    buy = read(peer)
    original(b, buy, 1, state="Filled", filled=1)
    item = {
        "fresh": ("quote", quote.model_copy(update={"ask": 100.01})),
        "zero": ("market_invalid_quote", {"symbol": "XYZ"}),
        "old": (
            "quote",
            quote.model_copy(update={"market_at": T - timedelta(seconds=11)}),
        ),
        "lost": ("market_failure", {"error_type": "disconnect"}),
        "subscription": ("market_subscription", {"quotes": ["ABC"]}),
    }[change]
    a.before_write = lambda: b.link.receipts.push(
        Incoming(time.monotonic_ns(), T, "iex", item)
    )
    executed(b, buy, 1)
    a.before_write = None
    b._drain(a)
    lot = a.positions["alpha", "XYZ"]
    assert (
        lot.gap_at == T
        and lot.gap_qty == 1
        and lot.send_before(T) == T + timedelta(seconds=30)
    )
    if change == "fresh":
        stop = read(peer)
        assert stop.order.orderType == "STP" and len(a.writes) == 2
        assert a.writes[stop.order.orderRef]["verified_quotes"]["XYZ"].ask == Decimal(
            "100.01"
        )
        original(b, stop, 1, filled=0, state="PreSubmitted")
        assert not lot.gap_qty and a.amounts("alpha", "XYZ") == (1, 1)
    else:
        assert len(a.writes) == 1 and not a.quotes and not b.market.quotes
        assert b.api.isConnected()
        assert b.feed_failed == (change in {"lost", "subscription"})
    if change in {"zero", "old"}:
        # 单场所可能长时间只有一侧。新双边到达时沿用首次缺口起点，核验原票和写出期限。
        prior = lot.unwritten
        assert prior and prior.action not in a.writes
        # 服务在整批回调处理完毕后推进一次账户。随后仅由新的报价回调唤醒。
        a.mark()
        a.flush()
        assert a.waiting["alpha", "XYZ"] == "quote" and len(a.writes) == 1
        now = T + timedelta(seconds=18 if change == "zero" else 30)
        a.clock = lambda: now
        fresh = quote.model_copy(update={"market_at": now, "received_at": now})
        b.link.receipts.push(
            Incoming(time.monotonic_ns(), now, "iex", ("quote", fresh))
        )
        b._drain(a)
        assert lot.gap_at == T and lot.gap_deadline == T + timedelta(seconds=45)
        if change == "zero":
            stop = read(peer)
            assert (stop.order.orderRef, f"9:{stop.orderId}") == (
                prior.ref,
                prior.ticket,
            )
            assert a.orders[prior.ref].initial.expires_at == T + timedelta(seconds=30)
            assert a.amounts("alpha", "XYZ") == (1, 0) and len(a.writes) == 2
            original(b, stop, 1, filled=0, state="PreSubmitted", at=now)
            assert not lot.gap_qty and a.amounts("alpha", "XYZ") == (1, 1)
        else:
            assert len(a.writes) == 1 and a.waiting["alpha", "XYZ"] == "send_deadline"
            assert (
                lot.gap_qty == 1 and a.protection_resolution(lot) == "review_reduction"
            )
    peer.setblocking(False)
    with pytest.raises(BlockingIOError):
        peer.recv(1)


def test_external_quote_choice(client):
    """单场所价格保持交易所时间，断流立即使对应额度不可用，不能混入原生轮巡。"""
    from qrs.data.instruments.market_data_contracts import MarketQuote

    a, b, peer = client
    g = b.g.model_dump()
    with pytest.raises(ValueError, match="单场所"):
        Gateway.model_validate(g | dict(quotes="alpaca_iex", bars=["XYZ"]))
    b.g = Gateway.model_validate(g | dict(quotes="alpaca_iex"))
    x = MarketQuote(
        instrument_id="XYZ",
        bid=90,
        ask=91,
        bid_lots=1,
        ask_lots=2,
        market_at=T,
        received_at=T,
        feed="iex",
        provider="alpaca",
        coverage="single_venue_iex",
    )
    b._iex(Incoming(1, T, "iex", ("quote", x)), a)
    assert a.quotes["XYZ"].bid == 90
    b._iex(Incoming(2, T, "iex", ("market_invalid_quote", {"symbol": "XYZ"})), a)
    assert not a.quotes and not b.market.quotes
    b._iex(Incoming(3, T, "iex", ("quote", x)), a)
    b._iex(
        Incoming(4, T, "iex", ("market_failure", {"error_type": "ConnectionError"})), a
    )
    assert not a.quotes and not b.market.quotes
    assert ask(a) and not a.writes and a.mode == "HALTED"
    assert b.feed_failed and b.api.isConnected() and not a.quote_ns


@pytest.mark.parametrize(
    "defect", ["none", "gap", "late_start", "new_contract", "missing_symbol"]
)
def test_closing_from_continuous_trades(client, defect):
    """收盘量价要求连续分钟。重连沿用同一合约的进度，缺片保留缺报。"""
    from qrs.execution.market import Minutes

    a, b, _ = client
    symbols = ("XYZ", "ABC")
    b.g = Gateway(
        port=4003,
        client_id=9,
        contracts={"XYZ": 410, "ABC": 411},
        lines=3,
        bars=symbols,
    )
    b.opens = T
    b.closes = T + timedelta(minutes=2)
    b.minute_end = T + timedelta(minutes=1)
    d = MarketInput(
        event_id="day",
        decision=Decision(available_at=b.closes, features=dict(version="v")),
    )
    fake = MarketInput(
        event_id="forged",
        decision=Decision(available_at=b.closes, features={"closing": {}}),
    )
    with pytest.raises(Denied):
        b.with_minute(fake)
    for i in (0, 1):
        if i == 0 and defect == "late_start":
            b.minute_end = b.closes
            continue
        if i == 1:
            b.minutes = Minutes()
            if defect == "new_contract":
                b.g = b.g.model_copy(update={"contracts": {"XYZ": 410, "ABC": 412}})
        for symbol in symbols:
            if i == 0 and symbol == "ABC" and defect == "missing_symbol":
                continue
            for n in range(0, 60, 5):
                if i == 0 and n == 55 and symbol == "ABC" and defect == "gap":
                    continue
                t = int(T.timestamp()) + i * 60 + n
                bar = dict(
                    time=t,
                    close=100 + i,
                    open=100,
                    high=102,
                    low=98,
                    volume=Decimal(5 + i),
                )
                assert b.minutes.receive(symbol, bar, b.minute_end) == "received"
        b._finish_minutes(now=b.minute_end + timedelta(seconds=3))
        a.commit()
        state = b.with_minute(d).decision.features
        if not i:
            assert "closing" not in state
            b.latest_minute = None
    assert (
        state["minute"]["end"] == b.closes.isoformat()
        and state["minute"]["missing"] == []
    )
    expected = {"none": symbols, "late_start": ()}.get(defect, ("XYZ",))
    assert set(state["closing"]) == set(expected)
    for symbol in expected:
        assert state["closing"][symbol] == dict(close=101, volume=132)
    assert state["version"] == "v" and d.decision.features == dict(version="v")


def test_recover_aggregates_from_ledger(client, tmp_path):
    """同一交易日的累计成交量随提交恢复，最终分钟只恢复收盘，不继承旧报价。"""
    from .test_account import opened

    _, b, _ = client
    b.g = Gateway(
        port=4003, client_id=9, contracts={"XYZ": 410}, lines=2, bars=("XYZ",)
    )
    b.opens = T
    b.closes = T + timedelta(minutes=2)
    b.minute_end = T + timedelta(minutes=1)
    d = MarketInput(
        event_id="reconnect",
        decision=Decision(available_at=b.closes + timedelta(seconds=8), features={}),
    )
    path = tmp_path / "account.journal"
    a = opened(path)

    def recover():
        """关闭写端后从实际原件重建，分钟和报价缓存初始均为空。"""
        b.latest_minute = None
        b.account = Account(Journal(path), a.clock, a.transport)
        assert not b.account.quotes
        return b.account

    b.account = a
    try:
        for i in range(2):
            for n in range(0, 60, 5):
                b.minutes.receive(
                    "XYZ",
                    dict(
                        time=int(T.timestamp()) + 60 * i + n,
                        open=50,
                        high=53,
                        low=49,
                        close=51 + i,
                        volume=Decimal("12.3125"),
                    ),
                    b.minute_end,
                )
            b._finish_minutes(now=b.minute_end + timedelta(seconds=3))
            b.account.commit()
            b.account.store.close()
            account = recover()
            assert not account.unsettled and not account.positions
            features = b.with_minute(d).decision.features
            if not i:
                assert not features
                continue
            assert "minute" not in features and list(features["closing"]) == ["XYZ"]
            assert features["closing"]["XYZ"]["close"] == 52
            assert Decimal(features["closing"]["XYZ"]["volume"]) == Decimal("295.5")
            b.g = b.g.model_copy(update={"contracts": {"XYZ": 411}})
            assert "XYZ" not in b.with_minute(d).decision.features.get("closing", {})
    finally:
        b.account.store.close()


@pytest.mark.parametrize(
    "outcome",
    [
        "ok",
        "refuse",
        "timeout",
        "old_control",
        "disconnect",
        "read_only",
        "wrong_id",
        "missing",
        "past_open",
        "absent",
        "late_absent",
        "no_room",
        "no_stop",
        "late_control",
    ],
)
def test_change_keeps_original_protection(client, tmp_path, monkeypatch, outcome):
    """持一股和原止损跨日换输入。合同核对和控制交错时只能应用仍有效的版本。"""
    import os

    from qrs.execution import service
    from qrs.execution.channel import pair, receive

    a, b, peer = client
    b.readonly = False
    assert not ask(a, qty=1)
    buy = read(peer)
    executed(b, buy, 1)
    stop = read(peer)
    original(b, buy, 1, state="Filled")
    update(b, 27, "Filled", 1, 0)
    original(b, stop, 1, state="PreSubmitted")
    update(b, 28, "PreSubmitted", 0, 1)
    assert a.amounts("alpha", "XYZ") == (1, 1) and a.net() == {"XYZ": 1}
    assert a.reconcile(
        snapshot(
            cash=a.cash,
            cash_unit=Decimal(".0001"),
            positions=a.net(),
            open_tickets=("9:28",),
        )
    )
    permit(a, mode="HALTED", paused=True)
    before = dict(a.writes)
    b.opens, b.closes = b.hours(b.s)
    b.market.subscribe(("quote", "ABC"), 123, 0)
    b.market.quotes.update(a.quotes)
    assert a.quotes
    srv = service.Service(tmp_path / "r1", b.plan, SimpleNamespace(root=tmp_path))
    srv.a, srv.broker = a, b
    when = b.closes + timedelta(hours=2)
    monkeypatch.setattr(srv, "clock", lambda: when)
    monkeypatch.setattr(srv, "priority", lambda: None)
    started = []
    monkeypatch.setattr(srv, "launch", lambda: started.append(a.release))
    target = "1" * 64
    g = b.g.model_copy(update=dict(contracts={"XYZ": 410, "DEF": 412}, bars=("XYZ",)))
    if outcome == "read_only":
        g = g.model_copy(update={"market_only": True})
    if outcome == "wrong_id":
        g = g.model_copy(update={"client_id": 11})
    next_scope = b.s.model_copy(
        update={
            "strategy": "beta",
            "symbols": ("XYZ", "DEF"),
            **{
                k: getattr(b.s, k) + timedelta(days=1)
                for k in ("start", "stop_entry", "exit_only", "end")
            },
        }
    )
    if outcome == "no_room":
        next_scope = next_scope.model_copy(update={"max_working": 1})
    if outcome == "no_stop":
        next_scope = next_scope.model_copy(
            update={
                "protection": "none",
                "protect_seconds": None,
                "send_seconds": None,
                "allow_stop_raise": False,
            }
        )
    plan = Deployment(name="next_day", scope=next_scope, gateway=g, parameters={})
    marker = dict(files={"platform/engine": "OK"}, environment={}, resources={})
    requests = {}

    def checked(folder, key):
        """核验前丢失或核验期间移走的候选必须返回明确拒绝。"""
        if key == target:
            if outcome == "absent" or (outcome == "late_absent" and requests):
                raise FileNotFoundError(folder / "release.json")
            if outcome == "late_control" and requests:
                permit(a, all_stopped=True)
            return plan, marker
        return b.plan, marker

    monkeypatch.setattr(service, "verify", checked)
    monkeypatch.setattr(
        b.api, "reqContractDetails", lambda k, c: requests.update({k: c})
    )
    client_socket, server_socket = pair()
    client_socket.settimeout(1)
    with client_socket, srv.listener:
        msg = dict(
            release=a.release,
            op="switch",
            args=dict(expected=a.epoch, release_target=target, operator="tester"),
        )
        srv._respond(server_socket, msg)
        if outcome not in {"read_only", "wrong_id", "absent", "no_room"}:
            assert srv.change_reply and b.checking and not requests
            srv.advance_change()
            assert len(requests) == 2 and a.release == "r1" and a.trusted
            for key, c in requests.items():
                c.primaryExchange = "NY"
                detail = SimpleNamespace(
                    contract=c,
                    minTick=0.01,
                    orderTypes="LMT,DAY"
                    if outcome == "no_stop" and c.symbol == "XYZ"
                    else "LMT,DAY,GTC,STP",
                    timeZoneId="US/Eastern",
                    liquidHours="day",
                )
                if outcome == "timeout":
                    break
                if outcome == "refuse":
                    b.link.receipts.callback("error")(key, 0, 200, "no instrument")
                    break
                if outcome != "missing":
                    b.link.receipts.callback("contractDetails")(key, detail)
                b.link.receipts.callback("contractDetailsEnd")(key)
            b._drain(a)
            if outcome == "timeout":
                b.change_deadline = 0
            if outcome == "old_control":
                permit(a, all_stopped=True)
            if outcome == "disconnect":
                client_socket.close()
            if outcome == "past_open":
                when = plan.scope.start
            srv.advance_change()
        if outcome != "disconnect":
            response = receive(client_socket)
            assert response["ok"] == (outcome == "ok"), response
        assert srv.change_reply is None and b.checking is None
    assert (
        a.mode == "HALTED"
        and a.paused
        and a.all_stopped == (outcome in {"old_control", "late_control"})
    )
    assert b.link.number == 29 and a.writes == before and a.net() == {"XYZ": 1}
    assert (
        a.amounts("alpha", "XYZ") == (1, 1)
        and a.orders[stop.order.orderRef].ticket == "9:28"
    )
    if outcome == "ok":
        assert started == [target] and a.release == target and srv.broker is b
        assert response["result"]["pid"] == os.getpid()
        assert not a.quotes and not b.market.quotes
        assert set(b.symbols) == {"XYZ", "DEF"} and b.g is g
        assert not b.market.includes(b.market.requests[123])
        assert b.minute_end == b.opens + timedelta(minutes=1)
        # 原止损在新会话成交，反馈和风险占用仍落到被托管的旧策略。
        a.clock = lambda: next_scope.start
        original(b, stop, 0, state="Filled", filled=1, completed=True)
        executed(b, stop, 1, day="20250107")
        executed(b, stop, 1, day="20250107")
        assert not a.net() and not a.unsettled and len(a.fills) == 2
        assert not a.feedback["beta"].items
        assert a.feedback["alpha"].items[-1].ref == stop.order.orderRef
        assert a.mode == "HALTED" and a.paused and a.writes == before
    else:
        assert not started and a.release == "r1" and b.s.strategy == "alpha"
        assert a.quotes and b.market.quotes and set(b.symbols) == set(b.g.contracts)
