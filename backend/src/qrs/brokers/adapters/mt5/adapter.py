"""通过鉴权回环 HTTP 实现 MT5 券商协议；读取有限重试，写入结果未知时熔断。"""

import time
from datetime import UTC, datetime
from decimal import Decimal

import requests

from qrs.brokers.contracts import (
    BrokerAccountSnapshot,
    BrokerCapabilities,
    BrokerHealth,
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerQuote,
    BrokerStatementEntry,
    BrokerSymbolSpec,
    validate_interval,
    validate_order,
)

from .bridge_contract import TOKEN_HEADER, BridgeResponse, validate_bridge_url


class BridgeTransportError(ConnectionError):
    """携带脱敏故障类别和是否可能已经发送订单。"""

    def __init__(self, code, outcome_unknown=False):
        """保留结构化证据，原异常不进入对外文本。"""
        self.code, self.outcome_unknown = code, outcome_unknown
        super().__init__(code)


class MT5Broker:
    """一个适配器绑定一个 bridge 和部署 magic，不继承系统代理。"""

    adapter_id = "mt5"

    def __init__(
        self,
        bridge_url: str,
        token: str,
        magic: int,
        login: int,
        allow_orders=False,
        timeout_seconds=5,
        max_attempts=2,
        circuit_threshold=3,
        environment="paper",
        allow_live=False,
    ):
        """令牌只存在会话请求头；默认只读。"""
        self.url = validate_bridge_url(bridge_url)
        if (
            type(allow_live) is not bool
            or type(allow_orders) is not bool
            or environment not in {"paper", "live"}
            or (environment == "live" and not allow_live)
        ):
            raise ValueError("MT5 环境无效或实盘未授权")
        self.environment = environment
        if (
            type(magic) is not int
            or magic <= 0
            or type(login) is not int
            or login <= 0
            or len(token) < 24
            or timeout_seconds <= 0
            or not 1 <= max_attempts <= 3
            or circuit_threshold < 1
        ):
            raise ValueError("MT5 连接参数无效")
        self.magic, self.login, self.allow_orders = magic, login, allow_orders
        self.timeout, self.attempts, self.threshold = (
            timeout_seconds,
            max_attempts,
            circuit_threshold,
        )
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers[TOKEN_HEADER] = token
        self.failures, self.error_code, self.connected = 0, None, False

    def _rpc(self, path, params=None, write=False):
        """禁用重定向和隐式写重试，熔断只能由显式重新连接清除。"""
        if self.failures >= self.threshold:
            raise BridgeTransportError("circuit_open")
        for attempt in range(1 if write else self.attempts):
            try:
                response = self.session.request(
                    "POST" if write else "GET",
                    self.url + path,
                    json=params if write else None,
                    params=None if write else params,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
                if response.status_code >= 500:
                    raise requests.ConnectionError("bridge_unavailable")
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("bridge_invalid_http_status")
                envelope = BridgeResponse.model_validate(response.json())
                if envelope.magic != self.magic:
                    raise PermissionError("bridge_magic_mismatch")
                self.failures, self.error_code = 0, None
                return envelope.result
            except (requests.Timeout, requests.ConnectionError) as error:
                self.failures += 1
                self.error_code = (
                    "write_outcome_unknown" if write else type(error).__name__
                )
                if write:
                    self.failures = self.threshold
                if (
                    write
                    or attempt + 1 == self.attempts
                    or self.failures >= self.threshold
                ):
                    self.connected = False
                    raise BridgeTransportError(
                        self.error_code, outcome_unknown=write
                    ) from None
                time.sleep(0.05 * 2**attempt)
            except requests.HTTPError as error:
                self.connected = False
                self.error_code = f"http_{error.response.status_code}"
                raise
            except (ValueError, PermissionError):
                self.connected = False
                self.error_code = "bridge_contract_or_identity_invalid"
                self.failures = self.threshold
                raise

    def connect(self):
        """显式核验绑定账户，未知订单结果须先由操作者核对。"""
        if self.error_code == "write_outcome_unknown":
            raise BridgeTransportError(
                "write_outcome_unknown_requires_reconciliation", True
            )
        self.failures = 0
        self._rpc("/health")
        self.account_snapshot()
        self.connected = True

    def disconnect(self):
        """关闭本适配器连接池，不影响终端。"""
        self.session.close()
        self.connected = False

    def health(self):
        """健康输出不携带地址、令牌或原始异常。"""
        return BrokerHealth(
            healthy=self.connected and not self.failures,
            state="circuit_open"
            if self.failures >= self.threshold
            else "connected"
            if self.connected
            else "disconnected",
            error_code=self.error_code,
            consecutive_failures=self.failures,
        )

    def capabilities(self):
        """根据真实账户保证金模式声明净额或对冲语义。"""
        return BrokerCapabilities(
            account_mode=self.account_snapshot().account_mode,
            fractional=True,
            positions_scoped=True,
        )

    def account_snapshot(self):
        """账户资金是整账户事实，持仓和订单按 magic 隔离。"""
        row = self._rpc("/account")
        if row["login"] != self.login or row["margin_mode"] not in {0, 1, 2}:
            raise PermissionError("MT5 账户身份或模式不符")
        if row["trade_mode"] not in ({0, 1} if self.environment == "paper" else {2}):
            raise PermissionError("MT5 账户环境不符")
        return BrokerAccountSnapshot(
            account_id=str(self.login),
            currency=row["currency"],
            cash=str(row["balance"]),
            equity=str(row["equity"]),
            available_funds=str(row["margin_free"]),
            observed_at=datetime.now(UTC),
            account_mode="hedging" if row["margin_mode"] == 2 else "netting",
        )

    def symbol_spec(self, symbol):
        """每次重新读取真实步长、乘数和填充模式，避免使用过期缓存。"""
        row = self._rpc("/symbol_info", {"symbol": symbol})
        account = self.account_snapshot()
        modes = [
            value for flag, value in ((1, 0), (2, 1)) if row["filling_mode"] & flag
        ]
        if row["trade_exemode"] != 2:
            modes.append(2)
        return BrokerSymbolSpec(
            symbol=symbol,
            contract_size=str(row["trade_contract_size"]),
            volume_min=str(row["volume_min"]),
            volume_step=str(row["volume_step"]),
            price_tick=str(row["trade_tick_size"]),
            currency=row["currency_profit"],
            account_mode=account.account_mode,
            filling_modes=tuple(modes),
            volume_unit="lot",
        )

    def latest_quote(self, symbol):
        """保留 MT5 原生毫秒时间，不把获取时刻写成行情时间。"""
        row = self._rpc("/tick", {"symbol": symbol})
        return BrokerQuote(
            symbol=symbol,
            bid=str(row["bid"]),
            ask=str(row["ask"]),
            observed_at=datetime.fromtimestamp(row["time_msc"] / 1000, UTC),
        )

    def positions(self):
        """对冲账户逐票返回，净额账户由服务端核验完整归属。"""
        return [
            BrokerPosition(
                position_id=str(r["ticket"]),
                symbol=r["symbol"],
                quantity=Decimal(str(r["volume"])) * (1 if r["type"] == 0 else -1),
                average_price=str(r["price_open"]),
                unrealized_pnl=str(r["profit"]),
            )
            for r in self._rpc("/positions")
        ]

    def open_orders(self):
        """支持范围内的原生限价委托规范化，未知类型明确失败。"""
        result = []
        for row in self._rpc("/orders"):
            if row["type"] not in {2, 3}:
                raise ValueError("MT5 开放委托含未实现的订单类型")
            request = BrokerOrderRequest(
                client_order_id=row["comment"] or str(row["ticket"]),
                symbol=row["symbol"],
                side="buy" if row["type"] == 2 else "sell",
                quantity=str(row["volume_initial"]),
                order_type="limit",
                limit_price=str(row["price_open"]),
                time_in_force={0: "gtc", 1: "day"}[row["type_time"]],
            )
            filled = request.quantity - Decimal(str(row["volume_current"]))
            result.append(
                BrokerOrderStatus(
                    order_id=str(row["ticket"]),
                    request=request,
                    state="partially_filled" if filled else "open",
                    filled_quantity=filled,
                )
            )
        return result

    def submit_order(self, request):
        """客户端和服务端双重校验，自动交易权限必须分别授权。"""
        if not self.connected or not self.allow_orders:
            raise PermissionError("MT5 未连接或处于 observation_only")
        validate_order(request, self.symbol_spec(request.symbol))
        if len(request.client_order_id) > 31:
            raise ValueError("MT5 客户订单身份最多 31 字符")
        row = self._rpc("/order/send", request.model_dump(mode="json"), write=True)
        code = row["retcode"]
        state = {
            10008: "open",
            10009: "filled" if request.order_type == "market" else "open",
            10010: "partially_filled",
        }.get(code, "rejected")
        return BrokerOrderStatus(
            order_id=str(row["order"]),
            request=request,
            state=state,
            filled_quantity=str(row["volume"])
            if state in {"filled", "partially_filled"}
            else 0,
            average_price=str(row["price"])
            if state in {"filled", "partially_filled"}
            else None,
            broker_status=str(code),
        )

    def cancel_order(self, order_id):
        """撤单可在只读模式执行，服务端强制核对 magic。"""
        row = self._rpc("/order/cancel", {"order_id": int(order_id)}, write=True)
        if row["retcode"] != 10009:
            raise RuntimeError(f"MT5 cancel rejected: {row['retcode']}")

    def fetch_statement_entries(self, start, end_exclusive):
        """交易现金变化等于原生盈亏、佣金、费用和隔夜利息之和。"""
        validate_interval(start, end_exclusive)
        rows = self._rpc(
            "/history/deals",
            {"start": start.isoformat(), "end_exclusive": end_exclusive.isoformat()},
        )
        currency = self.account_snapshot().currency
        result = []
        for row in rows:
            at = datetime.fromtimestamp(row["time_msc"] / 1000, UTC)
            if not start <= at < end_exclusive:
                raise ValueError("MT5 返回区间外流水")
            pnl, commission, swap, fee = (
                Decimal(str(row[k])) for k in ("profit", "commission", "swap", "fee")
            )
            fill = row["type"] in {0, 1}
            result.append(
                BrokerStatementEntry(
                    entry_id=str(row["ticket"]),
                    occurred_at=at,
                    kind="fill"
                    if fill
                    else "cash"
                    if row["type"] in {2, 3}
                    else "adjustment",
                    currency=currency,
                    cash_amount=pnl + commission + swap + fee,
                    symbol=row["symbol"] or None,
                    quantity=Decimal(str(row["volume"]))
                    * (1 if row["type"] == 0 else -1)
                    if fill
                    else None,
                    price=str(row["price"]) if fill else None,
                    commission=-commission - fee,
                    swap=swap,
                    realized_pnl=pnl if fill else None,
                    source="mt5_account" if row["magic"] == 0 else "mt5",
                )
            )
        return result
