"""验证盈透切换客户编号前，消息循环和底层套接字读取线程都已退出。"""

from types import SimpleNamespace

import pytest

from qrs.brokers.adapters.ibkr.ibkr_session import BrokerSession


def scenario(stuck):
    """模拟官方 disconnect 清空 reader 引用、消息循环先退出的场景。"""
    events = []

    class Reader:
        """只在显式等待之后模拟接收结束。"""

        ident = 1

        def join(self, timeout):
            """记录等待并限制最长时间。"""
            assert 0 < timeout <= 5
            events.append("joined")

        def is_alive(self):
            """模拟已退出和一直占用两种情况。"""
            return stuck or "joined" not in events

    def disconnect():
        """官方库断开时丢弃客户端保存的读取线程引用。"""
        events.append("disconnect")
        client.reader = None

    client = SimpleNamespace(reader=Reader(), disconnect=disconnect)
    lease = SimpleNamespace(__exit__=lambda *_: events.append("released"))
    return SimpleNamespace(
        client=client,
        thread=None,
        account_subscription_lease=None,
        connection_lease=lease,
    ), events


def test_reader_released_before_same_client_is_available():
    """底层读取线程退出后才能复用客户编号。"""
    previous, events = scenario(False)
    BrokerSession.close(previous)
    assert events == ["disconnect", "joined", "released"]


def test_stuck_reader_holds_client():
    """超时必须保留客户号的独占锁。"""
    previous, events = scenario(True)
    with pytest.raises(RuntimeError, match="读取线程"):
        BrokerSession.close(previous)
    assert "released" not in events and previous.connection_lease


def test_retry_cannot_hide_first_reader_timeout():
    """首次断开已清空客户端引用，第二次关闭仍须确认同一读取线程退出。"""
    previous, events = scenario(True)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="读取线程"):
            BrokerSession.close(previous)
        assert previous.connection_lease and "released" not in events
    assert events.count("joined") == 2


@pytest.mark.parametrize("lost_first", [False, True])
def test_official_reader_releases_after_transport(lost_first):
    """用真实盈透客户端、读取线程和本机套接字复验主动关闭与库先清空引用。"""
    import socket
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ibapi.connection import Connection
    from ibapi.reader import EReader

    from qrs.brokers.adapters.ibkr.broker import SnapshotApi

    reading, release = Event(), Event()
    connection = Connection("127.0.0.1", 0)
    client_side, counterpart = socket.socketpair()
    connection.socket = client_side
    original = connection.recvMsg
    left = Event()
    gate = Event()

    def receive():
        """模拟已收到券商撤离前最后半个数据包，必须释放后才准许离开。"""
        reading.set()
        if not gate.wait(3):
            return b""
        return original() if connection.isConnected() else b""

    connection.recvMsg = receive
    api = SnapshotApi(
        SimpleNamespace(gateway_name="local"), SimpleNamespace(account="DUTEST")
    )
    client = api.client
    client.conn = connection
    api.thread = api.account_subscription_lease = None
    api.connection_lease = SimpleNamespace(__exit__=lambda *_: release.set())
    reader = EReader(connection, client.msg_queue)
    client.reader = reader
    close = client.disconnect

    def disconnected():
        """使用官方断连逻辑并公开 reset 已执行的时刻。"""
        close()
        left.set()

    client.disconnect = disconnected
    reader.start()
    with counterpart, client_side, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert reading.wait(2)
            if lost_first:
                client.disconnect()
            work = pool.submit(BrokerSession.close, api)
            assert left.wait(2) and client.reader is None
            assert not release.wait(0.08) and reader.is_alive()
        finally:
            gate.set()
            reader.join(2)
        work.result(timeout=2)
        assert release.is_set() and not reader.is_alive()
        counterpart.settimeout(1)
        assert counterpart.recv(1) == b""


@pytest.mark.parametrize("lost_first", [False, True])
def test_probe_waits_for_official_reader(monkeypatch, lost_first):
    """独立网关诊断也须先确认读取线程退出，才能交还诊断客户号。"""
    from contextlib import contextmanager

    from qrs.brokers.adapters.ibkr import gateway_session as gateway

    prior, events = scenario(False)
    probe = gateway._ProbeClient("paper")
    probe.reader = prior.client.reader

    @contextmanager
    def lease(_):
        """断言客户号覆盖从启动至读取完全结束。"""
        events.append("leased")
        try:
            yield
        finally:
            events.append("released")

    def receive(*args):
        """模拟握手时对端关闭，官方库随即忘掉原线程。"""
        if lost_first:
            probe.connectionClosed()
            probe.reader = None
        probe.codes.append(326)

    profile = SimpleNamespace(
        host="127.0.0.1", port=0, account_digest="paper", model_copy=lambda **_: None
    )
    monkeypatch.setattr(probe, "receive", receive)
    monkeypatch.setattr(gateway, "_ProbeClient", lambda *_: probe)
    monkeypatch.setattr(gateway, "inspect_gateway_window", lambda *_: {})
    monkeypatch.setattr(gateway, "private_connection", lambda _: profile)
    monkeypatch.setattr(
        gateway, "ConnectionProfiles", lambda: SimpleNamespace(all=lambda: [])
    )
    monkeypatch.setattr(gateway, "connection_lock", lease)
    result = gateway.probe_gateway_session(profile, client_id=77, timeout=2)
    assert result.reason == "probe_client_id_in_use"
    assert events == ["leased", "joined", "released"]
