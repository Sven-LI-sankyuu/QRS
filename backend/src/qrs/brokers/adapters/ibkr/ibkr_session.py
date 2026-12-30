"""在单一 VN.py IBKR 会话中读取账户事实并排队标准订单和成交回报。

回调只规范化数据与入队；策略、磁盘写入和对账均在主运行线程执行。Paper 与 Live
使用相同实现，精确账户和客户号由冻结配置核对。
"""

from __future__ import annotations

import copy
import fcntl
import json
import math
import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from ibapi.contract import Contract
from ibapi.execution import ExecutionFilter
from vnpy.event import EventEngine
from vnpy_ib.ib_gateway import IbGateway

from qrs.brokers.accounts.read_timing import measure_read, read_progress
from qrs.data.instruments.subscription import (
    FuturesContractRequest,
    InstrumentSubscription,
)
from qrs.io import write_json

from .broker import account_summary, disconnect_reader, finite, order_record
from .ibkr import (
    IbkrConnectionConfig,
    TradingEnvironment,
    redact_broker_accounts,
)
from .market import MarketApi
from .persistence import (
    account_subscription_lock,
    connection_lock,
    gateway_directory,
)
from .status import CONNECTION_LOST_CODES

HISTORICAL_REQUEST_TIMEOUT_SECONDS = 180


def stock_symbol(symbol: str) -> str:
    """翻译已核实的美股类别代码，其他代码保持原样并接受严格券商核验。"""
    return {"BF.B": "BF B", "BRK.B": "BRK B"}.get(symbol, symbol)


class MarketQuotaWait(TimeoutError):
    """滚动新增额度不足，现有订阅继续有效。"""

    def __init__(self, message: str, *, wait_seconds: float | None = None) -> None:
        """保存配额计算给出的等待时间，不靠放宽额度或丢弃订阅恢复。"""
        self.wait_seconds = wait_seconds
        super().__init__(message)


class MarketLinesBusy(ValueError):
    """其他客户号占用共享线路，现有订阅继续有效。"""


def execution_time(value: str) -> datetime:
    """解析 IBKR 带显式时区的成交时间；无时区时拒绝猜测。"""
    from .execution_evidence import gateway_time

    return gateway_time(value)


class ContractDefinitionMissing(RuntimeError):
    """券商对本次合约查询明确返回没有证券定义。"""


class HistoricalRequestError(RuntimeError):
    """保存单次历史请求的券商原始编号和已脱敏消息。"""

    def __init__(self, request: int, errors: list[dict[str, Any]]) -> None:
        """保留请求号和已脱敏的原始编号、消息供分块恢复留证。"""
        self.request = request
        self.errors = copy.deepcopy(errors)
        super().__init__(f"IBKR 历史请求失败: {self.errors}")


class HistoricalFarmDisconnected(HistoricalRequestError):
    """该历史请求的券商数据服务明确断开并正在重连。"""


@dataclass(frozen=True)
class AccountSnapshotRequest:
    """一次完整券商读取的开始、期限与必要结束回报。"""

    started: datetime
    deadline: float
    required: set[str]
    request_id: int


class BrokerSession(MarketApi):
    """提供持续账户读取、价格规则和统一交易回报的连接边界。"""

    def __init__(
        self, config: IbkrConnectionConfig, output: queue.Queue[tuple[str, Any]]
    ) -> None:
        """初始化官方 Gateway 和线程安全回报队列。"""
        gateway = IbGateway(EventEngine(), "IB")
        super().__init__(gateway, config)
        gateway.api = self
        self.clientid = config.client_id
        self.output = output
        self.owned: dict[int, str] = {}
        self.rules: dict[int, list[tuple[float, float]]] = {}
        self.thread: threading.Thread | None = None
        self.observation_generation = 0
        self.last_new_fill_at = None
        self.last_observation_change = None
        self.execution_origins = {}
        self.late_execution_requests = set()
        self.request_sequence = 10000
        self.account_refreshing = False
        self.snapshot_failure: BaseException | None = None
        self.market_provider: Any = None
        self.account_wakeup = None
        self.transport_lost = False
        self.transport_failure = None
        self.client_id_busy = False
        self.callback_invalid = False
        self.read_only_observer = False
        self.closing = False
        self.filled: dict[int, float] = {}
        self.terms: dict[int, dict[str, Any]] = {}
        self.completed_orders: list[dict[str, Any]] = []
        self.statuses: dict[int, str] = {}
        self.order_sequence = 0
        self.valuation_generation = 0
        self.status_reports: dict[int, dict[str, Any]] = {}
        self.history_requests: dict[int, dict[str, Any]] = {}
        self.last_history_request_at = 0.0
        self.history_deadlines = {}
        self.history_send_lock = threading.Lock()
        self.verified_orders: dict[int, int] = {}
        self.pending_statuses: dict[tuple[int, int], dict[str, Any]] = {}
        self.account_fees: dict[str, dict[str, Any]] = {}
        self.execution_owners: dict[str, bool] = {}
        self.pending_fees: dict[str, dict[str, Any]] = {}
        self.connection_lease: Any = None
        self.account_subscription_lease: Any = None

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        """回调入队超时交由接收线程故障处理。"""
        self.output.put_nowait((kind, payload))

    def updatePortfolio(self, *args: Any) -> None:
        """保存并排队已有订阅估值，不触发查询或策略计算。"""
        super().updatePortfolio(*args)
        if args[-1] == self.account:
            self.emit(
                "broker_portfolio", copy.deepcopy(self.portfolio_values[args[0].conId])
            )

    def reserve_market_subscriptions(
        self, count: int, total: int | None = None
    ) -> None:
        """按实际 Gateway 协调十分钟新增名额和所有连接的同时订阅量。"""
        limit = self.config.market_subscription_limit
        if not 0 <= count <= limit:
            raise ValueError("单次新增实时订阅超过 Gateway 配额")
        root = gateway_directory(self.config)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (root / "market-subscription-quota.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            path = root / "market-subscription-quota.json"
            now = time.time()
            previous = json.loads(path.read_text()) if path.exists() else {}
            active = sorted(
                stamp for stamp in previous.get("requests", []) if stamp > now - 601
            )
            if len(active) + count > limit:
                delay = max(1, active[len(active) + count - limit - 1] + 601 - now)
                raise MarketQuotaWait(
                    f"IBKR 新增订阅限频，须等待 {delay:.0f} 秒后恢复",
                    wait_seconds=delay,
                )
            allocations = previous.get("allocations", {})
            for client in list(allocations):
                if client == str(self.clientid):
                    continue
                with (root / f"client-{client}.lock").open("a+") as lease:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    else:
                        allocations.pop(client)
                        fcntl.flock(lease, fcntl.LOCK_UN)
            if total is not None:
                if total < 0:
                    raise ValueError("行情同时订阅数不能为负")
                allocations[str(self.clientid)] = total
                if (
                    total
                    <= self.config.market_data_line_limit
                    < sum(allocations.values())
                ):
                    raise MarketLinesBusy("共享 Gateway 行情线路被其他客户占用")
                if sum(allocations.values()) > self.config.market_data_line_limit:
                    raise ValueError("共享 Gateway 的同时行情订阅超过已登记容量")
            write_json(
                path,
                {"requests": [*active, *([now] * count)], "allocations": allocations},
            )

    def historical_bars(
        self,
        contract: Contract,
        start: datetime,
        end: datetime,
        *,
        progress: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """限速发送最多七天的分钟请求，独立等待各自正式完成屏障。"""
        while (request := self.begin_history(contract, start, end)) is None:
            time.sleep(max(0, self.last_history_request_at + 1 - time.monotonic()))
        return self._finish_history(request, progress)

    def begin_history(self, contract, start, end):
        """本连接申请一次同源分钟查询，限速未到则交回控制权。"""
        if (
            start.tzinfo is None
            or end.tzinfo is None
            or not start < end <= datetime.now(UTC)
        ):
            raise ValueError("IBKR 历史边界必须是已结束的带时区区间")
        seconds = math.ceil((end - start).total_seconds())
        if seconds > 7 * 86400:
            raise ValueError("单次 IBKR 分钟历史最多七天，调用方须分块")
        duration = (
            f"{max(60, seconds)} S"
            if seconds <= 86400
            else f"{math.ceil(seconds / 86400)} D"
        )
        with self.history_send_lock:
            delay = self.last_history_request_at + 1.0 - time.monotonic()
            if delay > 0:
                return None
            self.request_sequence += 1
            request = self.request_sequence
            evidence = {
                "request": request,
                "symbol": contract.symbol,
                "con_id": contract.conId,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "duration": duration,
                "bar_size": "1 min",
                "what_to_show": "TRADES",
                "use_rth": False,
                "price_semantics": "ibkr_trades_split_adjusted",
                "bars": [],
                "requested_at": datetime.now(UTC).isoformat(),
                "completion": None,
            }
            self.history_deadlines[request] = (
                time.monotonic() + HISTORICAL_REQUEST_TIMEOUT_SECONDS
            )
            self.history_requests[request] = evidence
            self.last_history_request_at = time.monotonic()
            self.client.reqHistoricalData(
                request,
                contract,
                end.astimezone(UTC).strftime("%Y%m%d-%H:%M:%S"),
                duration,
                "1 min",
                "TRADES",
                0,
                2,
                False,
                [],
            )
        return request

    def poll_history(self, request):
        """只收割已完成或已到期的请求，空返回表示仍在等待。"""
        with self.condition:
            if (
                f"history:{request}" not in self.ready
                and self.failure is None
                and time.monotonic() < self.history_deadlines[request]
            ):
                return None
        return self._finish_history(request, None)

    def _finish_history(self, request, progress):
        """同步查询和部署分步查询共用完成屏障、错误处理与清理。"""
        evidence = self.history_requests[request]
        try:
            deadline = self.history_deadlines[request]
            while True:
                try:
                    self.wait_for(
                        {f"history:{request}"}, min(deadline, time.monotonic() + 5)
                    )
                    break
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        raise
                    if progress is not None:
                        progress()
            errors = self.request_errors.get(request, [])
            if errors and all(
                row["code"] == 165
                and " ".join(row["message"].split())
                == "Historical Market Data Service query message:"
                "HMDS server disconnect occurred. Attempting reconnection..."
                for row in errors
            ):
                raise HistoricalFarmDisconnected(request, errors)
            if errors:
                raise HistoricalRequestError(request, errors)
            if evidence["completion"] is None:
                raise RuntimeError(f"IBKR 历史请求 {request} 缺少结束回报")
            evidence["received_at"] = datetime.now(UTC).isoformat()
            return copy.deepcopy(evidence)
        except BaseException as exc:
            try:
                self.client.cancelHistoricalData(request)
            except Exception as cancellation:
                if isinstance(exc, (HistoricalFarmDisconnected, TimeoutError)):
                    reason = redact_broker_accounts(str(cancellation), self.account)
                    raise RuntimeError(
                        f"IBKR 历史请求 {request} 取消未核验，保留原故障：{exc}；"
                        f"取消失败 {type(cancellation).__name__}: {reason}"
                    ) from exc
                exc.add_note(
                    f"历史请求 {request} 取消失败：{type(cancellation).__name__}"
                )
            raise
        finally:
            with self.condition:
                self.history_requests.pop(request, None)
                self.history_deadlines.pop(request, None)
                self.ready.discard(f"history:{request}")

    def historicalData(self, reqId: int, bar: Any) -> None:
        """保存由本会话登记的历史原始切片，迟到取消回调保留诊断。"""
        row = {
            "date": bar.date,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": str(bar.volume),
            "wap": str(bar.wap),
            "bar_count": bar.barCount,
        }
        with self.condition:
            if reqId in self.history_requests and f"history:{reqId}" not in self.ready:
                self.history_requests[reqId]["bars"].append(row)
                return
        self.emit("history_callback_after_cancel", {"request": reqId, "bar": row})

    def historicalDataEnd(self, reqId: int, start: str, end: str) -> None:
        """只以对应请求的正式结束回调标记历史完整。"""
        with self.condition:
            if reqId in self.history_requests:
                self.history_requests[reqId]["completion"] = {
                    "start": start,
                    "end": end,
                }
                self.mark(f"history:{reqId}")
                self._wake_market()

    def _wake_market(self, *, account=False, reason="unknown"):
        """提示部署循环重新核对，回调不访问组合或主动查询。"""
        forwarded = getattr(self, "account_wakeup", None)
        if account and forwarded is not None:
            forwarded(reason)
            return
        wake = getattr(self.market_provider, "wake", None)
        if wake:
            if account and callable(
                getattr(type(self.market_provider), "wake_account", None)
            ):
                self.market_provider.wake_account(reason)
            else:
                wake(account=account)

    def register_submission(self, order_id: int, intent_id: str) -> None:
        """发送前登记原始订单归属；改单保持原 orderRef。"""
        if order_id in self.owned and self.owned[order_id] != intent_id:
            raise ValueError("同一券商订单不能绑定其他意图")
        self.owned[order_id] = intent_id

    def start(self) -> None:
        """启动接收并核对账户授权与 API 握手。"""
        if self.connection_lease is not None or self.thread is not None:
            raise RuntimeError("IBKR 会话对象不能重复启动；重连必须重新核验身份")
        self.thread = threading.Thread(
            target=self._receive, daemon=True, name="broker-session"
        )
        lease = connection_lock(self.config)
        lease.__enter__()
        self.connection_lease = lease
        try:
            self.thread.start()
            self.wait_for({"handshake", "identity"}, time.monotonic() + 20)
        except BaseException:
            self.close()
            raise

    def _receive(self) -> None:
        """将解码和回调异常传播到主循环。"""
        try:
            self.client.connect(self.config.host, self.config.port, self.clientid)
            self.client.run()
        except Exception as exc:
            self.transport_lost |= isinstance(exc, OSError)
            self.callback_invalid |= not isinstance(exc, OSError)
            message = redact_broker_accounts(str(exc), self.account)
            self.fail(f"IBKR 会话异常: {type(exc).__name__}: {message}")
            self.emit(
                "broker_failure",
                {"error_type": type(exc).__name__, "message": message},
            )

    def snapshot(self, *, include_completed_orders: bool = True) -> dict[str, Any]:
        """完整读取四类账户事实；无订单归属的纯观察可明确不请求已结束委托。

        默认继续要求已结束订单屏障。纯期货观察调用方必须先核对冻结运行合同，
        未请求的历史在账户证据中明确标记，不能用于恢复本地订单或成交归属。
        仅缺成交结束回报时用新编号重试一次；最终失败后须使用新连接核验账户。
        """
        with measure_read("account_snapshot"):
            return self._read_complete(include_completed_orders)

    def _read_complete(self, include_completed_orders):
        """保留成交结束屏障的单次换号重试，等待期间不发起下一次整户请求。"""
        request = self.begin_snapshot(include_completed_orders=include_completed_orders)
        progress = read_progress()
        try:
            try:
                if progress:
                    return self._cooperate(request, progress)
                self.wait_for(request.required, request.deadline)
            except TimeoutError:
                request = self._retry_executions(request)
                if progress:
                    return self._cooperate(request, progress)
                self.wait_for(request.required, request.deadline)
            self.wait_for_portfolio(request.deadline)
            return self._snapshot_result(request)
        except BaseException as exc:
            self._fail_snapshot(exc)
            raise

    def _retry_executions(self, request):
        """只在成交结束回执是唯一缺项时换号一次。由超时处理路径调用。"""
        with self.condition:
            if (
                self.read_only_observer
                or self.failure is not None
                or not self.client.isConnected()
                or request.required - self.ready != {"executions"}
            ):
                raise
            self.execution_request += 1
            retry_id = self.execution_request
        request = replace(request, deadline=time.monotonic() + 30, request_id=retry_id)
        self.emit(
            "account_snapshot_retry",
            {
                "query": "executions",
                "request": retry_id,
                "attempt": 2,
                "started_at": request.started.isoformat(),
            },
        )
        filt = ExecutionFilter()
        filt.acctCode = self.account
        self.client.reqExecutions(retry_id, filt)
        return request

    def collect_snapshot(self):
        """普通观察分步采集。复用同步路径相同的请求屏障、超时和重试限制。"""
        request = self.begin_snapshot()
        try:
            for attempt in range(2):
                try:
                    while (
                        result := self.poll_snapshot(request, finalize_timeout=False)
                    ) is None:
                        yield None
                    yield result
                    return
                except TimeoutError:
                    if attempt:
                        raise
                    request = self._retry_executions(request)
        except Exception as error:
            self._fail_snapshot(error)
            raise

    def _cooperate(self, request, progress):
        """使用相同截止和估值屏障。只在释放连接锁后推进有限条行情。"""
        while True:
            result = self.poll_snapshot(request, finalize_timeout=False)
            if result is not None:
                return result
            try:
                progress(datetime.now(UTC))
            except TimeoutError as exc:
                raise RuntimeError("推进输入时超时") from exc
            with self.condition:
                self.condition.wait(
                    min(0.01, max(0, request.deadline - time.monotonic()))
                )

    def _fail_snapshot(self, error: BaseException) -> None:
        """保留不完整读取的原始错误；无身份回调未收齐时只允许新连接恢复。"""
        with self.condition:
            self.account_refreshing = False
            self.snapshot_failure = error

    def begin_snapshot(
        self, *, include_completed_orders: bool = True
    ) -> AccountSnapshotRequest:
        """只发起独立请求，账户循环可继续处理已到达的事实。"""
        if self.snapshot_failure is not None:
            raise RuntimeError(
                "上次账户查询失败，须新建连接重新核验账户"
            ) from self.snapshot_failure
        if self.account_refreshing:
            raise RuntimeError("账户快照仍在收集，不能重叠发起")
        if not include_completed_orders and (
            self.config.environment is not TradingEnvironment.PAPER
            or self.owned
            or self.terms
            or self.statuses
        ):
            raise ValueError("已有本地订单归属，快照必须查询已结束委托历史")
        if self.account_subscription_lease is None:
            lease = account_subscription_lock(self.config)
            lease.__enter__()
            self.account_subscription_lease = lease
        started = datetime.now(UTC)
        deadline = time.monotonic() + 30
        with self.condition:
            self.ready.difference_update(
                {"account", "positions", "orders", "executions", "completed_orders"}
            )
            self.values.clear()
            self.positions.clear()
            self.portfolio_values.clear()
            self.open_orders.clear()
            self.completed_orders.clear()
            self.execution_request += 1
        self.account_refreshing = True
        try:
            self.client.reqAccountUpdates(False, self.account)
            self.client.cancelPositions()
            self.client.reqAccountUpdates(True, self.account)
            self.client.reqPositions()
            self.client.reqAllOpenOrders()
            if include_completed_orders:
                self.client.reqCompletedOrders(False)
            filt = ExecutionFilter()
            filt.acctCode = self.account
            self.client.reqExecutions(self.execution_request, filt)
        except BaseException as exc:
            self._fail_snapshot(exc)
            raise
        required = {"account", "positions", "orders", "executions"}
        if include_completed_orders:
            required.add("completed_orders")
        return AccountSnapshotRequest(
            started, deadline, required, self.execution_request
        )

    def poll_snapshot(
        self, request: AccountSnapshotRequest, *, finalize_timeout=True
    ) -> dict[str, Any] | None:
        """未取得完整物证时立即返回，超过固定期限继续明确失败。"""
        with self.condition:
            self._check_snapshot_request(request)
        deadline = min(time.monotonic(), request.deadline)
        try:
            self.wait_for(request.required, deadline)
            self.wait_for_portfolio(deadline)
        except TimeoutError as exc:
            if time.monotonic() >= request.deadline:
                if finalize_timeout:
                    self._fail_snapshot(exc)
                raise
            return None
        except BaseException as exc:
            self._fail_snapshot(exc)
            raise
        try:
            return self._snapshot_result(request)
        except BaseException as exc:
            self._fail_snapshot(exc)
            raise

    def _check_snapshot_request(self, request: AccountSnapshotRequest):
        """仅允许当前仍在收集的请求接收结果。调用者持有连接条件锁。"""
        if not self.account_refreshing or request.request_id != self.execution_request:
            raise RuntimeError("过期 IBKR 快照请求，不能确认当前轮次")

    def _snapshot_result(self, request: AccountSnapshotRequest) -> dict[str, Any]:
        """复制已收齐的同一次账户事实。"""
        with self.condition:
            self._check_snapshot_request(request)
            if not request.required <= self.ready:
                raise RuntimeError("IBKR 账户快照缺少结束回报")
            self.account_refreshing = False
            from .order_evidence import effective_status

            orders = copy.deepcopy(list(self.open_orders.values()))
            for row in orders:
                if row["client_id"] == self.clientid:
                    key = row["order_id"]
                    terms = self.terms.get(key)
                    if (
                        terms
                        and terms.get("perm_id") == row.get("perm_id")
                        and row["status"] in {"Submitted", "PreSubmitted"}
                    ):
                        status = effective_status(terms, self.status_reports.get(key))
                        if status not in {"Submitted", "PreSubmitted"}:
                            # 开放清单与终态冲突时保留占用，待独立成交或完结证据核销。
                            row["status"] = (
                                status
                                if status
                                in {"PendingCancel", "PendingSubmit", "ApiPending"}
                                else "unconfirmed"
                            )
                    row["remaining_quantity"] = row["quantity"] - self.filled.get(
                        row["order_id"], 0
                    )
            account = account_summary(dict(self.values))
            if "completed_orders" not in request.required:
                account["broker_queries"] = {
                    "account": "complete",
                    "positions": "complete",
                    "open_orders": "complete",
                    "executions": "complete",
                    "completed_orders": "not_requested",
                }
            return {
                "schema_version": "ibkr-snapshot-1.0",
                "valuation_generation": self.valuation_generation,
                "execution_request": self.execution_request,
                "state": "DISARMED",
                "environment": self.config.environment.value,
                "account_digest": self.config.account_digest,
                "client_id": self.clientid,
                "started_at": request.started.isoformat(),
                "completed_at": datetime.now(UTC).isoformat(),
                "account": account,
                "account_values": dict(self.values),
                "portfolio": copy.deepcopy(list(self.portfolio_values.values())),
                "positions": copy.deepcopy(list(self.positions.values())),
                "open_orders": [
                    row
                    for row in orders
                    if row["status"]
                    not in {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
                ],
                "completed_orders": copy.deepcopy(self.completed_orders),
                "executions": copy.deepcopy(list(self.executions.values())),
                "execution_fees": copy.deepcopy(self.account_fees),
            }

    def qualify(
        self,
        symbol: str,
        futures: FuturesContractRequest | None = None,
    ) -> tuple[InstrumentSubscription, Contract, list[tuple[float, float]]]:
        """唯一解析股票或指定月份期货，并保存券商真实价格阶梯和时段。"""
        self.request_sequence += 1
        request = self.request_sequence
        contract = Contract()
        contract.symbol = futures.symbol if futures else stock_symbol(symbol)
        contract.secType = "FUT" if futures else "STK"
        contract.exchange = futures.exchange if futures else "SMART"
        contract.currency = futures.currency if futures else "USD"
        if futures:
            contract.lastTradeDateOrContractMonth = futures.contract_month
            contract.multiplier = format(futures.multiplier, "g")
            if futures.con_id is not None:
                contract.conId = futures.con_id
        self.client.reqContractDetails(request, contract)
        with self.condition:
            if not self.condition.wait_for(
                lambda: (
                    self.failure is not None
                    or bool(self.request_errors.get(request))
                    or f"contract:{request}" in self.ready
                ),
                timeout=20,
            ):
                raise TimeoutError(f"IBKR 合约查询超时：{symbol}，请求 {request}")
            if self.failure is not None:
                raise RuntimeError(self.failure)
            details = self.details.get(request, [])
            errors = self.request_errors.get(request, [])
            if (
                errors
                and not details
                and all(
                    row["code"] == 200
                    and row["message"].strip().rstrip(".")
                    == "No security definition has been found for the request"
                    for row in errors
                )
            ):
                raise ContractDefinitionMissing(f"{symbol} 缺少 IBKR 合约定义（200）")
            if len(details) != 1 or errors:
                raise RuntimeError(f"{symbol} 的 IBKR 合约资格查询未唯一成功：{errors}")
        detail = details[0]
        qualified = detail.contract
        if (qualified.symbol, qualified.currency, qualified.secType) != (
            contract.symbol,
            contract.currency,
            contract.secType,
        ):
            raise ValueError("IBKR 资格查询返回不同标的")
        if futures and (
            not qualified.lastTradeDateOrContractMonth.startswith(
                futures.contract_month
            )
            or finite(qualified.multiplier) != futures.multiplier
            or (futures.con_id is not None and qualified.conId != futures.con_id)
        ):
            raise ValueError("IBKR 返回月份、乘数或合约编号与请求不同")
        exchanges, ids = (
            detail.validExchanges.split(","),
            detail.marketRuleIds.split(","),
        )
        if len(exchanges) != len(ids) or contract.exchange not in exchanges:
            raise ValueError("合约缺少实际路由对应价格规则")
        rule_id = int(ids[exchanges.index(contract.exchange)])
        if rule_id not in self.rules:
            self.client.reqMarketRule(rule_id)
            self.wait_for({f"market_rule:{rule_id}"}, time.monotonic() + 20)
        qualified.exchange = contract.exchange
        metadata = {}
        if futures:
            metadata = {
                "sec_type": "FUT",
                "multiplier": finite(qualified.multiplier),
                "contract_month": qualified.lastTradeDateOrContractMonth,
                "min_tick": finite(detail.minTick),
                "time_zone": detail.timeZoneId,
                "trading_hours": detail.tradingHours,
                "liquid_hours": detail.liquidHours,
                "research_series_id": futures.research_series_id,
                "source": "ibkr_contract_details",
                "source_at": datetime.now(UTC),
            }
        return (
            InstrumentSubscription(
                instrument_id=(
                    f"{futures.symbol}.{contract.exchange}.{qualified.lastTradeDateOrContractMonth}.{qualified.conId}"
                    if futures
                    else f"{symbol}.SMART"
                ),
                con_id=qualified.conId,
                symbol=symbol,
                exchange=contract.exchange,
                currency=contract.currency,
                **metadata,
            ),
            qualified,
            self.rules[rule_id],
        )

    def marketRule(self, marketRuleId: int, priceIncrements: Any) -> None:
        """保存券商给出的完整价格阶梯。"""
        self.rules[marketRuleId] = [
            (finite(row.lowEdge), finite(row.increment)) for row in priceIncrements
        ]
        if not self.rules[marketRuleId] or any(
            step <= 0 for _, step in self.rules[marketRuleId]
        ):
            raise ValueError("IBKR 价格规则为空或增量无效")
        self.mark(f"market_rule:{marketRuleId}")

    def _verify_order(self, order_id: int, perm_id: int) -> None:
        """用已核对账户的持久订单号关联无账户字段的后续状态。"""
        previous = self.verified_orders.get(order_id)
        if (
            previous is not None
            and previous > 0
            and perm_id > 0
            and previous != perm_id
        ):
            raise ValueError("同一客户订单出现不同 permId，需要人工核对")
        self.verified_orders[order_id] = max(previous or 0, perm_id)
        pending = self.pending_statuses.pop((order_id, perm_id), None)
        if pending is not None:
            self._emit_verified_status(order_id, pending)

    def _changed(self, reason):
        """调用者持有会话条件锁。保存最后一次失效原因及单调时钟，不做磁盘操作。"""
        self.observation_generation += 1
        self.last_observation_change = (
            self.observation_generation,
            reason,
            time.monotonic_ns(),
        )
        self._wake_market(account=True, reason=reason)

    def updateAccountValue(self, key, val, currency, accountName):
        """下载完成后的资金变化作废本轮截面，重复推送不触发重读。"""
        with self.condition:
            if (
                accountName == self.account
                and "account" in self.ready
                and key
                in {
                    "CashBalance",
                    "SettledCash",
                    "TotalCashValue",
                    "AvailableFunds",
                    "NetLiquidation",
                }
                and self.values.get(f"{key}:{currency}") != val
            ):
                self.valuation_generation += 1
                if key == "NetLiquidation":
                    self._wake_market(account=True, reason="valuation")
                else:
                    self._changed("balance")
            super().updateAccountValue(key, val, currency, accountName)

    def position(self, account, contract, position, avgCost):
        """整户持仓完成之后发生数量变化，立即通知运行入口重新核对。"""
        with self.condition:
            previous = self.positions.get(contract.conId)
            super().position(account, contract, position, avgCost)
            if (
                account == self.account
                and "positions" in self.ready
                and previous != self.positions.get(contract.conId)
            ):
                self._changed("position")

    def _emit_verified_status(self, order_id: int, payload: dict[str, Any]) -> None:
        """只把已经核验账户与持久身份的状态写入本账户队列。"""
        with self.condition:
            if payload["filled_quantity"] < self.filled.get(order_id, 0):
                # 迟到的旧累计不能释放卖出预留。
                return
            # 待撤等否决必须由带条款的新回报解除。无条款的旧受理重播不能清除否决。
            previous = self.status_reports.get(order_id)
            if (
                previous
                and previous["sequence"]
                > self.terms.get(order_id, {}).get("sequence", 0)
                and previous["status"]
                in {
                    "PendingCancel",
                    "PendingSubmit",
                    "ApiPending",
                    "Cancelled",
                    "ApiCancelled",
                    "Rejected",
                    "Inactive",
                    "Filled",
                }
                and payload["status"] in {"Submitted", "PreSubmitted"}
                and previous["filled_quantity"] == payload["filled_quantity"]
            ):
                return
            self.order_sequence += 1
            payload = dict(payload, sequence=self.order_sequence)
            self.status_reports[order_id] = payload
            if (self.filled.get(order_id), self.statuses.get(order_id)) != (
                payload["filled_quantity"],
                payload["status"],
            ):
                self._changed("order")
            self.filled[order_id] = payload["filled_quantity"]
            self.statuses[order_id] = payload["status"]
            self.condition.notify_all()
        self.emit("broker_order", {"intent_id": self.owned[order_id], **payload})

    def openOrder(
        self, orderId: int, contract: Any, order: Any, orderState: Any
    ) -> None:
        """先核对账户，再记录快照与所属订单的标准条款回报。"""
        if order.account != self.account:
            return
        with self.condition:
            key = f"{order.clientId}:{orderId}"
            previous = self.open_orders.get(key)
            super().openOrder(orderId, contract, order, orderState)
            if "orders" in self.ready and previous != self.open_orders.get(key):
                self._changed("order")
        self._owned_terms(orderId, contract, order, orderState)

    def _owned_terms(self, orderId, contract, order, orderState, *, completed=False):
        """核实同一原票的条款。已结束委托重播不得回填开放清单或回退累计成交。"""
        if order.clientId != self.clientid or orderId not in self.owned:
            return
        if order.orderRef != self.owned[orderId]:
            raise ValueError("券商订单引用与登记意图不符")
        with self.condition:
            self._verify_order(orderId, int(order.permId))
            if completed:
                quantity = finite(order.filledQuantity)
                if quantity < self.filled.get(orderId, 0):
                    return
                self.filled[orderId] = quantity
        payload = {
            "intent_id": self.owned[orderId],
            "status": orderState.status,
            "con_id": contract.conId,
            "side": order.action.lower(),
            "filled_quantity": self.filled.get(orderId, 0),
            "broker_at": datetime.now(UTC).isoformat(),
            "quantity": finite(order.totalQuantity),
            "terms_confirmed": True,
            "perm_id": int(order.permId),
            "order_type": order.orderType,
            "time_in_force": order.tif,
            "good_till_date": order.goodTillDate,
            "outside_regular_hours": order.outsideRth,
            "limit_price": finite(order.lmtPrice)
            if order.orderType in {"LMT", "STP LMT"}
            else None,
            "stop_price": finite(order.auxPrice)
            if order.orderType in {"STP", "STP LMT"}
            else None,
        }
        with self.condition:
            previous = self.terms.get(orderId)
            if completed and previous is None:
                self._changed("order")
            elif previous and any(
                previous.get(k) != v for k, v in payload.items() if k != "broker_at"
            ):
                self._changed("protection")
            self.order_sequence += 1
            payload["received_ns"] = time.monotonic_ns()
            payload["sequence"] = self.order_sequence
            self.terms[orderId] = payload
            self.condition.notify_all()
        self.emit("broker_order", payload)

    def orderStatus(
        self,
        orderId: int,
        status: str,
        filled: Any,
        remaining: Any,
        avgFillPrice: float,
        *args: Any,
    ) -> None:
        """无账户状态等待已核验的订单身份，乱序回报保持隔离。"""
        if len(args) < 4 or int(args[3]) != self.clientid or orderId not in self.owned:
            return
        perm_id = int(args[0])
        payload = {
            "status": status,
            "perm_id": perm_id,
            "filled_quantity": finite(filled),
            "remaining_quantity": finite(remaining),
            "broker_at": datetime.now(UTC).isoformat(),
        }
        if self.verified_orders.get(orderId) != perm_id:
            if (
                len(self.pending_statuses) >= 10000
                and (orderId, perm_id) not in self.pending_statuses
            ):
                raise ValueError("未核验订单状态积压超过上限")
            self.pending_statuses[(orderId, perm_id)] = payload
            return
        self._emit_verified_status(orderId, payload)

    def completedOrder(self, contract: Any, order: Any, orderState: Any) -> None:
        """重启时查询已结束订单，避免把窗口内真实成交误判为未知提交。"""
        if order.account != self.account:
            return
        with self.condition:
            self.completed_orders.append(
                dict(
                    order_record(
                        int(order.orderId), contract, order, orderState.status
                    ),
                    filled_quantity=finite(order.filledQuantity),
                )
            )
        if order.clientId != self.clientid:
            return
        matches = [
            identity
            for identity, reference in self.owned.items()
            if reference == order.orderRef
        ]
        if not matches:
            return
        if len(matches) != 1:
            raise ValueError("已结束订单引用不唯一")
        identity = matches[0]
        if int(order.permId) <= 0 or finite(order.totalQuantity) == 0:
            return
        self._owned_terms(identity, contract, order, orderState, completed=True)

    def completedOrdersEnd(self) -> None:
        """确认结束订单查询窗口完整返回。"""
        self.mark("completed_orders")

    def execDetails(self, reqId: int, contract: Any, execution: Any) -> None:
        """核验成交账户，再关联费用及订单状态；另一账户的回报直接隔离。"""
        identity = execution.execId
        if not identity:
            raise ValueError("成交回报缺少 execId")
        belongs = execution.acctNumber == self.account
        if (
            identity in self.execution_owners
            and self.execution_owners[identity] != belongs
        ):
            raise ValueError("同一 execId 出现不同账户归属")
        self.execution_owners[identity] = belongs
        if not belongs:
            self.pending_fees.pop(identity, None)
            return
        with self.condition:
            # 负一为主动推送。过期查询只保留迟到证据，不替换当前查询编号或推进结束水位。
            if reqId not in {-1, self.execution_request}:
                self.late_execution_requests.add((reqId, identity))
                if identity in self.executions:
                    self._save_execution(contract, execution)
                return
            fresh = identity not in self.executions
            self._save_execution(contract, execution)
            if fresh and self.failure is None:
                self.execution_origins[identity] = (reqId, time.monotonic_ns())
                self.last_new_fill_at = time.monotonic()
                self._changed("fill")
        if self.failure is not None:
            raise RuntimeError(self.failure)
        pending = self.pending_fees.pop(identity, None)
        if pending is not None:
            self._account_fee(identity, pending)
        if (
            not fresh
            or execution.clientId != self.clientid
            or execution.orderId not in self.owned
        ):
            return
        reference = getattr(execution, "orderRef", "")
        if (
            not reference
            or reference != self.owned[execution.orderId]
            or int(execution.permId) <= 0
        ):
            # 已保存真实成交，缺少稳定关联时不得写入当前策略的成交回调。
            return
        self._verify_order(execution.orderId, int(execution.permId))
        payload = {
            "intent_id": self.owned[execution.orderId],
            "exec_id": identity,
            "con_id": contract.conId,
            "currency": contract.currency,
            "side": {"BOT": "buy", "SLD": "sell"}[execution.side],
            "quantity": finite(execution.shares),
            "price": finite(execution.price),
            "broker_at": execution_time(execution.time).isoformat(),
        }
        if contract.secType != "STK":
            if not contract.multiplier:
                raise ValueError("衍生品成交缺少合约乘数")
            multiplier = finite(contract.multiplier)
            if multiplier <= 0:
                raise ValueError("衍生品合约乘数必须为正")
            payload.update(
                sec_type=contract.secType,
                multiplier=multiplier,
                contract_month=contract.lastTradeDateOrContractMonth,
            )
        self.emit("broker_execution", payload)
        if pending is not None:
            self.emit("broker_fee", pending)

    def _account_fee(self, identity, payload):
        """账户归属已核实后保存费用，即使重连时还未恢复原订单的内存归属。"""
        with self.condition:
            prior = self.account_fees.setdefault(identity, payload)
            if prior != payload:
                raise ValueError("IBKR 同一成交费用发生冲突")

    def commissionAndFeesReport(self, report: Any) -> None:
        """费用按已核验成交身份关联，提前到达时暂存，绝不直接跨账户入队。"""
        identity = report.execId
        if not identity:
            raise ValueError("费用回报缺少 execId")
        if self.execution_owners.get(identity) is False:
            return
        payload = {
            "exec_id": identity,
            "currency": report.currency,
            "commission": finite(report.commissionAndFees),
        }
        if self.execution_owners.get(identity):
            self._account_fee(identity, payload)
        execution = self.executions.get(identity)
        if (
            execution is not None
            and execution["client_id"] == self.clientid
            and execution["order_id"] in self.owned
        ):
            self.emit("broker_fee", payload)
        elif identity not in self.execution_owners:
            if len(self.pending_fees) >= 10000 and identity not in self.pending_fees:
                raise ValueError("未核验成交费用积压超过上限")
            self.pending_fees[identity] = payload

    def connectionClosed(self) -> None:
        """断线立即清除账户核验与临时关联，恢复必须重新握手且保持禁止下单。"""
        cause = sys.exc_info()[1] if threading.current_thread() is self.thread else None
        payload = {"reason": "connection_closed", "state": "DISARMED"}
        if not self.closing and (cause is None or isinstance(cause, OSError)):
            self.transport_lost = True
            if self.market_provider is not None:
                self.market_provider.disconnected("connection_closed")
        with self.condition:
            if cause is not None:
                message = redact_broker_accounts(str(cause), self.account)
                payload.update(error_type=type(cause).__name__, message=message)
                if not isinstance(cause, ConnectionError):
                    self.fail(f"IBKR 回调异常 {type(cause).__name__}: {message}")
            if self.failure is not None:
                payload.update(
                    reason="session_failure_before_close", message=self.failure
                )
            self.ready.clear()
            self.verified_orders.clear()
            self.pending_statuses.clear()
            self.execution_owners.clear()
            self.pending_fees.clear()
            if self.transport_lost and self.failure is None:
                self.transport_failure = "IBKR 连接中断，保持 DISARMED"
            super().connectionClosed()
        self.emit("broker_failure", payload)

    def error(
        self,
        reqId: int,
        errorTime: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        """订单错误停止新增交易，撤销成功由正式状态确认。"""
        self.emit(
            "broker_api_message",
            {
                "request": reqId,
                "code": errorCode,
                "message": redact_broker_accounts(errorString, self.account),
            },
        )
        if self.read_only_observer and reqId == -1 and errorCode == 326:
            with self.condition:
                if self.failure is None and not self.ready.intersection(
                    {"identity", "handshake"}
                ):
                    self.client_id_busy = True
                    self.fail("IBKR API 错误 code=326, request=-1")
                    return
        if reqId == -1 and errorCode == 1102 and self.market_provider is not None:
            self.market_provider.subscriptions_preserved()
        if errorCode in CONNECTION_LOST_CODES or (reqId == -1 and errorCode == 1101):
            self.transport_lost = True
            if self.failure is None:
                self.transport_failure = (
                    f"IBKR API 错误 code={errorCode}, request={reqId}"
                )
            if self.market_provider is not None:
                self.market_provider.disconnected(f"ibkr_{errorCode}")
        if reqId in self.history_requests:
            self.request_errors.setdefault(reqId, []).append(
                {
                    "code": errorCode,
                    "message": redact_broker_accounts(errorString, self.account),
                }
            )
            self.mark(f"history:{reqId}")
            self._wake_market()
            return
        with self.condition:
            if (
                self.market_provider is not None
                and reqId in self.market_provider.requests
            ):
                message = redact_broker_accounts(errorString, self.account)
                self.request_errors.setdefault(reqId, []).append(
                    {"code": errorCode, "message": message}
                )
                self.market_provider.request_failed(reqId, f"ibkr_{errorCode}")
                self.emit(
                    "market_failure",
                    {
                        "code": errorCode,
                        "request": reqId,
                        "message": message,
                        "symbol": self.market_provider.requests[reqId].symbol,
                        "subscription_kind": self.market_provider.request_kinds[reqId],
                        "received_at": datetime.now(UTC).isoformat(),
                    },
                )
                return
        if (
            errorCode == 300
            and self.market_provider is not None
            and reqId in self.market_provider.cancelled_requests
        ):
            # 对已拒绝请求的撤订回报已在原始消息落盘，避免为退休编号永久保留缓存。
            return
        if errorCode == 2100 and self.account_refreshing:
            return
        if reqId in self.owned:
            if errorCode == 202:
                return
            self.emit(
                "broker_failure", {"code": errorCode, "intent_id": self.owned[reqId]}
            )
            return
        super().error(reqId, errorTime, errorCode, errorString, advancedOrderRejectJson)

    def close(self) -> None:
        """确认接收线程退出，再释放客户号，失败时保持连接锁。"""
        self.closing = True
        disconnect_reader(self)
        if self.thread is not None and self.thread.ident is not None:
            self.thread.join(5)
            if self.thread.is_alive():
                raise RuntimeError("IBKR 会话线程未退出")
        if self.account_subscription_lease is not None:
            self.account_subscription_lease.__exit__(None, None, None)
            self.account_subscription_lease = None
        if self.connection_lease is not None:
            self.connection_lease.__exit__(None, None, None)
            self.connection_lease = None

    def tickPrice(self, reqId: int, tickType: int, price: float, attrib: Any) -> None:
        """交给可替换的 IBKR 行情适配器处理报价。"""
        with self.condition:
            super().tickPrice(reqId, tickType, price, attrib)
            if self.market_provider is not None and tickType in (1, 2):
                self.market_provider.quote(reqId)

    def marketDataType(self, reqId: int, marketDataType: int) -> None:
        """在类型确认后发布已到齐的双边价，活动请求收到延迟类型立即失败。"""
        with self.condition:
            super().marketDataType(reqId, marketDataType)
            if (
                self.market_provider is None
                or reqId not in self.market_provider.requests
            ):
                return
            if marketDataType == 1:
                self.market_provider.quote(reqId)
            else:
                self.market_provider.request_failed(
                    reqId, f"market_data_type_{marketDataType}"
                )
                self.emit(
                    "market_failure",
                    {
                        "reason": "ibkr_non_realtime",
                        "request": reqId,
                        "data_type": marketDataType,
                    },
                )

    def realtimeBar(
        self,
        reqId: int,
        timestamp: int,
        open_: float,
        high: float,
        low: float,
        close: float,
        volume: Any,
        wap: Any,
        count: int,
    ) -> None:
        """在等待会话锁前记录五秒片段到达本机回调的时间。"""
        received_at = datetime.now(UTC)
        with self.condition:
            if self.market_provider is not None:
                self.market_provider.bar(
                    reqId,
                    timestamp,
                    open_,
                    high,
                    low,
                    close,
                    volume,
                    wap,
                    count,
                    received_at=received_at,
                )
