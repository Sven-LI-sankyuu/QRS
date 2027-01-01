"""公开传输反例。仅用本机套接字替代加密端点，不在测试中接触外部凭据或账户。"""

import json
import socket
from datetime import UTC, datetime, timedelta
from queue import Queue
from types import SimpleNamespace

import pytest

from qrs.data.transport.transport_policy import ProviderSession, ProviderTransportPolicy
from qrs.execution import alpaca
from qrs.execution.account import Denied

T = datetime(2025, 1, 6, 15, tzinfo=UTC)


@pytest.fixture
def endpoint(monkeypatch):
    """调用实际 HTTP 请求组包和连接写出，用本机对端逐字节核对。"""

    def factory(name, settings):
        """仅提供纸面域名策略，不读取在用工作区。"""
        return ProviderSession(
            name,
            settings,
            ProviderTransportPolicy(allowed_domains=("paper-api.alpaca.markets",)),
        )

    monkeypatch.setattr(alpaca, "build_http_session", factory)
    sender = SimpleNamespace(boundary=None)
    h = alpaca.session(
        None, {"ALPACA_API_KEY": "public", "ALPACA_API_SECRET": "sample"}, writer=sender
    )
    pool = h.get_adapter(alpaca.TRADING).poolmanager.connection_from_url(alpaca.TRADING)
    conn = pool._new_conn()
    tx, rx = socket.socketpair()
    conn.sock = tx
    conn.is_verified = True
    rx.setblocking(False)
    try:
        yield sender, conn, rx
    finally:
        tx.close()
        rx.close()
        h.close()


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize("allowed", [False, True])
def test_last_byte_and_veto(endpoint, method, allowed):
    """头与体一起送达。在最终拦截之后，否决时对端连半张报文也收不到。"""
    sender, conn, peer = endpoint
    body = b'{"qty":"1"}' if method == "POST" else None
    sequence = []

    def gate():
        """确认权限核验前对端零字节。"""
        with pytest.raises(BlockingIOError):
            peer.recv(8192)
        sequence.append("gate")
        if not allowed:
            raise Denied("all_stopped")

    def wire():
        """写出证据出现时，对端已拿到完整的同一请求。"""
        request = peer.recv(8192)
        head, content = request.split(b"\r\n\r\n")
        assert head.startswith(method.encode() + b" /v2/orders ")
        assert content == (body or b"")
        sequence.append("wire")

    sender.boundary = alpaca.Wire(method, body, gate, wire)
    if allowed:
        conn.request(method, "/v2/orders", body=body)
        assert sequence == ["gate", "wire"]
    else:
        with pytest.raises(alpaca.Veto, match="all_stopped"):
            conn.request(method, "/v2/orders", body=body)
        assert sequence == ["gate"]
    with pytest.raises(BlockingIOError):
        peer.recv(8192)


def test_first_terminal_and_late_activity():
    """订单终态没有逐笔 ID，后续活动须依原票登记。"""
    row = dict(
        type="limit",
        time_in_force="day",
        extended_hours=True,
        status="filled",
        updated_at=T,
        qty="1",
        filled_qty="1",
        id="external",
        symbol="XYZ",
        client_order_id="ref",
        side="buy",
        limit_price="99.02",
    )
    r = alpaca.report(row, "ref")
    assert r.state == "filled" and r.filled == 1
    item = dict(
        activity_type="FILL",
        transaction_time=T,
        price="99.01",
        qty="1",
        id="real",
        order_id="external",
        side="buy",
        symbol="XYZ",
    )
    f = alpaca.execution(item, r)
    assert f.ref == "ref" and f.entry_id == "real" and f.price < r.price
    with pytest.raises(ValueError):
        alpaca.report(dict(row, extended_hours=False))
    with pytest.raises(ValueError):
        alpaca.execution(dict(item, qty="1.5"), r)


def test_fresh_pair_not_reused():
    """每轮双边及双方数量都独立核实。"""
    raw = {"XYZ": dict(t=T, bp=10, ap=11, bs=3, **{"as": 1})}
    good, why = alpaca.quotes(raw, ["XYZ", "ABC"], T, 10)
    assert good["XYZ"].ask == 11 and why == {"ABC": "missing"}
    for delta in (10.001, -0.01):
        assert alpaca.quotes(raw, ["XYZ"], T + timedelta(seconds=delta), 10) == (
            {},
            {"XYZ": "stale_or_future"},
        )
    raw["XYZ"]["bs"] = 0
    assert alpaca.quotes(raw, ["XYZ"], T, 10) == ({}, {"XYZ": "invalid"})


def test_aggregated_fees():
    """汇总收费可跨交易日入账，订单费或冲销必须另外核实，禁止重复扣费。"""
    from decimal import Decimal

    row = dict(
        id="a",
        activity_type="FEE",
        activity_sub_type="REG",
        date="2025-01-03",
        status="executed",
        currency="USD",
        created_at=T.isoformat(),
        net_amount="-0.01",
    )
    x = object.__new__(alpaca.Alpaca)
    rows = [row]

    def get(path, **params):
        """只按活动类型拉取，昨日费用也在同一核验范围。"""
        assert path == "/account/activities/FEE" and params == dict(
            direction="desc", page_size=100
        )
        return 1, T, rows

    x.get = get
    fees, originals = x.account_fees()
    assert (
        set(fees) == {"a"} and fees["a"].amount == Decimal(".01") and originals == [row]
    )
    assert fees["a"].business_day.isoformat() == "2025-01-03" and fees["a"].at == T
    for patch in (
        dict(id="a"),
        dict(activity_type="FILL"),
        dict(order_id="X"),
        dict(status="pending"),
        dict(currency="EUR"),
        dict(net_amount="0.05"),
    ):
        rows = [row, row | dict(id="b") | patch]
        with pytest.raises(ValueError):
            x.account_fees()


def test_overnight_ledger_does_not_start_over():
    """美东夜盘两侧的成交属于同一交易日。丢库及交易日中换版不能清掉累计成交。"""
    from .test_account import ask, event, fill, opened, snapshot, status

    a = opened(protection="none", protect_seconds=None)
    x = object.__new__(alpaca.Alpaca)
    x.proof = {}
    x.stream = SimpleNamespace(start=lambda: None, proof=dict(quotes=["XYZ"]))
    x.s = a.scope
    assert not ask(a, qty=1)
    (buy,) = a.transport.sent
    f = fill(buy, at=T.replace(hour=3))
    event(a, status(buy, "filled", 1), f)
    assert a.budget()["spent"] == 100
    row = dict(
        activity_type="FILL",
        transaction_time=f.at.isoformat(),
        price=str(f.price),
        qty="1",
        id=f.entry_id,
        order_id=f.ticket,
        side="buy",
        symbol=f.symbol,
    )

    def activity(route, **params):
        """同时返回上日结尾、目标日成交和后一个交易日的首笔。"""
        assert (
            route == "/account/activities/FILL"
            and params["after"] == "2025-01-06T00:59:59.999999+00:00"
        )
        return (
            111,
            T,
            [
                dict(row, id="early", transaction_time=T.replace(hour=0).isoformat()),
                row,
                dict(
                    row,
                    id="future",
                    transaction_time=(T + timedelta(days=1)).isoformat(),
                ),
            ],
        )

    x.get = activity
    assert x.day_fills() == {f.entry_id: row}
    x.snapshot = lambda: (111, snapshot(positions={"XYZ": 1}, cash=9900), {"open": []})
    assert not x.refresh(a)[1]
    with pytest.raises(Denied, match="当日逐笔"):
        x.refresh(opened())
    row["price"] = "98"
    with pytest.raises(Denied, match="当日逐笔"):
        x.refresh(a)
    row["price"] = "100"
    x.get = lambda *args, **kwargs: (111, T, [row, row])
    with pytest.raises(ValueError, match="重复"):
        x.refresh(a)


def test_repeated_absence_keeps_reservation(monkeypatch):
    """查无原单与被拒分开处理，三次缺失转停单，保留原始引用和资金。"""
    from qrs.execution.service import Service

    from .test_account import ask, opened

    a = opened()
    assert not ask(a)
    x = object.__new__(alpaca.Alpaca)
    x.missing = 0
    x.batch = []
    service = object.__new__(Service)
    service.a = a
    service.broker = x
    monkeypatch.setattr(alpaca.time, "monotonic", lambda: 123.0)
    for i, delay in enumerate([1, 2, 4, 8, 16, 32, 60, 60], 1):
        result = [(i, [], dict(ref="buy1", missing=True, at=T))]
        x._complete(service, "lookup", None, result)
        assert x.next_read == 123.0 + delay
        assert a.unsettled == {"buy1"} and len(a.transport.sent) == 1
        assert a.budget()["reserved"] == 201
        assert a.mode == ("ACTIVE" if i < 3 else "HALTED")


def test_market_checks_free_connection():
    """只在无原单时借用交易会话查余额，核实完毕前拒绝新委托。"""
    from .test_account import ask, opened

    x = object.__new__(alpaca.Alpaca)
    x.readonly = False
    x.job = x.available = None
    a = opened()
    x.s = a.scope
    x.latest = (a.snapshot, a.cash)
    reads = []
    x.permissions = lambda: {"permitted": True}
    x.writer = SimpleNamespace(reserve_next=lambda s: (0, s))
    x.snapshot = lambda *, warm: reads.append(warm)
    x.stream = SimpleNamespace(socket=object(), failure=None, sample=lambda: None)
    x._start = lambda kind, args, fn, *params: fn(*params)
    service = SimpleNamespace(a=a)
    row = SimpleNamespace(event_id="sample")
    x.sample(service, row, 3)
    assert x.latest is None and reads == [True]
    assert not ask(a)
    with pytest.raises(Denied, match="本轮模拟账户回读"):
        x.write(a.transport.sent[0], None, None)
    x.sample(service, row, 4)
    assert reads == [True]


@pytest.mark.parametrize("condition", ["ready", "missing", "empty", "stale", "future"])
def test_quote_waits_only_for_unavailable_sides(monkeypatch, condition):
    """同连接本轮核账完成时，齐备报价立即返回，缺边或超期仍由新回调唤醒。"""
    s = SimpleNamespace(symbols=("X", "Y"), max_age=10)
    stream = alpaca.StockQuotes(
        "overnight", s, {"ALPACA_API_KEY": "key", "ALPACA_API_SECRET": "secret"}
    )
    stream.proof = dict(connection=1)
    at = datetime.now(UTC)
    left = dict(S="X", T="q", t=at.isoformat(), bp=100, ap=101, bs=1, **{"as": 1})
    right = dict(left, S="Y")
    stream._update([left], 41)
    if condition != "missing":
        offered = right.copy()
        if condition == "empty":
            offered["bs"] = 0
        if condition in {"stale", "future"}:
            offered["t"] = (
                at + timedelta(seconds=20 if condition == "future" else -20)
            ).isoformat()
        stream._update([offered], 42)
    paused = []

    def wait(left_to_wait):
        """入队后由条件变量直接唤醒。未来时刻的迟到冲突留到超时处理。"""
        assert condition != "ready" and 0 < left_to_wait <= 3 and not paused
        paused.append(alpaca.time.monotonic_ns())
        stream._update([right], paused[0])

    monkeypatch.setattr(stream.changed, "wait", wait)
    ns, valid, obs = stream.sample(wait=0 if condition == "future" else 3)
    if condition == "future":
        assert obs["timed_out"] and obs["reasons"] == {"Y": "stale_or_future"}
        assert set(valid) == {"X"} and not paused
        return
    assert bool(paused) == (condition != "ready")
    assert set(valid) == {"X", "Y"} and not obs["timed_out"]
    assert ns == (42 if condition == "ready" else paused[0])
    assert obs["received"] == {"X": 41, "Y": ns}


def test_quote_stream_boundaries(monkeypatch):
    """同包双标的、旧包、缺边、断流、错误订阅、重连逐一验收。"""
    scope = SimpleNamespace(symbols=("X", "Y"), max_age=10)
    stream = alpaca.StockQuotes(
        "overnight", scope, {"ALPACA_API_KEY": "key", "ALPACA_API_SECRET": "secret"}
    )
    messages = Queue()
    registered = dict(T="subscription", quotes=["Y", "X"])
    now = datetime.now(UTC)
    quote = dict(S="X", T="q", t=now.isoformat(), bp=100, ap=101, bs=5, **{"as": 10})

    class Link:
        """只放行指定连接请求，读端由测试线程阻塞或断开。"""

        def send(self, msg):
            """仅允许报价订阅。"""
            assert json.loads(msg) == dict(action="subscribe", quotes=["X", "Y"])

        def recv(self, timeout=None):
            """检查旧连接不会在重订阅后送达遗留消息。"""
            row = messages.get(timeout=timeout or 5)
            if row is None:
                raise ConnectionError("external")
            return json.dumps(row)

        def close(self):
            """只唤醒尚未退出的接收线程。"""
            if stream.thread and stream.thread.is_alive() and not stream.failure:
                messages.put(None)

    def connect(feed, key, secret, *, direct):
        """核对实际选用的行情通道和环境。"""
        assert (feed, key, secret, direct) == ("overnight", "key", "secret", True)
        return Link()

    monkeypatch.setattr(alpaca, "open_stock_stream", connect)
    messages.put([registered, quote, dict(quote, S="Y")])
    try:
        stream.start()
        ns, valid, obs = stream.sample(wait=0)
        assert set(valid) == {"X", "Y"} and obs["received"] == {"X": ns, "Y": ns}
        stream._update(
            [dict(quote, t=(now - timedelta(seconds=1)).isoformat(), bp=99)], ns + 1
        )
        assert stream.sample(wait=0)[0] == ns
        stream._update([dict(quote, bs=0)], ns + 2)
        assert stream.sample(wait=0)[2]["reasons"] == {"X": "invalid"}
        messages.put(None)
        with pytest.raises(ConnectionError, match="external"):
            stream.sample()
        messages.put([dict(registered, quotes=["X"])])
        with pytest.raises(PermissionError, match="订阅"):
            stream.start()
        assert not stream.rows and stream.socket is None
        messages.put([registered, quote])
        stream.start()
        ns2, valid, obs = stream.sample(wait=0)
        assert ns2 > ns and set(valid) == {"X"} and obs["reasons"] == {"Y": "missing"}
        assert obs["subscription"]["connection"] == 2
    finally:
        stream.close()


def test_single_reservation_shared_limit(tmp_path, monkeypatch):
    """两会话模拟三个时钟边界。预留只消费一次，过期和其他进程不会复用许可。"""
    from qrs.data.transport import transport_policy

    now = [100.0]
    pid = [131]

    def sleep(delay):
        """只推进本项测试时间。"""
        assert delay > 0
        now[0] += delay

    monkeypatch.setattr(
        transport_policy, "time", SimpleNamespace(time=lambda: now[0], sleep=sleep)
    )
    monkeypatch.setattr(transport_policy, "os", SimpleNamespace(getpid=lambda: pid[0]))
    policy = ProviderTransportPolicy(
        allowed_domains=("paper-api.alpaca.markets",), rate_limit_per_minute=60
    )
    settings = SimpleNamespace(runtime_root=tmp_path)
    with (
        ProviderSession("alpaca", settings, policy) as x,
        ProviderSession("alpaca", settings, policy) as y,
    ):
        x._take_token()
        assert not x.used_reservation
        assert x.reserve_next(1.25) == (101, 102.25)
        now[0] = 102.2
        x._take_token()
        assert x.used_reservation and now[0] == 102.2
        y._take_token()
        assert not y.used_reservation and now[0] == 103.25
        x._take_token()
        assert not x.used_reservation and now[0] == 104.25
        assert x.reserve_next(1) == (105.25, 106.25)
        now[0] = 106.25
        x._take_token()
        assert now[0] == 107.25 and not x.used_reservation
        assert x.reserve_next(1) == (108.25, 109.25)
        pid[0] += 1
        x._take_token()
        assert now[0] == 110.25 and not x.used_reservation
        with pytest.raises(ValueError):
            x.reserve_next(3)


def test_denial_during_sample():
    """核账和行情到达前先暂停再开放，同一时点必须核实最新许可并重新取价。"""
    from .test_account import opened, permit, snapshot, top

    a = opened(protection="none", protect_seconds=None)
    x = object.__new__(alpaca.Alpaca)
    x.job = x.available = x.latest = None
    x.stream = SimpleNamespace(failure=None)
    jobs = []
    x._start = lambda kind, args, *rest: jobs.append(args)
    service = SimpleNamespace(a=a)
    row = SimpleNamespace(event_id="sample")
    assert x.sample(service, row, 100) is None
    old = jobs[-1]
    raw = dict(balance=dict(buying_power=10000))
    prices = (300, {"XYZ": top()}, dict(received=dict(XYZ=300)))
    result = (dict(day="first"), (200, snapshot(), raw), prices)
    permit(a, mode="HALTED", paused=True)
    permit(a, mode="ACTIVE", paused=False)
    x._complete(service, "market", old, result)
    assert not a.quotes and x.latest is None and not x.available
    assert not a.transport.sent and x.sample(service, row, 400) is None
    assert len(jobs) == 2 and jobs[-1]["epoch"] == a.epoch
    fresh = (600, {"XYZ": top()}, dict(received=dict(XYZ=600)))
    x._complete(
        service, "market", jobs[-1], (dict(day="second"), (500, snapshot(), raw), fresh)
    )
    assert a.quote_ns["XYZ"] == 600 and x.sample(service, row, 400) == 600
    assert x.latest == (a.snapshot, 10000)


@pytest.mark.parametrize("op", ["manual", "liquidate"])
@pytest.mark.parametrize(
    "case",
    ["cash", "matched", "denied", "stale", "position", "open", "disconnect", "timeout"],
)
def test_manual_exit_while_paused(op, case):
    """人工退出自行核对原仓和行情。资金差异只保留减仓权，原限制与否决继续生效。"""
    from qrs.execution.service import Service

    from .test_account import ask, event, fill, opened, permit, snapshot, status, top

    a = opened(protection="none", protect_seconds=None)
    assert not ask(a, qty=1)
    (buy,) = a.transport.sent
    event(a, status(buy, "filled", 1), fill(buy))
    permit(a, mode="HALTED", paused=True)
    a.quotes.clear()
    service = Service(None, SimpleNamespace(scope=a.scope), None)
    service.a = a
    x = service.broker = object.__new__(alpaca.Alpaca)
    x.stream = SimpleNamespace(failure=None)
    x.job = x.available = x.latest = None
    x.batch = []
    x.failures = 0
    jobs, answers, sent = [], [], []
    x._start = lambda kind, args, *rest: jobs.append((kind, args))
    service._reply = lambda conn, result: answers.append(result)
    a.transport.intercept = lambda: sent.append(x.latest)
    order = dict(
        client_order_id="flat",
        symbol="XYZ",
        quantity=1,
        side="sell",
        limit_price=99,
        effective_at=T,
        expires_at=T + timedelta(seconds=30),
    )
    sale = dict(owner="alpha", order=order)
    args = dict(
        expected=a.epoch,
        operator="desk",
        **(sale if op == "manual" else dict(sales=[sale])),
    )
    msg = dict(op=op, release=a.release, args=args)
    try:
        service._respond(None, msg)
        assert len(jobs) == 1 and not answers and service.status()["busy"]
        service._respond(None, msg)
        assert len(jobs) == 1 and not answers.pop()["ok"]
        if case == "denied":
            permit(a, all_stopped=True)
        if case == "disconnect":
            x.stream.failure = ConnectionError()
        at = T - timedelta(seconds=11) if case == "stale" else T
        prices = (300, {"XYZ": top(at)}, dict(received=dict(XYZ=300)))
        snap = snapshot(
            cash=9900 if case == "matched" else "9899.84",
            open_tickets=["unknown"] if case == "open" else [],
            positions={} if case == "position" else {"XYZ": 1},
        )
        result = ({}, (200, snap, dict(balance=dict(buying_power=9900))), prices)
        if case == "timeout":
            from concurrent.futures import Future

            future = Future()
            future.set_exception(TimeoutError())
            x.job = (*jobs.pop(), future)
            x.rx = SimpleNamespace(recv=lambda n: b"1")
            x.disconnected = None
            x.last_receipt = None
            x.pump(service)
        else:
            x._complete(service, *jobs.pop(), result)
        assert len(answers) == 1 and not service.status()["busy"] and x.latest is None
        assert a.mode == "HALTED" and a.paused and a.cash == 9900
        if case in {"cash", "matched"}:
            assert answers[0]["ok"] and sent == [
                (snap, 9900 if case == "matched" else None)
            ]
            assert a.trusted == (case == "matched")
            _, sell = a.transport.sent
            assert (
                sell.source == "manual"
                and sell.owner == "alpha"
                and sell.side == "sell"
            )
            assert ask(a, "extra", qty=1, manual=True) is not None
        else:
            assert not answers[0]["ok"] and not sent and a.transport.sent == [buy]
    finally:
        service.listener.close()


def test_terminal_then_restart_and_lookup(tmp_path):
    """活动首次为空，重启后二次查同票、重复投递、再查全日逐笔，金额和回报只进一次。"""
    from qrs.execution.account import Account
    from qrs.execution.journal import Journal
    from qrs.execution.service import Service

    from .test_account import ask, opened, permit, snapshot

    path = tmp_path / "account.journal"
    a = opened(path, protection="none", protect_seconds=None)
    assert not ask(a, qty=1)
    (c,) = a.transport.sent
    t = T.isoformat()
    row = dict(
        client_order_id=c.ref,
        id="external",
        type="limit",
        status="filled",
        time_in_force="day",
        extended_hours=True,
        qty="1",
        filled_qty="1",
        updated_at=t,
        symbol="XYZ",
        side="buy",
        limit_price="100",
    )
    entry = dict(
        activity_type="FILL",
        order_id="external",
        symbol="XYZ",
        side="buy",
        id="trade",
        transaction_time=t,
        qty="1",
        price="99.99",
    )
    x = object.__new__(alpaca.Alpaca)
    x.s = a.scope
    x.batch = []
    x.missing = 0
    x.proof = {}
    x.stream = SimpleNamespace(start=lambda: None, proof=dict(quotes=["XYZ"]))
    calls = []
    batches = iter([[], [entry], [entry]])

    def get(url, **kw):
        """第一轮用客户引用，后续查已取得的原票。"""
        calls.append(url)
        if url == "/orders:by_client_order_id":
            assert kw == dict(absent=True, client_order_id=c.ref)
        elif url == "/account/activities/FILL":
            return 202, T, next(batches)
        else:
            assert url == "/orders/external"
        return 201, T, row

    x.get = get
    x.snapshot = lambda: (
        303,
        snapshot(cash="9900.01", positions={"XYZ": 1}),
        dict(open=[]),
    )
    service = object.__new__(Service)
    service.a = a
    service.broker = x
    permit(a, mode="HALTED")
    x._complete(service, "lookup", None, x.lookup(c.ref, None, 0, T))
    assert a.orders[c.ref].terminal and a.unsettled == {c.ref}
    assert not a.net() and a.budget()["reserved"] == 101 and not a.fills
    a.store.close()
    b = Account(Journal(path), a.clock, a.transport)
    try:
        service.a = b
        b.prepare(a.scope, "r1")
        ns, facts, snap = x.refresh(b)
        service.ingest(ns, facts + facts, snap)
        assert calls == [
            "/orders:by_client_order_id",
            "/account/activities/FILL",
            "/orders/external",
            "/account/activities/FILL",
            "/account/activities/FILL",
        ]
        assert b.mode == "HALTED" and b.trusted and not b.unsettled
        assert b.net() == {"XYZ": 1} and b.cash == snap.cash
        assert str(b.budget()["spent"]) == "99.99" and b.budget()["fee_hold"] == 1
        assert len(b.feedback["alpha"].items) == 2 and list(b.fills) == ["trade"]
        assert b.transport.sent == [c]
    finally:
        b.store.close()


@pytest.mark.parametrize("code", [401, 403, 429])
def test_write_access_failure(code):
    """限流与失去访问资格时保留原引用继续追查，核平不会自动打开权限。"""
    from .test_account import ask, event, opened, snapshot, status

    a = opened(protection="none", protect_seconds=None)
    assert not ask(a, qty=1)
    (c,) = a.transport.sent
    x = object.__new__(alpaca.Alpaca)
    x.job = x.latest = None
    x.next_read = 0
    x.stream = SimpleNamespace(failure=None)
    x.last_receipt = dict(action=c.action, status=code, ns=100)
    jobs = []
    x._start = lambda kind, args, fn, ref, *rest: jobs.append((kind, ref))
    x.pump(SimpleNamespace(a=a))
    assert a.mode == "HALTED" and not a.trusted and a.unsettled == {c.ref}
    assert jobs == [("lookup", c.ref)] and a.budget()["reserved"] == 101
    event(a, status(c, "canceled"))
    assert a.reconcile(snapshot()) and not a.unsettled and a.mode == "HALTED"
    assert ask(a, ref="again", qty=1) and a.transport.sent == [c]


def test_sample_failed_or_disconnected():
    """价格已到齐但发布前断线，本轮按缺报消费。连续只读故障达到上限后保持停单。"""
    from .test_account import opened, snapshot, top

    a = opened(protection="none", protect_seconds=None)
    x = object.__new__(alpaca.Alpaca)
    x.job = x.available = x.latest = None
    x.stream = SimpleNamespace(failure=ConnectionError())
    x.failures = 0
    service = SimpleNamespace(a=a)
    row = SimpleNamespace(event_id="sample")
    args = dict(key=row.event_id, epoch=a.epoch, demand=100, attempts=0)
    prices = (300, {"XYZ": top()}, dict(received=dict(XYZ=300)))
    raw = dict(balance=dict(buying_power=10000))
    x._complete(service, "market", args, ({}, (200, snapshot(), raw), prices))
    assert x.sample(service, row, 100) == 300
    assert not a.quotes and x.latest is None and a.mode == "ACTIVE"
    for i in range(3):
        x._failure(a, "market", args, TimeoutError())
        assert a.mode == ("ACTIVE" if i < 2 else "HALTED")
        assert not a.quotes and x.latest is None and not a.transport.sent
    assert a.reconcile(snapshot()) and a.mode == "HALTED"


@pytest.mark.parametrize(
    "next_read",
    ["clear", "still_open", "timeout", "halt", "other", "newer", "cash", "qty", "ref"],
)
def test_older_open_list_after_firm_cancel(next_read):
    """原票确认撤单后，整户列表仍显示更新较早的同一张新单。仅该次序允许再查一轮。"""
    from qrs.execution.service import Service

    from .test_account import ask, event, opened, snapshot, status

    a = opened(protection="none", protect_seconds=None)
    assert not ask(a, qty=1)
    (c,) = a.transport.sent
    r = status(c)
    event(a, r)
    x = object.__new__(alpaca.Alpaca)
    x.failures = x.missing = 0
    x.latest = None
    x.batch = []
    service = object.__new__(Service)
    service.a = a
    service.broker = x
    jobs = []
    x._start = lambda kind, arg, fn, *rest: jobs.append((kind, arg))
    final = T + timedelta(seconds=32)
    x._complete(
        service,
        "lookup",
        None,
        [
            (
                200,
                [(status(c, "canceled", at=final), {})],
                dict(ref=c.ref, status="canceled", at=final),
            )
        ],
    )
    assert not a.unsettled and not a.net()
    row = dict(
        id=r.ticket,
        client_order_id=c.ref,
        extended_hours=True,
        type="limit",
        time_in_force="day",
        status="new",
        symbol=r.symbol,
        side="buy",
        qty="1",
        limit_price=str(r.price),
        filled_qty="0",
        updated_at=T,
    )
    if next_read == "other":
        row["id"] = "unassigned"
    if next_read == "newer":
        row["updated_at"] = final
    if next_read == "qty":
        row["qty"] = "2"
    if next_read == "ref":
        row["client_order_id"] = "unknown"
    stale = (
        301,
        snapshot(
            open_tickets=(row["id"],),
            cash=9980 if next_read == "cash" else 10000,
            at=final + timedelta(seconds=1),
        ),
        {"open": [row]},
    )
    x._complete(service, *jobs.pop(), stale)
    assert not a.trusted and x.latest is None
    if next_read in {"other", "newer", "cash", "qty", "ref"}:
        assert not jobs and a.mode == "HALTED"
        return
    assert a.mode == "ACTIVE" and len(jobs) == 1
    if next_read == "halt":
        a.control(
            reason="人工限制",
            operator="human",
            expected=a.epoch,
            mode="HALTED",
            all_stopped=True,
        )
    if next_read == "timeout":
        x._failure(a, *jobs.pop(), TimeoutError())
    else:
        clear = (401, snapshot(at=final + timedelta(seconds=2)), {"open": []})
        x._complete(service, *jobs.pop(), stale if next_read == "still_open" else clear)
    assert not jobs and not a.unsettled and a.transport.sent == [c]
    assert a.mode == ("ACTIVE" if next_read == "clear" else "HALTED")
    assert a.all_stopped == (next_read == "halt")
    assert a.trusted == (next_read in {"clear", "halt"})
