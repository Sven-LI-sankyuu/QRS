"""盈透官方客户端接入。回调仅打点和投递，交易由账户线程在最终连接锁内检查并写出。"""

import hashlib
import socket
import threading
import time
from collections import Counter, deque
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import NamedTuple

from ibapi import comm
from ibapi.client import MIN_SERVER_VER_PROTOBUF, PROTOBUF_MSG_ID, EClient
from ibapi.message import OUT
from ibapi.server_versions import MIN_SERVER_VER_CURRENT_TIME_IN_MILLIS
from ibapi.wrapper import EWrapper

from qrs.storage.locking import exclusive_lock

from .account import Denied

# 仅本次核验和交易路径接收的正式回调。原生对象只在适配器内部流转。
CALLBACKS = """
managedAccounts nextValidId currentTime currentTimeInMillis error connectionClosed
contractDetails contractDetailsEnd
accountUpdateMulti accountUpdateMultiEnd
position positionEnd updateAccountValue accountDownloadEnd updatePortfolio
openOrder openOrderEnd completedOrder completedOrdersEnd orderStatus
execDetails execDetailsEnd commissionAndFeesReport
marketDataType tickPrice tickSize realtimeBar historicalData historicalDataEnd
""".split()

MARKET_CODES = frozenset(
    {
        OUT.START_API,
        OUT.REQ_CURRENT_TIME,
        OUT.REQ_CURRENT_TIME_IN_MILLIS,
        OUT.REQ_CONTRACT_DATA,
        OUT.REQ_MARKET_DATA_TYPE,
        OUT.REQ_MKT_DATA,
        OUT.CANCEL_MKT_DATA,
        OUT.REQ_REAL_TIME_BARS,
        OUT.CANCEL_REAL_TIME_BARS,
        OUT.REQ_HISTORICAL_DATA,
        OUT.CANCEL_HISTORICAL_DATA,
    }
)
ORDER_CODES = frozenset({OUT.PLACE_ORDER, OUT.CANCEL_ORDER, OUT.REQ_GLOBAL_CANCEL})
INQUIRY_CODES = MARKET_CODES | {
    OUT.REQ_ACCT_DATA,
    OUT.REQ_ACCOUNT_UPDATES_MULTI,
    OUT.CANCEL_ACCOUNT_UPDATES_MULTI,
    OUT.REQ_POSITIONS,
    OUT.CANCEL_POSITIONS,
    OUT.REQ_ALL_OPEN_ORDERS,
    OUT.REQ_COMPLETED_ORDERS,
    OUT.REQ_EXECUTIONS,
}


class Incoming(NamedTuple):
    """网关回调起点。单调时间用于同次启动内计时，绝对时间用于交易期限。"""

    ns: int
    at: datetime
    name: str
    args: tuple

    @property
    def seconds(self):
        """同一个单调时钟的秒数。"""
        return self.ns / 1_000_000_000


class Events(EWrapper):
    """按官方给定次序投递，读线程不修改账户状态或调用策略。"""

    def __init__(self, wake):
        """仅在本连接上登记，官方客户端若改名则立即报错。"""
        super().__init__()
        self.wake = wake
        self.items = deque()
        self.loss = False
        self.offline_ns = 0
        self.restored_ns = 0
        for name in CALLBACKS:
            if not hasattr(EWrapper, name):
                raise RuntimeError(f"当前盈透库缺少回调 {name}")
            setattr(self, name, self.callback(name))

    @property
    def interrupted(self):
        """读线程已发现上游异常时立即挡住外发，恢复回报须由账户线程处理。"""
        return self.offline_ns > self.restored_ns

    def callback(self, name):
        """在每条原生回调进入时记录完整参数与到达时点。"""

        def accept(*args):
            """只保存在内存中等待账户线程核实身份。"""
            ns = time.monotonic_ns()
            at = datetime.now(UTC)
            if name == "connectionClosed" or (
                name == "error" and args[2] in {326, 502, 504, 1300}
            ):
                self.loss = True
            if name == "error" and args[2] in {1100, 1101, 2110}:
                self.offline_ns = ns
            self.push(Incoming(ns, at, name, args))

        return accept

    def push(self, event):
        """先入队再通知，保留本连接的原生回调顺序。"""
        self.items.append(event)
        self.signal()

    def signal(self):
        """通知缓冲已满时，连接本身已可读。"""
        try:
            self.wake.send(b"1")
        except BlockingIOError:
            pass


class Native(EClient):
    """订单仅借官方接口编码。保留最终完整帧，避免官方默认单次 send 的短写和错误吞没。"""

    def __init__(self, wrapper, *, market_only=False):
        """编码与实际发送分开，不允许读取方法提交交易。"""
        super().__init__(wrapper)
        self.market_only = market_only
        self.query_only = False
        self.encoding = None
        self.packet = None
        self.requests = Counter()

    def _allow(self, code):
        """行情连接仅能握手、对钟、识别合约和订退行情。"""
        if self.market_only and code not in MARKET_CODES:
            raise PermissionError("行情专用连接禁止账户、委托及其他请求")
        if self.query_only and code not in INQUIRY_CODES:
            raise PermissionError("只读核验连接禁止交易和其他请求")
        if code not in ORDER_CODES:
            self.requests[OUT(code)] += 1

    def capture(self, kind, packet):
        """只能捕获本次明确委托的一个协议帧。"""
        if self.encoding != kind or self.packet is not None:
            raise PermissionError("未经授权的盈透交易帧")
        self.packet = packet

    def sendMsgProtoBuf(self, msgId, msg):
        """原生二进制协议走同一最终出口。"""
        code = msgId - PROTOBUF_MSG_ID
        self._allow(code)
        if code in ORDER_CODES:
            return self.capture(code, comm.make_msg_proto(msgId, msg))
        return super().sendMsgProtoBuf(msgId, msg)

    def sendMsg(self, msgId, msg):
        """普通协议与原生二进制协议互斥。"""
        self._allow(msgId)
        if msgId in ORDER_CODES:
            version = self.serverVersion() >= MIN_SERVER_VER_PROTOBUF
            return self.capture(msgId, comm.make_msg(msgId, version, msg))
        return super().sendMsg(msgId, msg)

    def encode(self, number, contract, order, cancel):
        """在官方协议校验通过之后才可能取得真实可写帧。"""
        if self.market_only or self.query_only:
            raise PermissionError("行情或只读核验连接禁止编码委托")
        if self.encoding is not None:
            raise RuntimeError("禁止嵌套订单编码")
        self.encoding = OUT.CANCEL_ORDER if cancel is not None else OUT.PLACE_ORDER
        self.packet = None
        try:
            if cancel is not None:
                self.cancelOrder(number, cancel)
            else:
                self.placeOrder(number, contract, order)
            if not self.packet:
                raise Denied("盈透客户端未能编码交易")
            return self.encoding, self.packet
        finally:
            self.encoding = self.packet = None

    def transmit(self, packet, gate, wire):
        """持有官方连接锁至完整写出。连接中断与局部写出均不能自动重发。"""
        if self.market_only or self.query_only:
            raise PermissionError("行情或只读核验连接禁止交易写入")
        conn = self.conn
        if conn is None:
            raise Denied("网关未连接")
        with conn.lock:
            if self.wrapper.loss or not conn.isConnected() or conn is not self.conn:
                raise Denied("盈透网关连接或身份已失效")
            kind, payload = packet
            gate()
            conn.socket.sendall(payload)
            wire()
            self.requests[kind] += 1


class Socket:
    """单个登记客户号及回环连接。关闭后确认收包线程退出，再释放本地租约。"""

    def __init__(self, directory, gateway, digest, *, market_only=False):
        """读取本机网关，明文账户仅用于本连接内的协议核验。"""
        self.directory = directory
        self.gateway = gateway
        self.digest = digest
        self.leases = ExitStack()
        self.rx, self.tx = socket.socketpair()
        self.rx.setblocking(False)
        self.tx.setblocking(False)
        self.receipts = Events(self.tx)
        self.api = Native(self.receipts, market_only=market_only)
        self.thread = None
        self.account = None
        self.number = None
        self.sequence = 900000
        self.version = None
        self.shutdown = False
        self.messages = []
        self.pacing = []
        self.unsubscribe_ns = None

    def next(self):
        """订阅及查询使用独立编号段，绝不和订单编号混用。"""
        self.sequence += 1
        return self.sequence

    def traffic(self):
        """查询按进入官方发送接口计数。交易只计完整写出，未知结果另查原票日志。"""
        counts = self.api.requests
        return dict(
            client=self.gateway.client_id,
            account=self.digest,
            market_only=self.api.market_only,
            requests={code.name: n for code, n in counts.items()},
            transactions=sum(counts[k] for k in ORDER_CODES),
            account_requests=sum(
                n
                for k, n in counts.items()
                if k not in MARKET_CODES and k not in ORDER_CODES
            ),
        )

    def run(self):
        """握手和官方解码线程。把线程异常传播至账户循环。"""
        try:
            self.api.connect("127.0.0.1", self.gateway.port, self.gateway.client_id)
            self.api.run()
        except Exception as ex:
            self.receipts.loss = True
            self.receipts.callback("readerFailed")(type(ex).__name__)

    def drain(self):
        """排空唤醒字节。真实参数从顺序队列逐条取出。"""
        try:
            while self.rx.recv(65536):
                pass
        except BlockingIOError:
            pass

    def batch(self):
        """每轮给人工控制留出机会。批次外的回报继续留在可复核的队列，立即唤醒下一轮。"""
        self.drain()
        items = self.receipts.items
        for _ in range(min(len(items), 256)):
            yield items.popleft()
        if items:
            self.receipts.signal()

    def wait(self, finished, handle, timeout=15):
        """只在首次接管、重连与只读检查等待明确的完成屏障。"""
        import select

        limit = time.monotonic() + timeout
        while not finished():
            left = limit - time.monotonic()
            if left <= 0:
                raise TimeoutError("盈透查询完成屏障超时")
            if not self.receipts.items:
                select.select([self.rx], [], [], left)
                self.drain()
                continue
            handle(self.receipts.items.popleft())

    def cancel_account(self):
        """主动退订只登记一个回执窗口。新一轮账户下载完成后旧窗口作废。"""
        self.unsubscribe_ns = time.monotonic_ns()
        self.api.reqAccountUpdates(False, self.account)

    def cancelled(self, event):
        """2100 同时用于主动退订和被动失效。只识别本连接主动发起之后的首次回执。"""
        request, _, code, *_ = event.args
        if (
            code != 2100
            or request != -1
            or self.unsubscribe_ns is None
            or event.ns < self.unsubscribe_ns
        ):
            return False
        self.unsubscribe_ns = None
        self.messages.append((event.at, request, code, "account_unsubscribed"))
        return True

    def header(self, event):
        """核对每次握手和身份更新，不轮换客户号规避外部占用。"""
        match event.name:
            case "managedAccounts":
                accounts = [v for v in event.args[0].split(",") if v]
                if (
                    len(accounts) != 1
                    or not accounts[0].startswith("DU")
                    or hashlib.sha256(accounts[0].encode()).hexdigest()[:20]
                    != self.digest
                ):
                    self.receipts.loss = True
                    raise PermissionError("账户环境、身份或单账户约束不符")
                self.account = accounts[0]
            case "nextValidId":
                self.number = max(self.number or 0, event.args[0])
            case "accountDownloadEnd":
                if event.args[0] != self.account:
                    raise PermissionError("估值回报账户变化")
                self.unsubscribe_ns = None
                return False
            case "readerFailed" | "connectionClosed":
                raise ConnectionError(f"盈透连接已中断 {event.name}")
            case "error":
                request, _, code, message, *_ = event.args
                if self.cancelled(event):
                    return True
                if code == 326:
                    raise ConnectionError(
                        f"326 客户号 {self.gateway.client_id} 已在网关占用"
                    )
                if code in {1102, 2103, 2104, 2105, 2106, 2107, 2108, 2119, 2157, 2158}:
                    self.messages.append(
                        (event.at, request, code, message.rsplit(":", 1)[-1][:60])
                    )
                else:
                    detail = (
                        message.replace(self.account, "[account]")
                        if self.account
                        else ""
                    )
                    raise ConnectionError(
                        f"盈透请求 {request} 返回 {code} {detail[:150]}"
                    )
            case _:
                return False
        return True

    def connect(self):
        """先锁本机客户号，后连接，最后核对券商时间。"""
        self.leases.enter_context(
            exclusive_lock(self.directory / f"client-{self.gateway.client_id}.lock")
        )
        self.thread = threading.Thread(target=self.run, name="ibkr", daemon=True)
        self.thread.start()
        self.wait(lambda: self.account and self.number is not None, self.header, 20)
        if not self.api.isConnected():
            raise ConnectionError("盈透未完成连接")
        # 握手线程已发送 START_API。按确认时刻保守计入本连接的消息窗口。
        self.pacing.append(time.monotonic())
        self.version = self.api.serverVersion()
        return dict(server=self.version, client=self.gateway.client_id, **self.clock())

    def clock(self):
        """优先使用毫秒时间。仅超时且会话仍健康时，才允许不同回调的秒级请求补查一次。"""
        precise = self.version >= MIN_SERVER_VER_CURRENT_TIME_IN_MILLIS

        def request(millis):
            """读取同一次请求和回报两端的本机时间。"""
            sample = []

            def clock(event):
                """两种回调均无请求号。按本轮类型和请求时刻排除旧读数。"""
                if event.name == expected:
                    sample.append(event)
                else:
                    self.header(event)

            expected = "currentTimeInMillis" if millis else "currentTime"
            send = (
                self.api.reqCurrentTimeInMillis if millis else self.api.reqCurrentTime
            )
            ns = time.monotonic_ns()
            start = datetime.now(UTC)
            send()
            self.pacing.append(time.monotonic())
            self.wait(lambda: bool(sample), clock)
            event = sample[0]
            unit = "ms" if millis else "s"
            if event.ns < ns or event.at < start:
                raise PermissionError(f"盈透校时回报早于请求，单位 {unit}")
            broker = datetime.fromtimestamp(
                event.args[0] / (1000 if millis else 1), UTC
            )
            left = (broker - start).total_seconds()
            right = (broker - event.at).total_seconds()
            if left < -2 or right > 2:
                raise PermissionError(
                    f"盈透校时偏差超限，单位 {unit}，相对发送 {left:.6f} 秒，"
                    f"相对接收 {right:.6f} 秒"
                )
            return dict(broker=broker, local=[start, event.at], clock_unit=unit)

        try:
            return dict(**request(precise), clock_retry=False)
        except TimeoutError:
            if (
                not precise
                or self.receipts.loss
                or self.receipts.interrupted
                or not self.api.isConnected()
            ):
                raise
            return dict(**request(False), clock_retry=True)

    def close(self):
        """先结束旧会话及读线程。线程未终止时保留锁直至进程退出。"""
        if self.shutdown:
            return
        self.shutdown = True
        self.api.disconnect()
        if self.thread:
            self.thread.join(8)
            if self.thread.is_alive():
                raise TimeoutError("原客户号会话未终止")
        self.rx.close()
        self.tx.close()
        self.leases.close()
