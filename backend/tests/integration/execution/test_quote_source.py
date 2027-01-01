"""独立模拟行情连接只向授权的本机账户提供市场值，禁止读取来源资产或写入来源账户。"""

import json
import runpy
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("ibapi", reason="需安装官方盈透接口才能检查两个独立网关")

from ibapi.client import PROTOBUF_MSG_ID, EClient
from ibapi.connection import Connection
from ibapi.message import OUT

from qrs.execution.account import Account, Denied
from qrs.execution.binding import sender
from qrs.execution.contracts import MarketInput
from qrs.execution.ib_socket import Incoming
from qrs.execution.ibkr import Interactive
from qrs.execution.journal import Journal, as_bytes
from qrs.execution.market import availability, reserve
from qrs.execution.release import Deployment, Gateway, resolve, stock_quota
from qrs.storage.locking import exclusive_lock

from .test_account import IDENTITY, T, ask, permit, scope, snapshot, top
from .test_ibkr import book_update, executed, original, read, receipt, update


def separate(**changes):
    """合约相同。行情网关和交易网关各有独立的纸盘身份。"""
    options = dict(port=4102, client_id=8, account="c" * 20)
    g = Gateway(
        port=4103,
        client_id=9,
        contracts={"XYZ": 410, "ABC": 411},
        lines=2,
        source=options | changes,
    )
    return Deployment(
        name="separate",
        scope=scope(broker="ibkr", session="regular"),
        gateway=g,
        parameters={},
    )


@pytest.mark.parametrize("bad", [dict(account=IDENTITY), dict(port=4103)])
def test_ambiguous_identity(bad):
    """同端口或同账户不能另报独立来源。"""
    with pytest.raises(ValueError, match="独立行情"):
        separate(**bad)


@pytest.fixture
def trading_workspace(tmp_path, isolated_host):
    """显式要求测试夹具，核对三个目录后才允许解析模拟连接或申请发送锁。"""
    from qrs.config import get_settings

    (tmp_path / "qrs-workspace.json").write_text('{"schema_version":"1.0"}')
    settings = get_settings(read_only=True)
    assert settings.workspace_root == tmp_path
    assert settings.storage_root == tmp_path / "storage"
    assert settings.runtime_root == tmp_path / ".runtime"
    return settings


def test_distinct_quotas(trading_workspace):
    """交易网关一路、行情网关两路。账户路径只绑定交易者，实际占用来自行情网关。"""
    p = separate()
    place = trading_workspace.storage_root / "trading_connections"
    place.mkdir(parents=True)
    trade = place / "trade.json"
    source = place / "source.json"
    common = dict(
        environment="paper",
        login_mode="independent",
        host="127.0.0.1",
        market_subscription_limit=60,
    )
    trade.write_text(
        json.dumps(
            dict(
                common,
                account_digest=IDENTITY,
                port=4103,
                client_id=9,
                market_data_line_limit=1,
            )
        )
    )
    with pytest.raises(PermissionError):
        resolve(p, None, IDENTITY)
    feed = dict(
        common,
        account_digest="c" * 20,
        port=4102,
        client_id=8,
        market_data_line_limit=2,
    )
    source.write_text(json.dumps(feed))
    r = resolve(p, None, IDENTITY)
    assert r.account.name == IDENTITY and r.market_quota != r.quota
    assert r.evidence()["market_quota"] == str(r.market_quota)
    assert not availability(r, p.gateway)["conflicts"]
    for k, v in (
        ("client_id", 9),
        ("host", "elsewhere"),
        ("environment", "live"),
        ("market_data_line_limit", 1),
        ("market_subscription_limit", 40),
    ):
        source.write_text(json.dumps(dict(feed, **{k: v})))
        with pytest.raises(PermissionError):
            resolve(p, None, IDENTITY)
        assert resolve(p, None, IDENTITY, account_only=True).evidence() == r.evidence()
    assert not r.ledger.exists() and not r.market_quota.exists()


def test_registered_stock_stream(trading_workspace, monkeypatch):
    """同一工作区既有股票流优先，换密钥不能沿用冻结身份，停单和只读仍能定位原账。"""
    import hashlib

    p = separate()
    key = "local-test"
    digest = hashlib.sha256(key.encode()).hexdigest()[:20]
    g = Gateway(
        port=4103,
        client_id=9,
        contracts={"XYZ": 410, "ABC": 411},
        quotes="alpaca_iex",
        iex_key_digest=digest,
        lines=2,
    )
    plan = p.model_copy(update={"gateway": g})
    place = trading_workspace.storage_root / "trading_connections"
    place.mkdir(parents=True)
    (place / "trade.json").write_text(
        json.dumps(
            dict(
                environment="paper",
                login_mode="independent",
                host="127.0.0.1",
                market_subscription_limit=60,
                client_id=9,
                port=4103,
                account_digest=IDENTITY,
                market_data_line_limit=2,
            )
        )
    )
    monkeypatch.setenv("ALPACA_API_KEY", key)
    monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
    r = resolve(plan, None, IDENTITY)
    assert r.market_quota == stock_quota(r.settings, key)
    assert key not in str(r.evidence()) and "test-secret" not in str(r.evidence())
    assert not availability(r, g)["conflicts"] and not r.market_quota.exists()
    with exclusive_lock(r.market_quota / "stream.lock"):
        assert availability(r, g)["conflicts"] == ["stock_stream"]
    assert not availability(r, g)["conflicts"]
    monkeypatch.setenv("ALPACA_API_KEY", "changed")
    with pytest.raises(PermissionError, match="来源身份"):
        resolve(plan, None, IDENTITY)
    assert resolve(plan, None, IDENTITY, account_only=True).evidence() == r.evidence()


def test_preflight_respects_live_owner_and_rolling_budget(tmp_path):
    """实验让出与比赛冲突的客户号和线路。退出后滚动额度仍等原始窗口。"""
    g = separate().gateway.model_copy(
        update={"bars": ("XYZ",), "bar_limit": 1, "lines": 3}
    )
    r = SimpleNamespace(quota=tmp_path / "orders", market_quota=tmp_path / "feeds")
    assert not availability(r, g, now=100)["conflicts"] and not list(tmp_path.iterdir())
    source = r.market_quota
    with exclusive_lock(source / "client-8.lock"):
        reserve(source, g, 3, 1, now=100)
        path = source / "market-subscription-quota.json"
        before = path.read_bytes()
        state = availability(r, g, now=101)
        assert state["conflicts"] == ["market_client", "market_lines", "bar_pacing"]
        assert (state["lines_free"], state["bars_free"], state["wait_seconds"]) == (
            0,
            0,
            600,
        )
        other = g.model_copy(
            update={"source": g.source.model_copy(update={"client_id": 19})}
        )
        assert availability(r, other, now=101)["conflicts"] == [
            "market_lines",
            "bar_pacing",
        ]
        assert path.read_bytes() == before and not r.quota.exists()
    assert availability(r, g, now=700)["conflicts"] == ["bar_pacing"]
    assert not availability(r, g, now=701)["conflicts"] and path.read_bytes() == before
    with (
        exclusive_lock(r.quota / "client-9.lock"),
        exclusive_lock(r.quota / "account-subscription.lock"),
    ):
        assert availability(r, g, now=701)["conflicts"] == [
            "client",
            "account_subscription",
        ]


@pytest.fixture
def pair(tmp_path):
    """两个独立套接字的协议实收，不请求任何外部地址。"""
    with connected(tmp_path, separate()) as session:
        yield session


@contextmanager
def connected(tmp_path, p, *, path=None, resume=False, account="DU_TEST_0"):
    """固定回读票号，按交易账户建立同源或独立行情的协议对端。"""
    b = Interactive(
        p, SimpleNamespace(quota=tmp_path / "orders", market_quota=tmp_path / "market")
    )
    targets = []
    links = (b.link, b.feed) if b.link is not b.feed else (b.link,)
    for n, link in enumerate(links):
        api = link.api
        api.conn = Connection("127.0.0.1", 0)
        api.conn.socket, peer = socket.socketpair()
        api.connState = EClient.CONNECTED
        api.serverVersion_ = 226
        targets.append(peer)
        peer.settimeout(0.2)
        link.number = 27 + n
        link.account = "DU_TEST_1" if n else account
        link.directory.mkdir(parents=True, exist_ok=True)
    b.identity = ("ibkr", "paper", p.scope.account)
    a = Account(Journal(path, create=bool(path) and not resume), lambda: T, b)
    b.readonly = False
    b.account = a
    a.prepare(p.scope, "release")
    if not resume:
        a.claim(snapshot(cash_unit="0.0001", account=p.scope.account))
        permit(a, mode="ACTIVE", paused=False)
        a.receive(top())
    try:
        yield a, b, *targets
    finally:
        for link, peer in zip(links, targets, strict=True):
            if link.api.conn and link.api.conn.socket:
                link.api.conn.socket.close()
                link.api.conn.socket = None
            link.rx.close()
            link.tx.close()
            peer.close()
        a.store.close()


@pytest.mark.parametrize(
    "kind",
    [
        OUT.REQ_ACCT_DATA,
        OUT.REQ_OPEN_ORDERS,
        OUT.REQ_EXECUTIONS,
        OUT.PLACE_ORDER,
        OUT.CANCEL_ORDER,
        OUT.REQ_GLOBAL_CANCEL,
    ],
)
def test_only_market(pair, kind):
    """行情连接在两种协议入口及真实写出边界均拦截越权请求。"""
    _, b, _, market = pair
    for name, op in (("sendMsg", kind), ("sendMsgProtoBuf", PROTOBUF_MSG_ID + kind)):
        with pytest.raises(PermissionError, match="行情"):
            getattr(b.feed.api, name)(op, b"")
    with pytest.raises(PermissionError, match="行情"):
        b.feed.api.transmit(b"blocked", lambda: None, lambda: None)
    market.setblocking(False)
    with pytest.raises(BlockingIOError):
        market.recv(1)


@pytest.mark.parametrize("occupied", [0, 33])
def test_close_under_load(pair, monkeypatch, occupied):
    """满载退订沿用活跃窗口。前一秒已有的请求和两种退订共同计数。"""
    _, b, trade, _ = pair
    b.market_active = True
    b.market.requests = {k: ("bar" if k < 40 else "quote", f"S{k}") for k in range(60)}
    clock = [100.0]
    sent = []

    def pause(wait):
        """只推进关闭过程中的虚拟单调时钟。"""
        assert 0 < wait <= 1.02
        clock[0] += wait

    monkeypatch.setattr(
        "qrs.execution.ibkr.time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=pause),
    )
    monkeypatch.setattr(
        b.feed.api, "cancelRealTimeBars", lambda k: sent.append((k, "bar", clock[0]))
    )
    monkeypatch.setattr(
        b.feed.api, "cancelMktData", lambda k: sent.append((k, "quote", clock[0]))
    )
    initial = [99.8] * occupied
    b.feed.pacing = initial.copy()
    b.close()
    assert trade.recv(1) == b""
    assert [(k, kind) for k, kind, _ in sent] == [
        (k, "bar" if k < 40 else "quote") for k in range(60)
    ]
    all_requests = initial + [t for _, _, t in sent]
    assert (
        max(sum(start <= t < start + 1 for t in all_requests) for start in all_requests)
        <= 36
    )
    assert 101 < clock[0] < 103
    # 本机写出满足窗口时，对端仍可能把两批读进同一秒。模拟首批积压 80 毫秒。
    received = [max(t, 100.08) for _, _, t in sent]
    assert max(sum(t <= u < t + 1 for u in received) for t in received) <= 50


@pytest.mark.parametrize("ready", [0, 15, 39, 40])
def test_rotation_keeps_bar_slots(pair, monkeypatch, ready):
    """重连后新增连续线可能还要等配额。分批轮换仍给全部连续线留位。"""
    a, b, _, _ = pair
    symbols = {"XYZ": 410, "ABC": 411, **{f"S{i}": 1400 + i for i in range(48)}}
    bars = tuple(symbols)[2:42]
    b.g = b.g.model_copy(
        update=dict(
            contracts=symbols,
            lines=60,
            bars=bars,
            priority=("XYZ", "ABC"),
            record_only=tuple(symbols)[2:],
        )
    )
    b.market.configure(b.g, 10)
    b.symbols = symbols
    b.market_active = True
    b.limited = 250
    sent = []
    canceled = []
    monkeypatch.setattr(
        b.feed.api, "reqMktData", lambda k, c, *args: sent.append((k, c))
    )
    monkeypatch.setattr(b.feed.api, "cancelMktData", canceled.append)
    for i, s in enumerate(bars[:ready]):
        b.market.subscribe(("bar", s), i + 100, 99)
    for i, s in enumerate(tuple(symbols)[:20]):
        b.market.subscribe(("quote", s), i + 200, 94)
    b._schedule(100, a)
    assert len(sent) == len(canceled) == 1
    assert len(b.market.lines) == ready + 20
    with pytest.raises(ValueError, match="配额"):
        b.market.subscribe(("quote", "S47"), 400, 100)
    assert all(("quote", s) in b.market.lines for s in ("XYZ", "ABC"))
    assert len([k for k, s in b.market.lines if k == "bar"]) == ready
    b._schedule(100.26, a)
    assert len(sent) == len(canceled) == 2
    b.limited = 0
    b.feed.pacing.clear()
    monkeypatch.setattr(b.feed.api, "reqRealTimeBars", lambda *args: None)
    for t in (101, 102.1):
        b._schedule(t, a)
        b.feed.pacing.clear()
    assert len(sent) == len(canceled) == 4
    assert len(b.market.lines) == 60 and all(("bar", s) in b.market.lines for s in bars)


@pytest.mark.parametrize("lost", [(200,), (200, 202, 201)])
def test_rotation_and_simultaneous_conflict(pair, monkeypatch, lost):
    """两路常驻和一路轮换一起报错时，核验每帧实际补入的报价，覆盖分批退订。"""
    from qrs.execution.ib_socket import Incoming

    a, b, _, _ = pair
    symbols = {"XYZ": 410, "ABC": 411, **{f"S{i}": 1400 + i for i in range(48)}}
    b.g = b.g.model_copy(
        update=dict(
            contracts=symbols,
            lines=60,
            bars=tuple(symbols)[2:42],
            priority=("XYZ", "ABC"),
        )
    )
    b.market.configure(b.g, 10)
    b.symbols = symbols
    b.market_active = True
    real = {}

    def receive(k, c, *args):
        """接收端独立计数，限制以实际收到的退订和订阅为准。"""
        real[k] = c
        assert len(real) <= 20 and sum(v >= 1400 for v in real.values()) <= 18

    monkeypatch.setattr(b.feed.api, "reqMktData", receive)
    monkeypatch.setattr(b.feed.api, "cancelMktData", real.pop)
    for i, s in enumerate(b.g.bars):
        b.market.subscribe(("bar", s), i + 100, 95)
    for i, s in enumerate(tuple(symbols)[:20]):
        b.market.subscribe(("quote", s), i + 200, 95)
        real[i + 200] = symbols[s]
    for request in lost:
        b._error(
            Incoming(100_000_000_000, T, "error", (request, 0, 10197, "conflict", "")),
            a,
            link=b.feed,
        )
    failed = {410} if len(lost) == 1 else {410, 411}
    for i in range(8):
        b._schedule(100 + i * 0.25, a)
        assert len(real) == 20 - len(failed) and not failed.intersection(real.values())
    b._schedule(102, a)
    assert len(real) == 20 and {410, 411} <= set(real.values())


def test_lost_source_clears_recorded_coverage(pair):
    """行情套接字丢失时原始观察含失效边界，交易账户仍能独立核账。"""
    a, b, _, _ = pair
    b.market.subscribe(("quote", "XYZ"), 104, 0)
    b.market.quotes["XYZ"] = top()
    b._lost_market(a, ConnectionError("断开"))
    assert b.feed_failed and not a.quotes and not b.market.requests
    assert b.data_events[-1]["kind"] == "source_lost"
    assert b.link.api.isConnected() and a.mode == "HALTED"


@pytest.mark.parametrize("finish", ["running", "shutdown", "dropped"])
def test_concurrent_conflicts(pair, monkeypatch, finish):
    """同秒满载冲突时立即作废旧行情，待撤线路继续占名额，账户处理不等待下一秒。"""
    from qrs.execution.ib_socket import Incoming
    from qrs.execution.market import reserve

    a, b, trade, _ = pair
    symbols = {f"S{i}": 1400 + i for i in range(60)}
    b.g = b.g.model_copy(
        update=dict(contracts=symbols, lines=60, bars=tuple(symbols)[:40])
    )
    b.market.configure(b.g, 10)
    b.market_active = True
    b.symbols = symbols
    subscribed = []
    monkeypatch.setattr(
        b.feed.api,
        "reqMktData",
        lambda k, c, *args: subscribed.append((k, c, clock[0], len(sent))),
    )
    reserve(b.feed.directory, b.g, 60, 40)
    quota = b.feed.directory / "market-subscription-quota.json"
    clock = [100.0]
    sent = []
    initial = [99.8] * 33
    b.feed.pacing = initial.copy()

    def pause(delay):
        """只有退出才允许等候，正常交易时禁止阻塞。"""
        assert finish == "shutdown" and 0 < delay <= 1.02
        clock[0] += delay

    monkeypatch.setattr(
        "qrs.execution.ibkr.time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            monotonic_ns=lambda: int(clock[0] * 10**9),
            sleep=pause,
        ),
    )
    monkeypatch.setattr(
        b.feed.api, "cancelRealTimeBars", lambda k: sent.append((k, "bar", clock[0]))
    )
    monkeypatch.setattr(
        b.feed.api, "cancelMktData", lambda k: sent.append((k, "quote", clock[0]))
    )
    for k, symbol in enumerate(symbols, 101):
        b.market.subscribe(("bar" if k < 141 else "quote", symbol), k, 99)
    expected = [(k, kind) for k, (kind, _) in b.market.requests.items()]
    for k, _ in expected:
        event = Incoming(99_990_000_000, T, "error", (k, 0, 10197, "conflict", ""))
        b._error(event, a, link=b.feed)
    assert not b.market.requests and not a.quotes and a.mode == "ACTIVE"
    b._schedule(100.0, a)
    assert len(sent) == 3
    assert json.loads(quota.read_bytes())["allocations"]["8"] >= 57
    trade.setblocking(False)
    with pytest.raises(BlockingIOError):
        trade.recv(1)
    if finish == "shutdown":
        b.close()
    elif finish == "dropped":
        # 上游丢弃全部订阅后，排队的旧编号也不再发送。
        b._error(
            Incoming(100_000_000_001, T, "error", (-1, 0, 1101, "lost", "")),
            a,
            link=b.feed,
        )
        b.close()
        expected = expected[:3]
    else:
        for t in (100.6, 100.86, 101.14, 101.9):
            clock[0] = t
            b._schedule(t, a)
        assert a.mode == "ACTIVE" and len(b.market.requests) == len(subscribed) == 12
        assert all(count == 60 and c < 1440 for _, c, _, count in subscribed)
    assert [(k, kind) for k, kind, _ in sent] == expected
    allocation = json.loads(quota.read_bytes())
    assert allocation["allocations"] == ({"8": 12} if finish == "running" else {})
    assert len(allocation["requests"]) == 40
    times = initial + [t for _, _, t in sent] + [t for _, _, t, _ in subscribed]
    assert max(sum(start <= t < start + 1 for t in times) for start in times) <= 36


@pytest.mark.parametrize(
    "case",
    [
        "millis",
        "retry",
        "lost",
        "old",
        "legacy",
        "late",
        "skew",
        "occupied",
        "rolled_back",
        "offline",
        "seconds_skew",
        "stale",
    ],
)
def test_clock_probe(pair, monkeypatch, case):
    """校时优先毫秒。超时后只在健康连接上补查一次不同回调，偏差和旧回复不能放行。"""
    from datetime import UTC, datetime, timedelta

    from qrs.execution.ib_socket import Incoming

    _, b, _, market = pair
    link = b.feed
    legacy = case in {"old", "legacy"}
    link.version = 196 if legacy else link.api.serverVersion()
    attempts = []

    def wait(done, handle, timeout=15):
        """读取官方请求帧，模拟两种精度的回调和迟到回复。"""
        data = market.recv(4096)
        request = int.from_bytes(data[4:8], "big") - PROTOBUF_MSG_ID
        attempts.append(request)
        now = datetime.now(UTC)
        if len(attempts) == 1:
            assert request == (
                OUT.REQ_CURRENT_TIME if legacy else OUT.REQ_CURRENT_TIME_IN_MILLIS
            )
            if case == "occupied":
                handle(Incoming(1, now, "error", (-1, 0, 326, "occupied", "")))
            if case == "lost":
                link.receipts.loss = True
            if case == "offline":
                link.receipts.offline_ns = time.monotonic_ns()
            if case not in {"millis", "legacy", "skew", "rolled_back", "stale"}:
                raise TimeoutError("clock")
        assert not done()
        if not legacy and len(attempts) == 1:
            moment = now - timedelta(milliseconds=1600) if case == "millis" else now
            value = int(moment.timestamp() * 1000) + (30000 if case == "skew" else 0)
            at = now - timedelta(seconds=1) if case == "rolled_back" else now
            handle(
                Incoming(
                    0 if case == "stale" else time.monotonic_ns(),
                    at,
                    "currentTimeInMillis",
                    (value,),
                )
            )
        else:
            assert request == OUT.REQ_CURRENT_TIME
            handle(
                Incoming(
                    time.monotonic_ns(),
                    now,
                    "currentTimeInMillis",
                    (int(now.timestamp() * 1000),),
                )
            )
            assert not done()
            if case == "late":
                raise TimeoutError("seconds")
            value = int(now.timestamp()) - (30 if case == "seconds_skew" else 0)
            handle(Incoming(time.monotonic_ns(), now, "currentTime", (value,)))
        assert done()

    monkeypatch.setattr(link, "wait", wait)
    if case in {"millis", "legacy", "retry"}:
        clock = link.clock()
        assert clock["clock_retry"] == (case == "retry")
        assert clock["clock_unit"] == ("ms" if case == "millis" else "s")
        assert abs((clock["broker"] - clock["local"][1]).total_seconds()) < 2
    elif case in {"skew", "seconds_skew", "rolled_back", "stale"}:
        with pytest.raises(PermissionError, match="校时"):
            link.clock()
    else:
        with pytest.raises(ConnectionError if case == "occupied" else TimeoutError):
            link.clock()
    assert len(attempts) == (2 if case in {"retry", "late", "seconds_skew"} else 1)


@pytest.mark.parametrize("later", ["quiet", "size", "one_price"])
def test_expired_stream_refresh(pair, later):
    """有效报价到龄即换号。只改量或单侧变价不得延长原价时效，换号仍无双边才退避。"""
    from datetime import timedelta

    a, b, _, market = pair
    b._subscribe()
    b._schedule(1, a)
    assert market.recv(4096)
    book = b.market
    key = ("quote", "XYZ")
    other = ("quote", "ABC")
    request = book.lines[key].request
    age = book.age
    for field, value in (
        ("type", 1),
        ("bid", 98),
        ("ask", 99),
        ("bid_size", 1),
        ("ask_size", 1),
    ):
        book.price(request, field, value, T, 1)
    assert key[1] in book.quotes and age >= 2
    if later != "quiet":
        at = T + timedelta(seconds=age - 1)
        if later == "one_price":
            book.price(request, "ask", 100, at, age)
        book.price(request, "ask_size", 5, at, age)
    assert book.quotes["XYZ"].bid_at == T
    b._schedule(1 + age + 0.01, a)
    assert "XYZ" not in a.quotes and "XYZ" not in book.quotes
    assert key in book.lines and key not in book.retry and key not in book.failures
    assert book.lines[key].request != request
    assert book.price(request, "bid", 98, T, 1 + age) is None
    assert other not in book.lines and book.failures[other] == 1
    b._schedule(1 + 2 * age + 0.02, a)
    assert key not in book.lines and book.failures[key] == 1
    assert book.retry[key] == pytest.approx(3 + 2 * age + 0.02)


@pytest.mark.parametrize("urgent", [False, True])
def test_silent_stream_probes(pair, urgent):
    """静默的旧请求永不复活。持续静默时按分钟试探，保护缺口可提前一次。"""
    a, b, _, market = pair
    b._subscribe()
    book = b.market
    key, other = ("quote", "XYZ"), ("quote", "ABC")
    b._schedule(1, a)
    assert market.recv(4096)
    start = 1
    retired = []
    for i, delay in enumerate((2, 4, 4 if urgent else 60, 60), 1):
        retired.append(book.lines[key].request)
        end = start + book.age + 0.01
        b._schedule(end, a)
        assert key not in book.lines and book.failures[key] == i
        if i == 3 and urgent:
            a.positions["owner", "XYZ"] = SimpleNamespace(
                symbol="XYZ", gap_at=T, revoked=False, qty=1
            )
        b._schedule(end + delay - 0.5, a)
        assert key not in book.lines
        start = end + delay + 0.01
        b._schedule(start, a)
        assert key in book.lines
        if urgent and i == 3:
            assert other not in book.lines
    new = book.lines[key].request
    assert new not in retired and len(set(retired)) == 4
    for request in retired:
        assert book.price(request, "bid", 100, T, start) is None
    assert "XYZ" not in book.quotes and "XYZ" not in a.quotes
    for field, value in (("type", 1), ("bid", 98), ("ask", 99), ("bid_size", 1)):
        assert book.price(new, field, value, T, start) == ("XYZ", None)
        assert book.failures[key] == 4
    assert book.price(new, "ask_size", 1, T, start)[1].bid == 98
    assert key not in book.retry and key not in book.failures


@pytest.mark.parametrize("reason", [10197, "market_type_3", 354])
def test_conflict_after_silence(pair, reason):
    """先静默又收到明确错误时，保护需求不能缩短冲突退避或解锁无权请求。"""
    _, b, _, _ = pair
    book = b.market
    key = "quote", "XYZ"
    for k, now in enumerate((0, 2, 6), 1):
        book.subscribe(key, k, now)
        b._remove(k, now, "stale")
    for k, now in enumerate((66, 68, 72), 4):
        book.subscribe(key, k, now)
        b._remove(k, now, reason)
        assert key not in book.wanted(now, urgent=["XYZ"])
        if reason == 354:
            break
    assert key not in book.wanted(86400, urgent=["XYZ"])


def _competing_pair(a, b, *, reason=10197):
    """第一路三次被拒。第二路两次被拒，随后换新请求。"""
    book = b.market
    for now, request, symbol, code in (
        (0, 100, "XYZ", reason),
        (2, 101, "XYZ", 10197),
        (2, 102, "ABC", 10197),
        (4, 103, "ABC", 10197),
        (6, 104, "XYZ", 10197),
    ):
        book.subscribe(("quote", symbol), request, now)
        b._error(
            Incoming(now * 10**9, T, "error", (request, 0, code, "conflict", "")),
            a,
            link=b.feed,
        )
    assert book.failures == {("quote", "XYZ"): 3, ("quote", "ABC"): 2}
    assert not a.quotes and not book.quotes
    book.subscribe(("quote", "ABC"), 105, 9)


def _valid_peer(book, request, now):
    """独立请求的双边时价和数量齐备。"""
    for key, value in (
        ("type", 1),
        ("bid", 98),
        ("ask", 99),
        ("bid_size", 1),
        ("ask_size", 1),
    ):
        result = book.price(request, key, value, T, now)
    assert result[1].bid == 98


@pytest.mark.parametrize("result", ["quote", "stale", "rotate", 10197, 354])
def test_competing_session_probe(pair, result):
    """同连接有新的恢复证据时只重查一次。试探仍受报价和额度约束。"""
    from ibapi.client import CancelMarketDataProto, MarketDataRequestProto
    from ibapi.message import OUT

    from .test_ibkr import outbound

    a, b, trade, market = pair
    key = "quote", "XYZ"
    book = b.market
    _competing_pair(a, b)
    assert key not in book.wanted(999, urgent=["XYZ"])
    for field, value in (("type", 1), ("bid", 97), ("ask", 98), ("bid_size", 5)):
        assert not book.price(105, field, value, T, 9)[1]
    assert key not in book.wanted(999)
    assert book.price(105, "ask_size", 1, T, 9)[1].ask == 98
    assert key not in book.wanted(65.99, held=["XYZ"], watch=["XYZ"])
    assert key in book.wanted(66)
    assert book.price(104, "bid", 100, T, 66) is None
    assert not a.quotes and set(book.quotes) == {"ABC"}
    assert book.failures[key] == 3
    b._subscribe()
    _valid_peer(book, 105, 66)
    b._schedule(66, a)
    probe = book.lines[key].request
    assert probe not in range(100, 106)
    assert outbound(market)[0] == OUT.REQ_MARKET_DATA_TYPE
    for request in range(100, 105):
        code, raw = outbound(market)
        assert code == OUT.CANCEL_MKT_DATA
        assert CancelMarketDataProto.FromString(raw).reqId == request
    code, raw = outbound(market)
    assert code == OUT.REQ_MKT_DATA
    msg = MarketDataRequestProto.FromString(raw)
    assert (msg.reqId, msg.contract.conId, msg.contract.symbol) == (probe, 410, "XYZ")
    for peer in (trade, market):
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)
    assert len(book.requests) == 2 and "XYZ" not in a.quotes
    if result == "quote":
        for name, args in (
            ("marketDataType", (1,)),
            ("tickPrice", (1, 98, None)),
            ("tickSize", (0, 20)),
            ("tickPrice", (2, 99, None)),
            ("tickSize", (3, 0)),
            ("tickSize", (3, 9)),
            ("tickPrice", (2, 99, None)),
        ):
            b._data(Incoming(67 * 10**9, T, name, (probe, *args)), a)
            assert "XYZ" not in a.quotes
        assert not any(x["kind"] == "quote_recovered" for x in b.data_events)
        for size in (4, 7):
            b._data(Incoming(67 * 10**9, T, "tickSize", (probe, 3, size)), a)
        (event,) = [x for x in b.data_events if x["kind"] == "quote_recovered"]
        assert event["request"] == probe and event["rejected"] == 6
        assert event["quote"].ask_size == 4 and a.quotes["XYZ"].ask_size == 7
        assert key not in book.failures and key not in book.retry
        b._remove(probe, 68, 10197)
        assert book.retry[key] == 70
    else:
        b._remove(probe, 67, result)
        b._remove(105, 68, 10197)
        book.subscribe(("quote", "ABC"), 108, 70)
        _valid_peer(book, 108, 71)
        assert key not in book.wanted(86400, urgent=["XYZ"])
        assert "XYZ" not in book.quotes
    assert a.mode == "ACTIVE" and not a.orders


def test_competing_probe_for_fill(pair):
    """成交后缺保护且同源已恢复，提前原有的一次重查。只用本票新号双边发出止损。"""
    a, b, orders, _ = pair
    assert not ask(a)
    buy = read(orders)
    _competing_pair(a, b)
    original(b, buy, 2, filled=1)
    executed(b, buy, 1)
    key = "quote", "XYZ"
    lot = a.positions["alpha", "XYZ"]
    assert a.waiting["alpha", "XYZ"] == "quote"
    start = lot.gap_at
    assert start and lot.gap_qty == 1 and a.amounts("alpha", "XYZ") == (0, 0)
    b._subscribe()
    book = b.market
    assert key not in book.wanted(9, urgent=["XYZ"])
    _valid_peer(book, 105, 9)
    b._schedule(9, a)
    assert key not in book.lines and key not in book.wanted(9.999, urgent=["XYZ"])
    b._schedule(10, a)
    probe = book.lines[key].request
    assert probe > 105 and book.failures[key] == 3
    for number, size in ((104, 3), (probe, 0), (probe, 3)):
        for name, values in (
            ("marketDataType", (1,)),
            ("tickPrice", (1, 98, None)),
            ("tickSize", (0, 12)),
            ("tickPrice", (2, 99, None)),
            ("tickSize", (3, size)),
        ):
            b._data(Incoming(time.monotonic_ns(), T, name, (number, *values)), a)
        if number != probe or not size:
            assert a.amounts("alpha", "XYZ") == (0, 0) and "XYZ" not in a.quotes
    stop = read(orders)
    assert stop.order.orderType == "STP" and stop.order.totalQuantity == "1"
    assert stop.order.auxPrice == 95 and stop.order.action == "SELL"
    assert lot.gap_at == start and a.amounts("alpha", "XYZ") == (1, 0)
    original(b, stop, 1, filled=0, state="PreSubmitted")
    assert not lot.gap_at and a.amounts("alpha", "XYZ") == (1, 1)
    assert b.traffic()[0]["transactions"] == 2


def test_competing_probe_keeps_earlier_slot(pair):
    """配额暂缺时，后续同连接恢复证据不能把已提前的重查推回去。"""
    a, b, _, _ = pair
    key = "quote", "XYZ"
    _competing_pair(a, b)
    book = b.market
    _valid_peer(book, 105, 9)
    assert key not in book.wanted(9, urgent=["XYZ"])
    b._remove(105, 9, 10197)
    book.subscribe(("quote", "ABC"), 106, 11)
    _valid_peer(book, 106, 11)
    assert key in book.wanted(11, urgent=["XYZ"])
    book.subscribe(key, 107, 11)
    b._remove(107, 12, 10197)
    assert key not in book.wanted(3600, urgent=["XYZ"])


def test_competing_probe_requires_same_incident(pair):
    """不同错误交错时仍由原路径核实，不拿另一条线的成功重置错误上限。"""
    a, b, _, _ = pair
    _competing_pair(a, b, reason=10090)
    _valid_peer(b.market, 105, 9)
    assert ("quote", "XYZ") not in b.market.wanted(999, urgent=["XYZ"])


@pytest.mark.parametrize("prior", ["older", "maintained", "unrelated", "none"])
def test_competing_probe_needs_fresh_recovery(pair, prior):
    """旧请求、未遇冲突的报价及未收齐的双边都不能证明同一会话已能恢复。"""
    a, b, _, _ = pair
    book = b.market
    if prior != "unrelated":
        book.subscribe(("quote", "ABC"), 201, 0)
        b._remove(201, 0, 10197)
    for t, number in ((0, 202), (2, 203)):
        book.subscribe(("quote", "XYZ"), number, t)
        b._remove(number, t, 10197)
    if prior in {"older", "maintained"}:
        book.subscribe(("quote", "ABC"), 204, 5)
    book.subscribe(("quote", "XYZ"), 205, 6)
    b._remove(205, 6, 10197)
    now = 7
    if prior == "maintained":
        # 1102 沿用旧编号。断线后等首个回调的起点会更新，原始订阅时刻保留。
        for code in (1100, 1102):
            b.feed.receipts.error(-1, 0, code, "market", "")
            b._drain(a)
        assert book.requests == {204: ("quote", "ABC")}
        now = time.monotonic()
        assert not list(book.stalled(now))
    elif prior != "older":
        book.subscribe(("quote", "ABC"), 204, now)
    if prior == "none":
        book.price(204, "type", 1, T, now)
    else:
        _valid_peer(book, 204, now)
    assert ("quote", "XYZ") not in book.wanted(now + 999, urgent=["XYZ"])


@pytest.mark.parametrize("count", [255, 256, 257, 513])
def test_next_batch_stays_readable(pair, count):
    """两条连接都按批交付，队尾有工作时立即唤醒，排完不空转。"""
    import select

    a, b, _, _ = pair
    for n in range(count):
        b.link.receipts.nextValidId(50 + n)
        b.feed.receipts.tickSize(991, 0, 1)
    pending = count
    while pending:
        assert select.select(b.inputs(), [], [], 0)[0] == b.inputs()
        b._drain(a)
        pending = max(0, pending - 256)
        assert len(b.link.receipts.items) == len(b.feed.receipts.items) == pending
        assert b.link.number == 49 + count - pending
    assert not select.select(b.inputs(), [], [], 0)[0]


def test_same_tape_and_native_callbacks(tmp_path):
    """逐条比较同源实时、分离实时和固定回报历史端，核对真实写入的协议帧。"""
    pytest.importorskip("vnpy_portfoliostrategy")
    from qrs.execution.history import Recorded
    from qrs.execution.native import Realtime

    source = (
        Path(__file__).resolve().parents[4]
        / "workspaces/examples/protected_equity/strategy.py"
    )
    rule = runpy.run_path(str(source))["Rule"]
    plan = separate()
    default = plan.model_copy(
        update={"gateway": plan.gateway.model_copy(update={"source": None})}
    )
    tape = [(99, 100, 20), (99.02, 100.01, 20), (99.01, 100, 20), (99, 100, 20)]

    def run(config):
        """账户逐笔推进，策略和历史模板各持独立状态，首个回调差异直接报错。"""
        trace = []
        with connected(
            tmp_path / config.gateway.quotes / str(bool(config.gateway.source)), config
        ) as session:
            a, b, peer, *market = session
            live, history = (
                cls(a.scope, rule(units=2)) for cls in (Realtime, Recorded)
            )
            b.market.subscribe(("quote", "XYZ"), 101, 0)
            b.feed.receipts.push(
                Incoming(time.monotonic_ns(), T, "marketDataType", (101, 1))
            )
            flow = a.feedback["alpha"]

            def callback(fact, cursor, event_id=None):
                """每次回调同时保留策略输入、动作、状态、原票占用、持仓及资金。"""
                state, actions = live.dispatch(fact, T)
                assert as_bytes([state, actions]) == as_bytes(history.dispatch(fact, T))
                a.checkpoint(
                    owner="alpha", cursor=cursor, state=state, input_id=event_id
                )
                for action in actions:
                    assert not a.propose(action, epoch=a.epoch, release=a.release)
                a.flush()
                trace.append(
                    as_bytes(
                        [
                            fact,
                            state,
                            actions,
                            a.portfolio(),
                            a.amounts("alpha", "XYZ"),
                            a.budget(),
                        ]
                    )
                )

            def observe(i):
                """先消费已到原票、成交与费用，再交下一条已录行情。"""
                while flow.cursor < len(flow.items):
                    callback(flow.items[flow.cursor], flow.cursor + 1)
                bid, ask_price, size = tape[i]
                book_update(b, T, bid=bid, ask=ask_price, volume=size)
                b._drain(a)
                value = MarketInput.model_validate(
                    dict(
                        event_id=f"t{i}",
                        decision=dict(
                            available_at=T,
                            features={"signal": "buy" if i == 0 else "hold"},
                        ),
                    )
                )
                callback(a.context(value), flow.cursor, value.event_id)

            observe(0)
            buy = read(peer)
            assert buy.order.orderType == "LMT" and buy.order.totalQuantity == "2"
            original(b, buy, 2, filled=1)
            executed(b, buy, 1)
            stop = read(peer)
            assert stop.order.totalQuantity == "1" and stop.order.orderType == "STP"
            assert a.amounts("alpha", "XYZ") == (1, 0)
            original(b, stop, 1, filled=0, state="PreSubmitted")
            observe(1)
            assert a.amounts("alpha", "XYZ") == (1, 1)
            update(b, buy.orderId, "Filled", 2, 0)
            executed(b, buy, 2)
            changed = read(peer)
            assert (
                changed.orderId == stop.orderId and changed.order.totalQuantity == "2"
            )
            assert a.amounts("alpha", "XYZ") == (2, 0)
            original(b, changed, 2, filled=0, state="PreSubmitted")
            for n in (2, 1, 2):
                receipt(
                    b,
                    "commissionAndFeesReport",
                    SimpleNamespace(
                        execId=f"fill-27-{n}",
                        commissionAndFees=0.01,
                        currency="USD",
                        realizedPNL=0.0,
                    ),
                )
            executed(b, buy, 2)
            observe(2)
            assert a.amounts("alpha", "XYZ") == (2, 2)
            permit(a, mode="HALTED", paused=True)
            observe(3)
            assert (
                len(a.fills) == len(a.fees) == 2
                and len(a.writes) == 3
                and a.mode == "HALTED"
            )
            trade, *feeds = b.traffic()
            assert trade["transactions"] == 3 and len(market) == len(feeds)
            if market:
                (feed,) = feeds
                assert (
                    feed["market_only"]
                    and feed["account_requests"] == feed["transactions"] == 0
                )
                market[0].setblocking(False)
                with pytest.raises(BlockingIOError):
                    market[0].recv(1)
            return trace, [
                p.SerializeToString(deterministic=True) for p in (buy, stop, changed)
            ]

    left, orders = run(default)
    right, other = run(plan)
    assert orders == other and len(left) == len(right) >= 12
    for seq, (a, b) in enumerate(zip(left, right, strict=True)):
        assert a == b, seq


def test_independent_accounts_reusing_ticket_and_execution_ids(trading_workspace):
    """同票、同逐笔号、同请求号并发。单方断流和重启不转移仓位、订阅或发送权。"""
    import secrets
    from dataclasses import replace

    from qrs.execution.release import account_resources

    def config(split):
        """两账户的网关、注册和锁都留在本次隔离目录。"""
        p = separate()
        plan = p.model_copy(
            update={
                "scope": p.scope.model_copy(update={"account": secrets.token_hex(10)}),
                "gateway": p.gateway
                if split
                else p.gateway.model_copy(update={"source": None, "port": 4104}),
            }
        )
        r = account_resources(trading_workspace, plan)
        owner = trading_workspace.runtime_root / "owners" / (r.key + ".json")
        return plan, replace(r, owner=owner)

    def live(p, r, *, resume=False):
        """控制模拟账户和真实发送锁的接续。"""
        return connected(
            r.account,
            p,
            path=r.ledger,
            resume=resume,
            account="DU_SPLIT" if p.gateway.source else "DU_OWN",
        )

    def open_position(a, b, peer):
        """相同的本地票号与回报引用，双方仍须各自确认一股保护。"""
        b.market.subscribe(("quote", "XYZ"), 101, 0)
        b.feed.receipts.push(
            Incoming(time.monotonic_ns(), T, "marketDataType", (101, 1))
        )
        book_update(b, T)
        b._drain(a)
        assert not ask(a, qty=1)
        buy = read(peer)
        assert buy.orderId == 27 and buy.order.account == b.link.account
        original(b, buy, 1, state="Filled", filled=1)
        executed(b, buy, 1)
        stop = read(peer)
        assert stop.orderId == 28 and stop.order.orderType == "STP"
        original(b, stop, 1, state="PreSubmitted", filled=0)
        assert a.amounts("alpha", "XYZ") == (1, 1)
        return buy, stop

    left, primary_resources = config(False)
    right, other_resources = config(True)
    with (
        sender(
            primary_resources, action="claim", previous=None, paper=False
        ) as bind_left,
        live(left, primary_resources) as (a, own, peer),
    ):
        bind_left()
        with (
            sender(
                other_resources, action="claim", previous=None, paper=False
            ) as bind_right,
            live(right, other_resources) as (d, split, venue, _),
        ):
            bind_right()
            buy, primary = open_position(a, own, peer)
            other, stop = open_position(d, split, venue)
            assert (
                primary.order.account != stop.order.account
                and a.tickets.keys() == d.tickets.keys()
            )
            assert a.fills.keys() == d.fills.keys() == {"fill-27-1"}
            assert a.budget() == d.budget()
            receipt(
                split,
                "commissionAndFeesReport",
                SimpleNamespace(
                    execId="fill-27-1",
                    commissionAndFees=0.1,
                    currency="USD",
                    realizedPNL=0.0,
                ),
            )
            split._lost_market(d, ConnectionError("disconnect"))
            assert d.mode == "HALTED" and not d.quotes and not split.market.requests
            assert split.link.api.isConnected() and not split.feed.api.isConnected()
            assert (
                a.mode == "ACTIVE"
                and a.quotes
                and own.market.requests == {101: ("quote", "XYZ")}
            )
            assert not a.fees and len(d.fees) == 1
            assert a.cash == 9900 and str(d.cash) == "9899.9"
            assert split.traffic()[1]["transactions"] == 0
            with (
                pytest.raises(OSError),
                sender(other_resources, action="resume", previous=None, paper=False),
            ):
                pytest.fail("重复取得了右侧发送权")
        original(own, primary, 1, state="Filled", filled=1)
        executed(own, primary, 1)
        assert not a.net() and len(a.fills) == 2
        permit(a, mode="HALTED", paused=True, all_stopped=True)
        with (
            sender(other_resources, action="resume", previous=None, paper=False),
            live(right, other_resources, resume=True) as (d, split, venue, _),
        ):
            assert d.mode == "HALTED" and not d.all_stopped and not d.quotes
            assert (
                d.fills.keys() == {"fill-27-1"}
                and len(d.fees) == 1
                and d.net() == {"XYZ": 1}
            )
            assert d.amounts("alpha", "XYZ") == (1, 1)
            executed(split, other, 1)
            original(split, stop, 1, state="PreSubmitted", filled=0)
            assert d.reconcile(
                snapshot(
                    account=right.scope.account,
                    cash="9899.9",
                    cash_unit="0.0001",
                    positions={"XYZ": 1},
                    open_tickets=["9:28"],
                )
            )
            d.flush()
            assert (
                d.mode == "HALTED" and len(d.writes) == 2 and not split.market.requests
            )
            assert a.all_stopped and own.market.requests and not a.net()
            assert len(a.writes) == 2 and len(a.fills) == 2 and not a.fees
            assert split.traffic()[0]["transactions"] == 0
            with (
                pytest.raises(OSError),
                sender(primary_resources, action="resume", previous=None, paper=False),
            ):
                pytest.fail("右侧重启释放了左侧发送权")


def test_wires_and_budget(pair):
    """相同请求号可以出现在不同连接，交易只用原账户及它的订单序号。"""
    a, b, orders, market = pair
    b._subscribe()
    b._schedule(1, a)
    assert market.recv(4096)
    market.setblocking(False)
    with pytest.raises(BlockingIOError):
        market.recv(1)
    assert not (b.link.directory / "market-subscription-quota.json").exists()
    assert json.loads(
        (b.feed.directory / "market-subscription-quota.json").read_bytes()
    )["allocations"] == {"8": 2}
    a.receive(top())
    assert not ask(a)
    frame = read(orders)
    assert frame.order.account == b.link.account and frame.orderId == 27
    trade, feed = b.traffic()
    assert trade["requests"] == {"PLACE_ORDER": 1} and trade["transactions"] == 1
    assert feed["market_only"] and feed["account_requests"] == feed["transactions"] == 0
    assert feed["requests"] == {"REQ_MARKET_DATA_TYPE": 1, "REQ_MKT_DATA": 2}
    with pytest.raises(BlockingIOError):
        market.recv(1)


@pytest.mark.parametrize("reason", ["unrelated_order", "closed", "identity"])
def test_market_failure_isolated(pair, reason):
    """行情来源失联或收到其他账户数据只能停单，不能把来源原票、持仓和余额混入交易账本。"""
    a, b, orders, market = pair
    b._subscribe()
    b._schedule(1, a)
    assert market.recv(4096)
    feed = b.feed.receipts
    who = b.link.account
    if reason == "unrelated_order":
        feed.openOrder(27, None, None, None)
    elif reason == "closed":
        feed.connectionClosed()
    else:
        feed.managedAccounts("DU_OTHER")
    b._drain(a)
    assert b.feed_failed and a.mode == "HALTED" and not a.quotes
    assert not b.feed.api.isConnected() and not b.market.requests
    assert not json.loads(
        (b.feed.directory / "market-subscription-quota.json").read_bytes()
    )["allocations"]
    assert a.connected and b.inputs() == [b.link.rx]
    assert b.link.account == who and not a.unsettled and not a.fills and not a.orders
    assert b.link.number == 27 and not b.link.receipts.loss
    orders.setblocking(False)
    with pytest.raises(BlockingIOError):
        orders.recv(1)


@pytest.mark.parametrize("restored", [1101, 1102])
@pytest.mark.parametrize("lost", [1100, 2110])
def test_market_service_resume(pair, lost, restored):
    """网关本机套接字仍在。上游恢复保留或丢失行情时分别核实原编号与新订阅。"""
    a, b, orders, market = pair
    b._subscribe()
    b._schedule(1, a)
    assert market.recv(4096)
    feed = b.feed.receipts
    old = dict(b.market.requests)
    first = next(iter(old))
    feed.marketDataType(first, 1)
    feed.tickPrice(first, 1, 98, None)
    feed.tickSize(first, 0, 3)
    feed.tickPrice(first, 2, 100, None)
    feed.tickSize(first, 3, 5)
    b._drain(a)
    assert len(old) == 2 and a.quotes
    feed.error(-1, 0, lost, "lost", "")
    b._drain(a)
    assert a.mode == "HALTED" and a.connected and not a.quotes
    assert b.feed.api.isConnected() and not b.feed_failed
    b._schedule(44, a)
    assert b.market.requests == old
    feed.marketDataType(first, 1)
    feed.tickPrice(first, 1, 98, None)
    feed.tickSize(first, 0, 3)
    b._drain(a)
    feed.error(-1, 0, restored, "restored", "")
    b._drain(a)
    assert not a.quotes and a.mode == "HALTED" and not a.writes
    b._schedule(45, a)
    if restored == 1101:
        assert len(b.market.requests) == 2 and set(old).isdisjoint(b.market.requests)
        assert market.recv(4096)
    else:
        assert b.market.requests == old
        market.setblocking(False)
        with pytest.raises(BlockingIOError):
            market.recv(1)
    new = next(iter(b.market.requests))
    feed.marketDataType(new, 1)
    feed.tickPrice(new, 2, 100, None)
    feed.tickSize(new, 3, 5)
    b._drain(a)
    assert not a.quotes
    feed.tickPrice(new, 1, 99, None)
    feed.tickSize(new, 0, 6)
    b._drain(a)
    assert len(a.quotes) == 1 and a.mode == "HALTED" and not a.writes
    assert next(iter(a.quotes.values())).bid == 99
    orders.setblocking(False)
    with pytest.raises(BlockingIOError):
        orders.recv(1)


def test_account_service_resume(pair):
    """交易端恢复先核原票与持仓，期间保留行情来源，核平后停单继续有效。"""
    a, b, _, market = pair
    b._subscribe()
    b._schedule(time.monotonic(), a)
    assert market.recv(4096)
    prior = dict(b.market.requests)
    stream = b.link.receipts
    service = SimpleNamespace(a=a)
    stream.error(-1, 0, 1100, "lost", "")
    b.pump(service)
    assert not a.connected and a.mode == "HALTED" and b.feed.api.isConnected()
    assert not b.query
    stream.error(-1, 0, 1102, "restored", "")
    b.pump(service)
    q = b.query
    assert q and q.complete and not a.connected and b.market.requests == prior
    who = b.link.account
    stream.updateAccountValue("AccountReady", "true", "", who)
    stream.updateAccountValue("NetLiquidation", "10000", "USD", who)
    stream.accountUpdateMulti(q.cash_id, who, "", "CashBalance", "10000", "USD")
    stream.accountDownloadEnd(who)
    stream.accountUpdateMultiEnd(q.cash_id)
    stream.positionEnd()
    stream.openOrderEnd()
    stream.execDetailsEnd(q.fill_id)
    b.pump(service)
    assert not a.connected and b.query is q
    stream.completedOrdersEnd()
    b.pump(service)
    assert (
        a.connected
        and a.trusted
        and a.mode == "HALTED"
        and not b.query
        and not a.writes
    )


def test_source_order_id_collision(pair):
    """即使行情连接返回与交易委托同号的错误，也不能把交易委托改判为拒绝。"""
    a, b, orders, market = pair
    assert not ask(a)
    frame = read(orders)
    b.feed.receipts.error(frame.orderId, 0, 201, "unrelated", "")
    b._drain(a)
    assert a.mode == "HALTED" and b.feed_failed
    assert list(a.unsettled) == [frame.order.orderRef]
    assert a.orders[frame.order.orderRef].pending
    assert not a.fills


@pytest.mark.parametrize("change", ["source", "account"])
def test_source_change_before_send(pair, change):
    """写出前最后检查来自独立行情连接的失效回调。"""
    a, b, orders, market = pair
    b.market.subscribe(("quote", "XYZ"), 102, 1)
    if change == "source":
        a.before_write = lambda: b.feed.receipts.marketDataType(102, 3)
    else:
        a.before_write = lambda: b.link.receipts.managedAccounts("DU_OTHER")
    assert not ask(a)
    assert not a.writes and not a.unsettled
    orders.setblocking(False)
    with pytest.raises(BlockingIOError):
        orders.recv(1)


def test_inquiry_shares_window_with_orders(pair):
    """旧订阅撤回和新查询要完整容纳。等候时保留旧监听，读写各计一次。"""
    from qrs.execution.ibkr import Inquiry

    _, b, trade, _ = pair
    b.account_lock = True
    b.live = current = Inquiry(b.link, completed=True)
    b.link.pacing.extend([time.monotonic()] * 37)
    assert not b._start()
    assert b.live is current and b.query is None
    trade.setblocking(False)
    with pytest.raises(BlockingIOError):
        trade.recv(1)
    b.link.pacing.pop()
    assert b._start()
    assert b.live is None and b.query.complete
    assert len(b.link.pacing) == 45 and not b.feed.pacing
    assert trade.recv(4096)
    b.query.end()
    assert len(b.link.pacing) == 48


@pytest.mark.parametrize("other", [True, False])
def test_order_pacing_at_final_gate(pair, other):
    """行情拥塞不扣对侧额度。最后写出前本连接额度用尽时不得误记委托已发。"""
    a, b, trade, _ = pair
    link = b.feed if other else b.link

    def congest():
        """模拟写前记录提交后同连接已有其他请求。"""
        link.pacing.extend([time.monotonic()] * 45)

    a.before_write = congest
    assert not ask(a)
    if other:
        assert read(trade).orderId == 27
        assert len(b.link.pacing) == 1 and len(a.writes) == 1
    else:
        assert not a.writes and not a.unsettled
        trade.setblocking(False)
        with pytest.raises(BlockingIOError):
            trade.recv(1)


@pytest.mark.parametrize("changing", [False, True])
def test_contract_bursts(pair, monkeypatch, changing):
    """快速合约回报不得提前释放同一秒的额度，换版等待期间仍要处理账户事件。"""
    from qrs.execution.ibkr import Contracts

    a, b, _, _ = pair
    symbols = {f"S{i}": i + 100 for i in range(50)}
    b.plan = b.plan.model_copy(
        update={"gateway": b.g.model_copy(update={"contracts": symbols})}
    )
    clock = [100.0]
    seen = []

    def pause(delay):
        """只允许启动同步过程中等待，合约查询的响应立即交付。"""
        assert not changing and 0 < delay <= 1.02
        clock[0] += delay

    def reply(key, contract):
        """发出真实格式的合同和结束标记。"""
        seen.append((clock[0], contract.symbol))
        contract.primaryExchange = "NYSE"
        detail = SimpleNamespace(
            contract=contract,
            minTick=0.01,
            orderTypes="LMT,DAY,GTC,STP",
            timeZoneId="US/Eastern",
            liquidHours="day",
        )
        b.link.receipts.contractDetails(key, detail)
        b.link.receipts.contractDetailsEnd(key)

    monkeypatch.setattr(
        "qrs.execution.ibkr.time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=pause),
    )
    monkeypatch.setattr(b.api, "reqContractDetails", reply)
    if changing:
        b.checking = {b.link: Contracts(b.plan), b.feed: Contracts(b.plan)}
        b.change_deadline = 120
        monkeypatch.setattr(b.feed.api, "reqContractDetails", lambda *args: None)
        for _ in range(3):
            assert not b.change_ready()
            b._drain(a)
        assert len(seen) == 30
        clock[0] += 1.02
        assert not b.change_ready()
        b._drain(a)
        check = b.checking[b.link]
    else:
        check = b._contracts(b.link)
    assert set(check.found) == set(symbols) and len(seen) == 50
    assert max(sum(t <= u < t + 1 for u, _ in seen) for t, _ in seen) <= (
        30 if changing else 32
    )


@pytest.mark.parametrize("case", ["ok", "primary", "tick", "refused", "abandon"])
def test_change_checks_both_sessions(pair, monkeypatch, case):
    """原地换版期间，两端可用相同请求号。合约身份和步长必须分别核实。"""
    a, b, _, _ = pair
    b.opens, b.closes = b.hours(b.s)
    plans = {b.link: {}, b.feed: {}}
    for link, requests in plans.items():
        monkeypatch.setattr(
            link.api,
            "reqContractDetails",
            lambda k, c, book=requests: book.update({k: c}),
        )
    b.begin_change(b.plan, T)
    assert not b.change_ready()
    assert plans[b.link].keys() == plans[b.feed].keys() and len(plans[b.feed]) == 2
    for link, requests in plans.items():
        if link is b.feed:
            if case == "abandon":
                b.abandon_change()
            else:
                assert not b.change_ready()
        for k, c in requests.items():
            if case == "refused" and link is b.feed:
                link.receipts.error(k, 0, 200, "contract refused", "")
                continue
            c.primaryExchange = (
                "NYSE" if case != "primary" or link is b.link else "ARCA"
            )
            detail = SimpleNamespace(
                contract=c,
                minTick=0.001 if case == "tick" and link is b.feed else 0.01,
                orderTypes="LMT,DAY,GTC,STP",
                timeZoneId="US/Eastern",
                liquidHours="day",
            )
            link.receipts.contractDetails(k, detail)
            link.receipts.contractDetailsEnd(k)
        b._drain(a)
    if case == "ok":
        assert b.change_ready()
        assert set(b.apply_change(b.plan, T)) == {"XYZ", "ABC"}
    elif case == "abandon":
        assert not b.abandoned
    else:
        with pytest.raises(Denied, match="合约"):
            b.change_ready()
        b.abandon_change()
    assert not b.checking and not b.feed_failed and a.trusted


@pytest.mark.parametrize("left", [0, 1, 10, 20, 30])
def test_reconnect_window(pair, monkeypatch, left):
    """优先保留 20 路报价，并按原顺序使用剩余的每个连续线名额。首批释放后再恢复余量。"""
    from qrs.execution.market import reserve

    a, b, _, _ = pair
    symbols = {"XYZ": 410, "ABC": 411, **{f"S{i}": 600 + i for i in range(40)}}
    bars = tuple(symbols)[2:]
    b.g = b.g.model_copy(
        update=dict(contracts=symbols, lines=60, bars=bars, priority=("XYZ", "ABC"))
    )
    b.market.configure(b.g, 10)
    b.market_active = True
    b.symbols = symbols
    quota = b.feed.directory / "market-subscription-quota.json"
    now = [699.0]
    sent = []
    monkeypatch.setattr(
        "qrs.execution.ibkr.time",
        SimpleNamespace(
            monotonic=lambda: now[0], monotonic_ns=lambda: int(now[0] * 1e9)
        ),
    )
    monkeypatch.setattr("qrs.execution.market.time", lambda: now[0])
    for method, kind in [("reqRealTimeBars", "bar"), ("reqMktData", "quote")]:
        monkeypatch.setattr(
            b.feed.api,
            method,
            lambda k, c, *args, kind=kind: sent.append((kind, c, now[0])),
        )
    # 第一批40路，可能在此前有20路补订。线路释放，窗口内新请求仍然计数。
    old = 60 - left
    reserve(b.feed.directory, b.g, min(old, 40), min(old, 40), now=100.0)
    if old > 40:
        reserve(b.feed.directory, b.g, old - 40, old - 40, now=100.1)
    reserve(b.feed.directory, b.g, 0, now=101.0)
    b.feed.pacing = [698.8] * 15
    for tick, wanted in [
        (699.0, min(1, left)),
        (700.2, left),
        (701.6, min(40, 36 + left)),
        (702.8, 40),
    ]:
        now[0] = tick
        b._schedule(tick, a)
        issued = [c for k, c, _ in sent if k == "bar"]
        quotes = [c for k, c, _ in sent if k == "quote"]
        assert len(quotes) == len(set(quotes)) == 20 and quotes[:2] == [410, 411]
        assert issued == [symbols[k] for k in bars[:wanted]]
        saved = json.loads(quota.read_bytes())
        assert saved["allocations"] == {"8": len(issued) + len(quotes)}
        assert len(saved["requests"]) <= 60
        assert sum(t == tick for _, _, t in sent) <= 36
        assert a.mode == "ACTIVE" and not b.releasing
    assert len({(k, c) for k, c, _ in sent}) == 60
    assert any(
        s["kind"] == "capacity" and s["reason"] == "bar_pacing" for s in b.data_events
    )
