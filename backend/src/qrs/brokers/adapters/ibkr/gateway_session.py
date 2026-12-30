"""用独立只读客户端核对本机 Gateway、账户摘要与官方窗口中的上游状态。

探测只请求握手、时间和有限账户摘要，并取消自己创建的摘要请求。它不接管持续
账户订阅、订单或行情。API 返回和窗口中的 IB Server 连接状态共同构成健康证据；
缓存账户、当前时间或本机 TCP 连接均不能单独证明上游可用。
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Literal

from ibapi.client import EClient
from ibapi.wrapper import EWrapper

from .connection_profiles import ConnectionProfiles, IbkrConnectionProfile
from .gateway_login import (
    GatewayLoginResult,
    inspect_gateway_window,
    login_gateway,
    login_paper_gateway,
    private_connection,
)
from .persistence import connection_lock
from .status import CONNECTION_LOST_CODES, ConnectionState

__all__ = [
    "GatewayLoginResult",
    "GatewaySessionProbe",
    "login_paper_gateway",
    "login_gateway",
    "probe_gateway_session",
]


@dataclass(frozen=True)
class GatewaySessionProbe:
    """仅输出脱敏状态及本次查询的证据，unknown 表示证据未齐。"""

    status: ConnectionState | Literal["connected", "disconnected", "unknown"]
    reason: str
    api_connected: bool = False
    account_verified: bool = False
    upstream_connected: bool | None = None
    account_digest: str | None = None
    error_codes: tuple[int, ...] = ()
    summary: tuple[dict[str, str], ...] = ()
    window_state: str = "unavailable"

    def __post_init__(self) -> None:
        """在探测对象边界拒绝未知状态，兼容既有字符串调用者。"""
        object.__setattr__(self, "status", ConnectionState(self.status))


class _ProbeClient(EWrapper, EClient):  # type: ignore[misc]  # 官方 API 未提供类型声明。
    """隔离官方 API 回调，错误文本和原始账户始终留在内存。"""

    def __init__(self, digest: str) -> None:
        """只保留预期摘要与本次请求结果。"""
        EWrapper.__init__(self)
        EClient.__init__(self, self)
        self.expected_digest = digest
        self.retiring_reader: threading.Thread | None = None
        self.closing = threading.Event()
        self.ready = threading.Event()
        self.summary_end = threading.Event()
        self.current_time = threading.Event()
        self.accounts: set[str] = set()
        self.rows: list[dict[str, str]] = []
        self.codes: list[int] = []
        self.closed = False
        self.summary_requested = False
        self.summary_id = 718201
        self.thread_failed = False

    def nextValidId(self, orderId: int) -> None:
        """仅记录握手完成，不使用或申请订单编号。"""
        self.ready.set()

    def managedAccounts(self, accountsList: str) -> None:
        """立即将账户转换成摘要，避免原号进入诊断对象。"""
        self.accounts = {
            hashlib.sha256(value.encode()).hexdigest()[:20]
            for value in accountsList.split(",")
            if value
        }

    def currentTime(self, value: int) -> None:
        """时间只用于判断本机 API 是否可回应。"""
        self.current_time.set()

    def accountSummary(
        self, reqId: int, account: str, tag: str, value: str, currency: str
    ) -> None:
        """只收集精确账户的有限数值；拒绝非有限数值。"""
        if (
            reqId != self.summary_id
            or hashlib.sha256(account.encode()).hexdigest()[:20] != self.expected_digest
        ):
            return
        if tag in {"NetLiquidation", "TotalCashValue", "AvailableFunds"}:
            try:
                valid = math.isfinite(float(value))
            except ValueError:
                valid = False
            if valid:
                self.rows.append({"tag": tag, "value": value, "currency": currency})

    def accountSummaryEnd(self, reqId: int) -> None:
        """正式结束回调才确认摘要已完整返回。"""
        if reqId == self.summary_id:
            self.summary_end.set()

    def error(self, reqId: int, *args: Any) -> None:
        """兼容含 errorTime 的新 API 与旧签名，丢弃错误原文。"""
        if len(args) >= 3 and isinstance(args[1], int):
            code = args[1]
        elif args and isinstance(args[0], int):
            code = args[0]
        else:
            self.thread_failed = True
            return
        self.codes.append(code)

    def connectionClosed(self) -> None:
        """记录本次连接的关闭回调。"""
        if (reader := getattr(self, "reader", None)) is not None:
            self.retiring_reader = reader
        self.closed = True

    def receive(self, host: str, port: int, client_id: int) -> None:
        """隔离官方阻塞握手并将解码线程故障转为不可用证据。"""
        try:
            self.connect(host, port, client_id)
            if self.closing.is_set():
                self.disconnect()
            elif self.isConnected():
                self.run()
        except OSError:
            self.codes.append(502)
        except Exception:
            self.thread_failed = True


def _evaluate_probe(
    client: _ProbeClient, window: dict[str, Any]
) -> GatewaySessionProbe:
    """集中应用证据优先级，任何断线或账户差异都禁止健康结论。"""
    codes = tuple(sorted(set(client.codes)))
    api = client.ready.is_set() and not client.closed and not client.thread_failed
    account = client.expected_digest in client.accounts
    complete = client.summary_end.is_set() and {
        "NetLiquidation",
        "TotalCashValue",
        "AvailableFunds",
    }.issubset({row["tag"] for row in client.rows})
    upstream = window.get("upstream_connected")
    state = window.get("state", "unavailable")
    status: Literal["connected", "disconnected", "unknown"] = "unknown"
    reason = "incomplete_evidence"
    if 326 in codes:
        status, reason = "disconnected", "probe_client_id_in_use"
    elif state in {
        "competing",
        "two_factor",
        "token_expired",
        "paper_warning",
        "login",
    }:
        status, reason = "disconnected", "gateway_" + state
    elif 10141 in codes:
        status, reason = "disconnected", "paper_disclaimer_required"
    elif 10197 in codes:
        status, reason = "disconnected", "competing_session"
    elif CONNECTION_LOST_CODES.intersection(codes):
        status, reason = "disconnected", "broker_connection_lost"
    elif upstream is False or client.closed:
        status, reason = "disconnected", "upstream_disconnected"
    elif client.ready.is_set() and client.accounts and not account:
        status, reason = "disconnected", "account_identity_mismatch"
    elif api and account and complete and client.current_time.is_set() and upstream:
        status, reason = "connected", "account_summary_and_upstream_verified"
    elif not api:
        reason = "api_handshake_incomplete"
    elif not complete:
        reason = "account_summary_incomplete"
    elif upstream is None:
        reason = "upstream_evidence_unavailable"
    return GatewaySessionProbe(
        status=status,
        reason=reason,
        api_connected=api,
        account_verified=account,
        upstream_connected=upstream,
        account_digest=client.expected_digest if account else None,
        error_codes=codes,
        summary=tuple(client.rows),
        window_state=state,
    )


def probe_gateway_session(
    profile: IbkrConnectionProfile, *, client_id: int, timeout: float = 15.0
) -> GatewaySessionProbe:
    """在专用客户号上执行一次有期限探测，关闭时只取消自己发出的请求。

    客户号必须不同于同网关的全部登记客户号；占用冲突直接返回失败，禁止更换
    客户号重试。账户环境缺失时只读取该白名单档案对应的私有账户路由。
    """
    if not math.isfinite(timeout) or not 1 <= timeout <= 60:
        raise ValueError("Gateway 探测期限必须为 1 至 60 秒")
    if client_id <= 0 or any(
        other.port == profile.port and other.client_id == client_id
        for other in ConnectionProfiles().all()
    ):
        raise ValueError("探测客户号必须独立于全部已登记客户号")
    config = private_connection(profile).model_copy(update={"client_id": client_id})
    client = _ProbeClient(profile.account_digest)
    thread: threading.Thread | None = None
    deadline = time.monotonic() + timeout
    with ExitStack() as leases:
        try:
            leases.enter_context(connection_lock(config))
        except RuntimeError as error:
            if (
                type(error.__cause__) is BlockingIOError
                and str(error) == "同一 Gateway 的连接客户号已被其他进程使用"
            ):
                return GatewaySessionProbe("disconnected", "probe_client_id_in_use")
            raise
        try:
            thread = threading.Thread(
                target=client.receive,
                args=(profile.host, profile.port, client_id),
                daemon=True,
            )
            thread.start()
            while time.monotonic() < deadline:
                if client.ready.is_set() and not client.summary_requested:
                    client.reqCurrentTime()
                    client.summary_requested = True
                    client.reqAccountSummary(
                        client.summary_id,
                        "All",
                        "NetLiquidation,TotalCashValue,AvailableFunds",
                    )
                if (
                    client.summary_end.is_set() and client.current_time.is_set()
                ) or any(code in client.codes for code in (326, 502, 504, 1100, 1300)):
                    break
                if client.closed or client.thread_failed:
                    break
                time.sleep(0.05)
            window = inspect_gateway_window(profile)
            return _evaluate_probe(client, window)
        except OSError:
            return GatewaySessionProbe("disconnected", "api_socket_unavailable")
        finally:
            try:
                if client.summary_requested and client.isConnected():
                    client.cancelAccountSummary(client.summary_id)
            finally:
                from .broker import disconnect_reader

                client.closing.set()
                disconnect_reader(client, client=client)
                if thread is not None and thread.ident is not None:
                    thread.join(timeout=2)
                    if thread.is_alive():
                        raise RuntimeError("IBKR 网关探测线程未退出")
                    # 关闭时仍在阻塞握手的线程，可能在首次断开之后才创建读取线程。
                    if client.retiring_reader is not None:
                        disconnect_reader(client, client=client)
