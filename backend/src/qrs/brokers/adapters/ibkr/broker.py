"""通过官方 vnpy_ib 读取账户事实，显式等待完成回调并拒绝任何委托操作。

保留券商原始合约和订单身份；查询线程异常、缺少完成回调和断线均失败。
本模块只在执行账户读取时导入，普通研究命令不依赖 Gateway 初始化。
"""

from __future__ import annotations

import copy
import math
import threading
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

from ibapi.contract import Contract
from ibapi.execution import Execution, ExecutionFilter
from ibapi.order import Order
from ibapi.order_state import OrderState
from vnpy.event import EventEngine
from vnpy_ib.ib_gateway import IbApi, IbGateway

from .ibkr import IbkrConnectionConfig, TradingEnvironment, connection_config
from .persistence import (
    account_directory,
    account_lock,
    account_subscription_lock,
    archive_executions,
    connection_lock,
    publish_json,
)
from .status import MessageKind, message_kind


def finite(value: Any) -> float:
    """拒绝券商缺省哨兵和非有限数值，避免将缺失当作有效金额。"""
    number = float(value)
    if not math.isfinite(number) or abs(number) >= 1e100:
        raise ValueError("券商数值无效或未赋值")
    return number


def contract_record(contract: Contract) -> dict[str, Any]:
    """保留 conId 与足够区分股票、衍生品和币种的券商字段。"""
    if contract.conId <= 0:
        raise ValueError("券商合约缺少 conId")
    return {
        key: getattr(contract, key)
        for key in (
            "conId",
            "symbol",
            "secType",
            "exchange",
            "primaryExchange",
            "currency",
            "localSymbol",
            "lastTradeDateOrContractMonth",
            "strike",
            "right",
            "multiplier",
        )
    }


def order_record(
    order_id: int, contract: Contract, order: Order, status: str
) -> dict[str, Any]:
    """规范化真实订单条款，保留已结束和活动订单的同一身份合同。"""
    return {
        "order_id": order_id,
        "client_id": order.clientId,
        "perm_id": order.permId,
        "order_ref": order.orderRef,
        "contract": contract_record(contract),
        "action": order.action,
        "order_type": order.orderType,
        "quantity": finite(order.totalQuantity),
        "status": status,
        "limit_price": finite(order.lmtPrice)
        if order.orderType in {"LMT", "STP LMT"}
        else None,
        "stop_price": finite(order.auxPrice)
        if order.orderType in {"STP", "STP LMT"}
        else None,
        "time_in_force": order.tif,
        "good_till_date": order.goodTillDate,
        "outside_regular_hours": order.outsideRth,
    }


def account_summary(values: dict[str, str]) -> dict[str, Any]:
    """读取账户总值所带的实际币种，拒绝未就绪、缺项或币种冲突。

    NetLiquidation 与 AvailableFunds 的币种字段为账户基础货币代码；
    BASE 标签用于分币种账本汇总，不能代替这两个账户总值的币种。
    零或负权益属于券商事实；是否允许交易由风险预览另行判断。
    """
    if values.get("AccountReady:") != "true":
        raise ValueError("券商账户数据尚未就绪或缺少 AccountReady")
    currencies = {
        key.split(":", 1)[1] for key in values if key.startswith("NetLiquidation:")
    }
    if len(currencies) != 1:
        raise ValueError("账户净资产缺少唯一基础货币")
    currency = currencies.pop()
    if len(currency) != 3 or not currency.isalpha() or not currency.isupper():
        raise ValueError("账户基础货币必须为明确的三位币种代码")
    funds_currencies = {
        key.split(":", 1)[1] for key in values if key.startswith("AvailableFunds:")
    }
    if funds_currencies != {currency}:
        raise ValueError("可用资金与净资产的币种不一致或字段缺失")
    return {
        "currency": currency,
        "equity": finite(values[f"NetLiquidation:{currency}"]),
        "available_funds": finite(values[f"AvailableFunds:{currency}"]),
    }


class CashReadTimeout(TimeoutError):
    """只读原币现金请求超时，旧请求已作废且取消调用已返回。"""


class SnapshotApi(IbApi):  # type: ignore[misc]  # 官方适配器尚无类型声明。
    """扩展官方适配器的只读回调，四个结束信号共同证明查询完成。"""

    def __init__(self, gateway: IbGateway, config: IbkrConnectionConfig) -> None:
        """初始化独立连接、结果缓冲与完成信号。"""
        super().__init__(gateway)
        self.account = config.account
        self.config = config
        self.portfolio_values: dict[int, dict[str, Any]] = {}
        self.condition = threading.Condition(threading.RLock())
        self.ready: set[str] = set()
        self.failure: str | None = None
        self.retiring_reader: threading.Thread | None = None
        self.values: dict[str, str] = {}
        self.positions: dict[int, dict[str, Any]] = {}
        self.open_orders: dict[str, dict[str, Any]] = {}
        self.executions: dict[str, dict[str, Any]] = {}
        self.execution_request = 7001
        self.service_notifications: list[dict[str, int]] = []
        self.cash_summary_lock = threading.Lock()
        self.cash_summary_request = 718300
        self.cash_active: int | None = None
        self.cash_error: str | None = None
        self.cash_summary_rows: dict[str, dict[str, str]] = {}

    def accountUpdateMulti(self, reqId, account, modelCode, key, value, currency):
        """只保存当前原币现金请求及精确账户的官方结果。"""
        with self.condition:
            if reqId != self.cash_active:
                return
            if account != self.account or modelCode:
                self.cash_error = "原币现金回报的账户或模型不符"
                self.accountUpdateMultiEnd(reqId)
                return
            self.cash_summary_rows.setdefault(currency, {})[
                key.removeprefix("$LEDGER-")
            ] = value

    def accountUpdateMultiEnd(self, reqId):
        """结束与写入使用同一把锁，完成后不再接收本轮数据。"""
        with self.condition:
            if reqId == self.cash_active:
                self.cash_active = None
                self.mark(f"cash_summary:{reqId}")

    def cash_request_error(self, request, code):
        """仅唤醒当前现金请求，过期错误既不入行情缓存也不污染连接。"""
        with self.condition:
            if not 718300 < request <= self.cash_summary_request:
                return False
            if request == self.cash_active:
                self.cash_error = f"原币现金请求失败，错误码 {code}"
                self.accountUpdateMultiEnd(request)
            return True

    def cash_balances(self, *, with_settled=False):
        """查询各原币 CashBalance，禁止用折算后的基币总现金充当美元现金。"""
        from decimal import Decimal

        with self.cash_summary_lock:
            with self.condition:
                self.cash_summary_request += 1
                request = self.cash_summary_request
                self.cash_summary_rows = {}
                self.cash_active = request
                self.cash_error = None
                barrier = f"cash_summary:{request}"
            try:
                self.client.reqAccountUpdatesMulti(request, self.account, "", False)
                try:
                    from qrs.brokers.accounts.read_timing import read_progress

                    deadline = time.monotonic() + 15
                    progress = read_progress()
                    while True:
                        try:
                            self.wait_for(
                                {barrier},
                                min(deadline, time.monotonic() + 0.01)
                                if progress
                                else deadline,
                            )
                            break
                        except TimeoutError:
                            if not progress or time.monotonic() >= deadline:
                                raise
                            progress(datetime.now(UTC))
                except TimeoutError as exc:
                    raise CashReadTimeout(str(exc)) from exc
                with self.condition:
                    if self.cash_error:
                        raise ValueError(self.cash_error)
                    result = {
                        currency: Decimal(fields["CashBalance"])
                        for currency, fields in self.cash_summary_rows.items()
                        if currency != "BASE" and "CashBalance" in fields
                    }
                if not result or any(
                    not value.is_finite() for value in result.values()
                ):
                    raise ValueError("IBKR 原币现金为空或非法")
                if with_settled:
                    settled = {
                        currency: Decimal(fields["SettledCash"])
                        for currency, fields in self.cash_summary_rows.items()
                        if currency in result and "SettledCash" in fields
                    }
                    if any(not v.is_finite() for v in settled.values()):
                        raise ValueError("IBKR 已结算原币现金非法")
                    return result, settled or None
                return result
            finally:
                with self.condition:
                    self.cash_active = None
                    self.ready.discard(barrier)
                    self.cash_summary_rows.clear()
                try:
                    self.client.cancelAccountUpdatesMulti(request)
                except Exception as exc:
                    self.fail("原币现金取消结果未知")
                    raise RuntimeError("原币现金取消结果未知") from exc

    def mark(self, name: str) -> None:
        """记录完成屏障并唤醒等待者。"""
        with self.condition:
            self.ready.add(name)
            self.condition.notify_all()

    def fail(self, reason: str) -> None:
        """保留本次会话首个失败原因，关闭连接时仍可核对原始错误。"""
        with self.condition:
            if self.failure is None:
                self.failure = reason
            self.condition.notify_all()

    def wait_for(self, required: set[str], deadline: float) -> None:
        """在统一截止时刻前等待屏障，任何已观察错误优先失败。"""
        with self.condition:
            while not required <= self.ready and self.failure is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"IBKR 查询超时，缺少回调: {sorted(required - self.ready)}"
                    )
                self.condition.wait(remaining)
            if self.failure is not None:
                raise RuntimeError(self.failure)

    def connectAck(self) -> None:
        """记录传输连接；只读查询无需加载或改写全局合约缓存。"""
        self.status = True

    def nextValidId(self, orderId: int) -> None:
        """以官方握手完成事件允许后续请求。"""
        self.orderid = orderId
        self.mark("handshake")

    def managedAccounts(self, accountsList: str) -> None:
        """核对配置账户，禁止自动选择返回集合中的某个账户。"""
        if self.account not in accountsList.split(","):
            self.fail("配置账户不在 Gateway 授权账户集合中")
            return
        self.mark("identity")

    def connectionClosed(self) -> None:
        """连接失效立即使当前读取失败。"""
        # 官方库也能在消息循环里主动断线，回调返回后它会清除 reader。
        if (reader := getattr(self.client, "reader", None)) is not None:
            self.retiring_reader = reader
        self.status = False
        self.fail("IBKR 连接中断，保持 DISARMED")

    def error(
        self,
        reqId: int,
        errorTime: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        """全局行情服务状态单独记录；请求错误和连接错误仍使读取失败。"""
        kind = message_kind(reqId, errorCode)
        if kind == MessageKind.ERROR and self.cash_request_error(reqId, errorCode):
            return
        if kind in {MessageKind.SERVICE_STATUS, MessageKind.RESTORED}:
            with self.condition:
                self.service_notifications.append({"code": errorCode, "request": reqId})
            return
        self.fail(f"IBKR API 错误 code={errorCode}, request={reqId}")

    def updateAccountValue(
        self, key: str, val: str, currency: str, accountName: str
    ) -> None:
        """只保存精确账户的原币种字段。"""
        if accountName == self.account:
            with self.condition:
                self.values[f"{key}:{currency}"] = val

    def updatePortfolio(
        self,
        contract: Contract,
        position: Any,
        marketPrice: float,
        marketValue: float,
        averageCost: float,
        unrealizedPNL: float,
        realizedPNL: float,
        accountName: str,
    ) -> None:
        """另存已有账户订阅的估值；缺省数值明确缺失，数量对账仍用 position 流。"""
        if accountName != self.account:
            return
        row: dict[str, Any] = {
            "contract": contract_record(contract),
            "received_at": datetime.now(UTC).isoformat(),
            "timestamp_semantics": "local_receipt",
            "missing_fields": [],
        }
        for name, value in {
            "quantity": position,
            "market_price": marketPrice,
            "market_value": marketValue,
            "average_cost": averageCost,
            "unrealized_pnl": unrealizedPNL,
            "realized_pnl": realizedPNL,
        }.items():
            try:
                row[name] = finite(value)
            except (ValueError, TypeError, OverflowError):
                row[name] = None
                row["missing_fields"].append(name)
        with self.condition:
            self.portfolio_values[contract.conId] = row
            self.condition.notify_all()

    def wait_for_portfolio(self, deadline: float) -> None:
        """等待每个非空证券持仓的价格与市值，不发布缺估值快照。"""
        with self.condition:
            while True:
                if self.failure is not None:
                    raise RuntimeError(self.failure)
                missing = [
                    con_id
                    for con_id, position in self.positions.items()
                    if position["quantity"] != 0
                    and position["contract"]["secType"] != "CASH"
                    and (
                        con_id not in self.portfolio_values
                        or self.portfolio_values[con_id]["market_price"] is None
                        or self.portfolio_values[con_id]["market_value"] is None
                    )
                ]
                if not missing:
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"IBKR 持仓估值未完整返回: {sorted(missing)}")
                self.condition.wait(remaining)

    def updateAccountTime(self, timeStamp: str) -> None:
        """账户时间通知不替代账户下载结束屏障。"""

    def accountDownloadEnd(self, accountName: str) -> None:
        """确认精确账户的初始资金下载完成。"""
        if accountName != self.account:
            self.fail("账户下载结束回调身份不符")
        else:
            self.mark("account")

    def position(
        self, account: str, contract: Contract, position: Decimal, avgCost: float
    ) -> None:
        """按 conId 记录账户持仓，保留空仓数量而不合并不同合约。"""
        if account == self.account:
            record = {
                "contract": contract_record(contract),
                "quantity": finite(position),
                "average_cost": finite(avgCost),
            }
            with self.condition:
                self.positions[contract.conId] = record

    def positionEnd(self) -> None:
        """空持仓也必须收到结束回调。"""
        self.mark("positions")

    def openOrder(
        self, orderId: int, contract: Contract, order: Order, orderState: OrderState
    ) -> None:
        """保留全部可见订单类型和原始身份，不解析外部 orderRef 为日期。"""
        if order.account == self.account:
            record = order_record(orderId, contract, order, orderState.status)
            with self.condition:
                self.open_orders[f"{order.clientId}:{orderId}"] = record

    def orderStatus(self, *args: Any) -> None:
        """快照保留 openOrder 的观察状态，订单流更新需要连续运行阶段处理。"""

    def openOrderEnd(self) -> None:
        """确认可见订单列表下载结束。"""
        self.mark("orders")

    def execDetails(self, reqId: int, contract: Contract, execution: Execution) -> None:
        """按稳定成交身份去重，保留原始时间和客户订单归属。"""
        if reqId != self.execution_request or execution.acctNumber != self.account:
            return
        self._save_execution(contract, execution)

    def _save_execution(self, contract, execution):
        """只保存完成账户及请求来源核对的成交，保留同一标识的经济冲突。"""
        record = {
            "exec_id": execution.execId,
            "order_ref": getattr(execution, "orderRef", ""),
            "order_id": execution.orderId,
            "client_id": execution.clientId,
            "perm_id": execution.permId,
            "contract": contract_record(contract),
            "side": execution.side,
            "quantity": finite(execution.shares),
            "price": finite(execution.price),
            "broker_time": execution.time,
        }
        if not execution.execId:
            self.fail("成交回报缺少 execId")
            return
        with self.condition:
            if (
                execution.execId in self.executions
                and self.executions[execution.execId] != record
            ):
                self.fail("同一 execId 出现冲突回报")
                return
            self.executions[execution.execId] = record

    def execDetailsEnd(self, reqId: int) -> None:
        """只接受本次执行查询的完成回调。"""
        with self.condition:
            if reqId == self.execution_request:
                self.mark("executions")


class ReadOnlyGateway(IbGateway):  # type: ignore[misc]  # 官方适配器尚无类型声明。
    """复用官方连接对象并在 Gateway 边界拒绝委托和撤单。"""

    def send_order(self, req: Any) -> str:
        """读取账户命令禁止下单。"""
        raise RuntimeError("只读 Gateway 禁止下单")

    def cancel_order(self, req: Any) -> None:
        """读取账户命令禁止撤单。"""
        raise RuntimeError("只读 Gateway 禁止撤单")


def disconnect_reader(api: Any, *, client: Any | None = None) -> None:
    """正常断开与对端先断都要等待读取结束，超时重试仍沿用原线程引用。"""
    if client is None:
        client = api.client
    if (reader := getattr(client, "reader", None)) is not None:
        api.retiring_reader = reader
    client.disconnect()
    reader = getattr(api, "retiring_reader", None)
    if reader is not None and reader.ident is not None:
        reader.join(timeout=5)
        if reader.is_alive():
            raise RuntimeError("IBKR 套接字读取线程未退出")
        api.retiring_reader = None


def read_broker_snapshot(
    config: IbkrConnectionConfig, timeout: float
) -> dict[str, Any]:
    """持有客户号后读取四类事实，失败时不返回部分成功结果。"""
    with connection_lock(config), account_subscription_lock(config):
        return _read_broker_snapshot(config, timeout)


def _read_broker_snapshot(
    config: IbkrConnectionConfig, timeout: float
) -> dict[str, Any]:
    """读取四类事实并关闭连接，失败时不返回部分成功结果。"""
    if not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise ValueError("timeout 必须在 (0, 300] 秒")
    if (config.environment is TradingEnvironment.PAPER) != config.account.startswith(
        "DU"
    ):
        raise ValueError("Paper/Live 模式与配置账户前缀不一致")
    started = datetime.now(UTC)
    deadline = time.monotonic() + timeout
    gateway = ReadOnlyGateway(EventEngine(), "IB")
    api = SnapshotApi(gateway, config)
    gateway.api = api

    def receive() -> None:
        """把解码线程异常转为主线程可观察的失败状态。"""
        try:
            api.client.connect(config.host, config.port, config.client_id)
            api.client.run()
        except Exception as exc:
            api.fail(f"IBKR 回调处理失败: {type(exc).__name__}")

    thread = threading.Thread(target=receive, name="ibkr-snapshot", daemon=True)
    try:
        thread.start()
        api.wait_for({"handshake", "identity"}, deadline)
        api.client.reqAccountUpdates(True, config.account)
        api.client.reqPositions()
        api.client.reqAllOpenOrders()
        execution_filter = ExecutionFilter()
        execution_filter.acctCode = config.account
        api.client.reqExecutions(api.execution_request, execution_filter)
        api.wait_for({"account", "positions", "orders", "executions"}, deadline)
        api.wait_for_portfolio(deadline)
        with api.condition:
            if api.failure or not api.client.isConnected():
                raise RuntimeError(api.failure or "快照提交前连接已关闭")
            values = dict(api.values)
            account = account_summary(values)
            return {
                "schema_version": "ibkr-snapshot-1.0",
                "state": "DISARMED",
                "environment": config.environment.value,
                "account_digest": config.account_digest,
                "client_id": config.client_id,
                "started_at": started.isoformat(),
                "completed_at": datetime.now(UTC).isoformat(),
                "scope": "visible_account_state_and_gateway_execution_window",
                "service_notifications": copy.deepcopy(api.service_notifications),
                "account": account,
                "account_values": values,
                "portfolio": copy.deepcopy(list(api.portfolio_values.values())),
                "positions": copy.deepcopy(list(api.positions.values())),
                "open_orders": copy.deepcopy(list(api.open_orders.values())),
                "executions": copy.deepcopy(list(api.executions.values())),
            }
    finally:
        disconnect_reader(api)
        if thread.ident is not None:
            thread.join(timeout=3)
            if thread.is_alive():
                raise RuntimeError("IBKR 读取线程未正常退出")


def collect_snapshot(
    mode: TradingEnvironment, timeout: float, profile_id: str | None = None
) -> dict[str, Any]:
    """在账户锁内读券商状态，先归档成交再发布完整快照。"""
    config = (
        connection_config(mode)
        if profile_id is None
        else connection_config(mode, profile_id)
    )
    directory = account_directory(config)
    with account_lock(directory):
        snapshot = read_broker_snapshot(config, timeout)
        added = archive_executions(directory, snapshot["executions"])
        path = directory / "snapshots" / f"{uuid4().hex}.json"
        publish_json(path, snapshot)
    return {
        "status": "snapshot_complete",
        "state": "DISARMED",
        "environment": mode.value,
        "account_digest": config.account_digest,
        "snapshot": str(path),
        "new_executions": added,
        "service_notifications": snapshot["service_notifications"],
        "counts": {
            key: len(snapshot[key])
            for key in ("positions", "open_orders", "executions")
        },
    }


class ProfileIdentityApi(SnapshotApi):
    """只从 Gateway 授权账户集合匹配档案冻结摘要，不自动选择首个账户。"""

    def __init__(
        self, gateway: IbGateway, config: IbkrConnectionConfig, expected_digest: str
    ) -> None:
        """保存期望摘要，账户号码只在当前进程内使用。"""
        super().__init__(gateway, config)
        self.expected_digest = expected_digest

    def managedAccounts(self, accountsList: str) -> None:
        """精确匹配唯一摘要并核对Paper/Live类型，失败不返回任何账户号码。"""
        import hashlib

        matches = [
            account
            for account in accountsList.split(",")
            if hashlib.sha256(account.encode()).hexdigest()[:20] == self.expected_digest
        ]
        if len(matches) != 1:
            self.fail("Gateway 授权账户集合与连接档案摘要不符或不唯一")
            return
        account = matches[0]
        if (self.config.environment is TradingEnvironment.PAPER) != account.startswith(
            "DU"
        ):
            self.fail("Gateway 实际账户类型与连接档案环境不符")
            return
        if not account.isalnum():
            self.fail("Gateway 返回的账户格式无效")
            return
        self.account = account
        self.mark("identity")


def identify_profile_account(
    profile_id: str, timeout: float = 20, env_output: Path | None = None
) -> dict[str, Any]:
    """只做API握手及账户摘要核验，可显式保存仅含账户路由变量的私有文件。

    此入口不提交用户名、密码、账户查询或订单。只有已完成官方登录的网关才会返回
    授权账户；失败不产生路由文件，文件已存在时要求内容完全一致。
    """
    from .connection_profiles import ConnectionProfiles, write_account_route

    if not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise ValueError("timeout 必须在 (0, 300] 秒")
    profile = ConnectionProfiles().get(profile_id)
    if profile.environment is not TradingEnvironment.PAPER:
        raise ValueError("账户路由发现入口仅允许Paper；Live须预先配置精确账户并验收")
    config = IbkrConnectionConfig(
        environment=profile.environment,
        host=profile.host,
        port=profile.port,
        client_id=profile.client_id,
        account="DUIDENTITY",
    )
    gateway = ReadOnlyGateway(EventEngine(), "IB")
    api = ProfileIdentityApi(gateway, config, profile.account_digest)
    gateway.api = api

    def receive() -> None:
        """把接收线程错误转换为不含券商原文的主线程失败。"""
        try:
            api.client.connect(config.host, config.port, config.client_id)
            api.client.run()
        except Exception as exc:
            api.fail(f"IBKR 身份握手失败: {type(exc).__name__}")

    thread = threading.Thread(target=receive, name="ibkr-profile-identity", daemon=True)
    with connection_lock(config):
        try:
            thread.start()
            api.wait_for({"handshake", "identity"}, time.monotonic() + timeout)
            if api.failure or not api.client.isConnected():
                raise RuntimeError(api.failure or "账户身份核验完成前连接已关闭")
            if env_output is not None:
                write_account_route(profile, api.account, Path(env_output))
            return {
                "status": "account_identity_verified",
                "state": "DISARMED",
                "scope": "api_handshake_and_account_digest_only",
                "profile_id": profile_id,
                "account_digest": profile.account_digest,
                "env_output": str(env_output) if env_output is not None else None,
            }
        finally:
            disconnect_reader(api)
            if thread.ident is not None:
                thread.join(timeout=3)
                if thread.is_alive():
                    raise RuntimeError("IBKR 身份握手线程未正常退出")
