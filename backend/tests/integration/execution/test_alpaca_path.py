"""经实际限流、请求组包和本机加密对端核查一次写出。全程不解析外部地址或读取凭据。"""

import json
import socket
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from qrs.data.transport.transport_policy import ProviderSession, ProviderTransportPolicy
from qrs.execution import alpaca
from qrs.execution.account import Denied, Refused
from qrs.execution.contracts import Command, Snapshot


@pytest.fixture(scope="module")
def loopback(tmp_path_factory):
    """临时测试证书只对本机连接生效，期末由测试目录统一管理。"""
    root = tmp_path_factory.mktemp("tls")
    key, cert = root / "sample.key", root / "sample.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            key,
            "-out",
            cert,
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.num_tickets = 0
    context.load_cert_chain(cert, key)
    return cert, context


def peer(context, sock, status, row):
    """接收完整头和正文，明确区分空流、重复和成功请求。"""
    with context.wrap_socket(sock, server_side=True) as stream:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            try:
                packet = stream.recv(8192)
            except (ConnectionResetError, BrokenPipeError):
                # 本地否决时客户端会直接中止握手后的连接。另查连接本身写出的明文字节。
                if status != 0 or buf:
                    raise
                return None
            if not packet:
                assert not buf
                return None
            buf.extend(packet)
        head, body = bytes(buf).split(b"\r\n\r\n", 1)
        method, *headers = head.decode().split("\r\n")
        fields = dict(h.split(": ", 1) for h in headers)
        size = int(fields["Content-Length"])
        while len(body) < size:
            piece = stream.recv(8192)
            assert piece
            body += piece
        assert len(body) == size and fields["APCA-API-KEY-ID"] == "public"
        assert fields["Content-Type"] == "application/json"
        assert fields["Cookie"] == "anonymous-session=fresh"
        if status:
            content = json.dumps(row).encode() if row else b""
            response = (
                f"HTTP/1.1 {status} Test\r\nContent-Length: {len(content)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + content
            )
            stream.sendall(response)
        return method, json.loads(body) if size else None


@pytest.mark.parametrize(
    "method,status,exception",
    [
        ("POST", 201, None),
        ("DELETE", 204, None),
        ("POST", 422, Refused),
        ("POST", 429, OSError),
        ("POST", 503, OSError),
        ("POST", None, OSError),
        ("DELETE", 429, OSError),
        ("DELETE", 422, OSError),
        ("DELETE", 0, Denied),
        ("POST", 0, Denied),
        ("invalidated", 0, Denied),
        ("disconnected", 0, Denied),
        ("manual_exit", 201, None),
        ("manual_buy", 0, Denied),
        ("strategy_exit", 0, Denied),
        ("manual_flat", 0, Denied),
    ],
)
def test_one_write(tmp_path, monkeypatch, loopback, method, status, exception):
    """显式否决不写一个字节，未确认只允许查原单，写会话没有隐式重试。"""
    cert, context = loopback

    def factory(name, settings):
        """使用独立的限流路径，沿用实际令牌实现。"""
        policy = ProviderTransportPolicy(allowed_domains=("paper-api.alpaca.markets",))
        return ProviderSession(name, settings, policy)

    monkeypatch.setattr(alpaca, "build_http_session", factory)
    a = object.__new__(alpaca.Alpaca)
    a.writer = alpaca.session(
        SimpleNamespace(runtime_root=tmp_path),
        {"ALPACA_API_KEY": "public", "ALPACA_API_SECRET": "sample"},
        writer=a,
    )
    a.writer.verify = str(cert)
    a.writer.cookies.set("anonymous-session", "fresh")
    tx, rx = socket.socketpair()
    tx.settimeout(4)
    rx.settimeout(4)
    order = []
    writes = []
    original_send = ssl.SSLSocket.sendall

    def capture(self, data, *args, **kwargs):
        """成功投递前后按客户端加密连接完整核对，每次只准一个报文。"""
        if not self.server_side:
            writes.append(data)
        return original_send(self, data, *args, **kwargs)

    monkeypatch.setattr(ssl.SSLSocket, "sendall", capture)

    def open_pair(self):
        """连接始终落在匿名本机对端，并核验证书。"""
        order.append("open")
        assert order == ["open"]
        self.assert_hostname = "localhost"
        return tx

    monkeypatch.setattr(alpaca.HTTPSConnection, "_new_conn", open_pair)
    at = datetime.now(UTC)
    a.s = SimpleNamespace(
        symbols=("XYZ",),
        max_age=10,
        end=at + timedelta(minutes=1),
        max_fraction=Decimal(".1"),
    )
    a.readonly = False
    a.stream = alpaca.StockQuotes(
        "overnight", a.s, {"ALPACA_API_KEY": "public", "ALPACA_API_SECRET": "sample"}
    )
    original = {
        "T": "q",
        "S": "XYZ",
        "bp": 99,
        "ap": 100,
        "bs": 1,
        "as": 1,
        "t": at.isoformat(),
    }
    a.stream._update([original], 1)
    a.batch = []
    manual = method.startswith("manual")
    partial = manual or method == "strategy_exit"
    side = "sell" if partial and method != "manual_buy" else "buy"
    a.latest = (
        Snapshot(
            account="paper",
            at=at,
            cash=2000,
            equity=2000,
            positions={"XYZ": 1} if method.endswith("_exit") else {},
            open_tickets=[],
            currency="USD",
        ),
        None if partial else Decimal(2000),
    )
    post = method != "DELETE"
    c = Command(
        action="new" if post else "cancel",
        ref="new",
        ticket=None if post else "old",
        op="submit" if post else "cancel",
        kind="limit",
        symbol="XYZ",
        side=side,
        quantity=1,
        price=100,
        owner="alpha",
        source="manual" if manual else "strategy" if post else "expiry",
        expires_at=at + timedelta(seconds=30),
        epoch=1,
        release="test",
    )
    row = (
        dict(
            client_order_id="new",
            type="limit",
            time_in_force="day",
            extended_hours=True,
            status="new",
            updated_at=at.isoformat(),
            id="old",
            symbol="XYZ",
            side=side,
            limit_price="100",
            qty="1",
            filled_qty="0",
        )
        if status == 201
        else None
    )
    if status == 422:
        row = dict(code=1, message="Request refused")

    def gate():
        """核实令牌已消耗且握手已通过。"""
        assert (
            tmp_path / "provider-limits/alpaca-policy.json"
        ).is_file() and order == ["open"]
        order.append("gate")
        if method == "invalidated" or method == "DELETE" and status == 204:
            a.stream._update([original | {"bs": 0}], 2)
        elif method == "disconnected":
            a.stream.failure = ConnectionError()
        elif status == 0:
            raise Denied("all_stopped")

    def wire():
        """实际传输回调一次。"""
        order.append("wire")

    with a.writer, tx, rx, ThreadPoolExecutor(1) as pool:
        result = pool.submit(peer, context, rx, status, row)
        if exception:
            with pytest.raises(exception):
                a.write(c, gate, wire)
        else:
            a.write(c, gate, wire)
        a.writer.close()
        request = result.result(timeout=5)
    if partial and status == 0:
        assert order == ["open"]
    else:
        assert order == (["open", "gate", "wire"] if status != 0 else ["open", "gate"])
    assert bool(a.batch) == (status == 201)
    assert a.submit_request.body is None and "Cookie" not in a.submit_request.headers
    if status:
        proof = a.last_receipt
        assert proof["status"] == status
        if post:
            assert proof["final_quote"]["raw"] == original
            assert proof["final_quote"]["ns"] == 1
        else:
            assert proof["final_quote"] is None
        assert 0 < proof["request_ns"] <= proof["connected_ns"] <= proof["ns"]
    else:
        assert a.last_receipt is None
    if status == 0:
        assert request is None and not writes
    else:
        path, body = request
        assert len(writes) == 1 and writes[0].startswith(path.encode() + b"\r\n")
        assert path == (
            "POST /v2/orders HTTP/1.1" if post else "DELETE /v2/orders/old HTTP/1.1"
        )
        if post:
            assert body == dict(
                symbol="XYZ",
                side=side,
                type="limit",
                qty="1",
                limit_price="100",
                client_order_id="new",
                time_in_force="day",
                extended_hours=True,
            )
        else:
            assert body is None
