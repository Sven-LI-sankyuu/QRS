"""通过鉴权回环 HTTP 实现 MT5 券商协议；读取有限重试，写入结果未知时熔断。"""

import hashlib
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import requests

from qrs.brokers.contracts import (
    BrokerAccountSnapshot,
    BrokerCapabilities,
    BrokerCurrencyQuote,
    BrokerHealth,
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerQuote,
    BrokerStatementEntry,
    BrokerSymbolSpec,
    HistoryClockGap,
    WriteNotAttempted,
    validate_interval,
    validate_order,
)

from .bridge_contract import (
    PROTOCOL_VERSION,
    TOKEN_HEADER,
    BridgeResponse,
    validate_bridge_url,
)
from .bridge_server import account_identity, write_digest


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
        conversion_symbols=None,
        expected_server=None,
        contract=None,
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
        self.identity = account_identity(expected_server, environment, login)
        self.contract = (
            self.managed_contract(contract) if contract is not None else None
        )
        self.account_sha256 = hashlib.sha256(self.identity.encode()).hexdigest()
        self.expected_server = expected_server
        self.environment = environment
        self.conversion_symbols = dict(conversion_symbols or {})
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
        if write:
            params = dict(
                version=PROTOCOL_VERSION,
                account=self.identity,
                magic=self.magic,
                request=params,
                contract=self.contract.model_dump(mode="json")
                if self.contract
                else None,
            )
            digest = write_digest(path, params)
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
                if write:
                    envelope = BridgeResponse.model_validate(response.json())
                    if (
                        envelope.magic != self.magic
                        or envelope.account_sha256 != self.account_sha256
                        or envelope.request_sha256 != digest
                    ):
                        raise ValueError("write_receipt_mismatch")
                    if (
                        envelope.phase == "not_submitted"
                        and response.status_code in {400, 403, 503}
                        and isinstance(envelope.result, dict)
                        and set(envelope.result) == {"error_code"}
                    ):
                        raise WriteNotAttempted(envelope.result["error_code"])
                    if envelope.phase != "returned" or response.status_code != 200:
                        raise requests.ConnectionError("write_outcome_unknown")
                if response.status_code >= 500:
                    raise requests.ConnectionError("bridge_unavailable")
                if (
                    response.status_code == 400
                    and path in {"/history/orders", "/history/deals"}
                    and not write
                ):
                    try:
                        envelope = BridgeResponse.model_validate(response.json())
                    except ValueError:
                        response.raise_for_status()
                        raise
                    if (
                        envelope.magic != self.magic
                        or envelope.account_sha256 != self.account_sha256
                    ):
                        raise PermissionError("bridge_magic_mismatch")
                    detail = envelope.result
                    if (
                        isinstance(detail, dict)
                        and set(detail) == {"error_code", "valid_from", "valid_until"}
                        and detail["error_code"] == "unverified_server_clock_interval"
                    ):
                        raise HistoryClockGap(
                            *(
                                datetime.fromisoformat(v)
                                for v in (
                                    params["start"],
                                    params["end_exclusive"],
                                    detail["valid_from"],
                                    detail["valid_until"],
                                )
                            )
                        )
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("bridge_invalid_http_status")
                envelope = BridgeResponse.model_validate(response.json())
                if (
                    envelope.magic != self.magic
                    or envelope.account_sha256 != self.account_sha256
                ):
                    raise PermissionError("bridge_magic_mismatch")
                self.failures, self.error_code = 0, None
                return envelope.result
            except WriteNotAttempted:
                raise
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
            except HistoryClockGap:
                # 请求越界只阻断这次对账，连接及已核实的快照仍然有效。
                raise
            except (ValueError, PermissionError):
                self.connected = False
                if write:
                    self.error_code = "write_outcome_unknown"
                    self.failures = self.threshold
                    raise BridgeTransportError(self.error_code, True) from None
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

    @staticmethod
    def managed_contract(contract):
        """单合约模拟只接受明确的手数、乘数、币种、填充方式与账户模式。"""
        spec = BrokerSymbolSpec.model_validate(contract)
        if (
            spec.volume_unit != "lot"
            or spec.currency != "USD"
            or not spec.filling_modes
        ):
            raise ValueError("MT5 受管模拟要求美元手数合约及支持的市价填充方式")
        return spec

    @staticmethod
    def configured_capabilities(mode="netting", *, managed=True):
        """市价按原票退出，持仓查询仍只代表策略范围。"""
        return BrokerCapabilities(
            account_mode=mode,
            order_types=("market",) if managed else ("market", "limit"),
            fractional=True,
            positions_scoped=True,
            exit_types=("market",),
            ticket_exit=True,
        )

    def capabilities(self):
        """根据真实账户保证金模式声明净额或对冲语义。"""
        return self.configured_capabilities(
            self.account_snapshot().account_mode, managed=self.contract is not None
        )

    def managed_inventory(self):
        """仅在逐票核实独立单品种账户后，允许受管路径使用整户事实。"""
        rows = self._rpc("/risk/inventory", {"verify": "ownership"})
        positions, orders = (
            self._position_rows(rows["positions"]),
            self._order_rows(rows["orders"]),
        )
        if (
            not self.contract
            or self.environment != "paper"
            or orders
            or len(positions) > 1
            or rows.get("owned") is not True
            or any(
                p.symbol != self.contract.symbol or p.quantity <= 0 for p in positions
            )
        ):
            raise PermissionError("MT5 账户存在无法控制的敞口或在途订单")
        return positions, orders

    def account_snapshot(self):
        """账户资金是整账户事实，持仓和订单按 magic 隔离。"""
        row = self._rpc("/account")
        if row["login"] != self.login or row["margin_mode"] not in {0, 1, 2}:
            raise PermissionError("MT5 账户身份或模式不符")
        if (
            self.expected_server is not None
            and row.get("server") != self.expected_server
        ):
            raise PermissionError("MT5 服务器与登记不符")
        if row["trade_mode"] not in ({0, 1} if self.environment == "paper" else {2}):
            raise PermissionError("MT5 账户环境不符")
        return BrokerAccountSnapshot(
            account_id=account_identity(row["server"], self.environment, row["login"]),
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
        spec = BrokerSymbolSpec(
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
        if self.contract and (
            spec != self.contract
            or account.currency != spec.currency
            or row.get("trade_mode") != 4
            or not row.get("order_mode", 0) & 1
        ):
            raise PermissionError("MT5 实际品种、账户或市价权限与冻结合约不符")
        return spec

    def initial_margin(self, symbol, side, quantity, price, account_currency):
        """按本次方向、手数和价格向原生终端取得账户币种保证金。"""
        row = self._rpc(
            "/margin",
            {
                "symbol": symbol,
                "side": side,
                "quantity": str(quantity),
                "price": str(price),
            },
        )
        amount = Decimal(row["amount"])
        if row["currency"] != account_currency or not amount.is_finite() or amount <= 0:
            raise ValueError("unverified_margin_requirement")
        return amount

    def currency_quote(self, base, counter):
        """读取清单指定的直接外汇对，核验券商回报中的基础币和计价币。"""
        symbol = self.conversion_symbols.get(f"{base}/{counter}")
        if not symbol:
            raise ValueError("unverified_currency_conversion")
        info = self._rpc("/symbol_info", {"symbol": symbol})
        if (info["currency_base"], info["currency_profit"]) != (base, counter):
            raise ValueError("unverified_currency_conversion")
        quote = self.latest_quote(symbol)
        return BrokerCurrencyQuote(
            base=base,
            counter=counter,
            symbol=symbol,
            bid=quote.bid,
            ask=quote.ask,
            observed_at=quote.observed_at,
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
        return self._position_rows(self._rpc("/positions"))

    def risk_inventory(self):
        """从未筛选的整账户记录核验所有仓位与在途委托的风险覆盖。"""
        rows = self._rpc("/risk/inventory")
        return self._position_rows(rows["positions"]), self._order_rows(rows["orders"])

    @staticmethod
    def _position_rows(rows):
        """保留每个仓位的原生票号和方向。"""
        return [
            BrokerPosition(
                position_id=str(r["ticket"]),
                symbol=r["symbol"],
                quantity=Decimal(str(r["volume"])) * (1 if r["type"] == 0 else -1),
                average_price=str(r["price_open"]),
                unrealized_pnl=str(r["profit"]),
            )
            for r in rows
        ]

    def open_orders(self):
        """支持范围内的原生限价委托规范化，未知类型明确失败。"""
        return self._order_rows(self._rpc("/orders"))

    @staticmethod
    def _order_rows(rows):
        """将支持的委托类型转换成统一的数量及剩余量。"""
        result = []
        for row in rows:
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

    def order_status(self, order_id, request):
        """以本次连接的核账起点和原客户号回查，缺少终态证据保持待核。"""
        if not hasattr(self, "history_start"):
            raise ValueError("缺少 MT5 原单历史覆盖起点")
        result = self.lookup_submission(
            request, self.history_start, datetime.now(UTC) + timedelta(microseconds=1)
        )
        if not result or result.order_id != order_id:
            raise ValueError("MT5 原单缺失或票号不符")
        return result

    def lookup_submission(self, request, start, end):
        """以当前及历史委托核对原客户身份，成交量和价格必须能逐笔对上。"""
        validate_interval(start, end)
        interval = {"start": start.isoformat(), "end_exclusive": end.isoformat()}
        history = self._rpc("/history/orders", interval)
        current = self._rpc("/orders")
        deals = self._rpc("/history/deals", interval)
        matched = [
            r for r in (*current, *history) if r["comment"] == request.client_order_id
        ]
        if not matched:
            return None
        tickets = {r["ticket"] for r in matched}
        if len(tickets) != 1 or min(tickets) <= 0:
            raise ValueError("原订单身份对应多个或无效票号")
        native_type = {
            ("market", "buy"): 0,
            ("market", "sell"): 1,
            ("limit", "buy"): 2,
            ("limit", "sell"): 3,
        }
        for row in matched:
            created = datetime.fromtimestamp(row["time_setup_msc"] / 1000, UTC)
            if not (
                start <= created < end
                and row["symbol"] == request.symbol
                and row["type"] == native_type[(request.order_type, request.side)]
                and row["type_time"] == {"gtc": 0, "day": 1}[request.time_in_force]
                and Decimal(str(row["volume_initial"])) == request.quantity
                and (
                    request.limit_price is None
                    or Decimal(str(row["price_open"])) == request.limit_price
                )
                and (
                    not request.reduce_only
                    or str(row["position_id"]) == request.position_id
                )
            ):
                raise ValueError("券商原订单与账户账本不符")
        row = matched[-1]
        states = {
            1: "open",
            2: "canceled",
            3: "partially_filled",
            4: "filled",
            5: "rejected",
            6: "canceled",
        }
        state = states.get(row["state"])
        if state is None:
            raise ValueError("券商状态仍待确认")
        fills = [
            r for r in deals if r.get("order") == row["ticket"] and r["type"] in {0, 1}
        ]
        if len({r["ticket"] for r in fills}) != len(fills) or any(
            r["symbol"] != request.symbol
            or r["type"] != (0 if request.side == "buy" else 1)
            or Decimal(str(r["volume"])) <= 0
            or Decimal(str(r["price"])) <= 0
            for r in fills
        ):
            raise ValueError("原订单成交身份或交易方向不符")
        quantity = sum((Decimal(str(r["volume"])) for r in fills), Decimal(0))
        if (
            quantity != request.quantity - Decimal(str(row["volume_current"]))
            or (state == "filled" and quantity != request.quantity)
            or (state == "partially_filled" and not 0 < quantity < request.quantity)
            or (state in {"open", "rejected"} and quantity != 0)
        ):
            raise ValueError("券商成交与订单状态尚未核平")
        cost = sum(Decimal(str(r["price"])) * Decimal(str(r["volume"])) for r in fills)
        return BrokerOrderStatus(
            order_id=str(row["ticket"]),
            request=request,
            state=state,
            filled_quantity=quantity,
            average_price=cost / quantity if quantity else None,
            broker_status=str(row["state"]),
            submitted_at=created,
        )

    def submit_order(self, request):
        """无账户回调的直接调用仍使用相同协议。"""
        return self.submit_checked(request, lambda: True)

    def submit_checked(self, request, ready):
        """客户端和服务端双重校验，自动交易权限必须分别授权。"""
        if request.order_type == "stop" or request.replaces_order_id is not None:
            raise ValueError("unsupported_order_capability")
        if not self.connected or not self.allow_orders:
            raise PermissionError("MT5 未连接或处于 observation_only")
        if len(request.client_order_id) > 31 or not request.client_order_id.isascii():
            raise WriteNotAttempted("MT5 客户订单身份最多 31 个 ASCII 字符")
        if request.condition or request.arca_session:
            raise WriteNotAttempted("unsupported_order_condition")
        try:
            spec = self.symbol_spec(request.symbol)
            if self.contract:
                positions, _ = self.managed_inventory()
        except (
            ValueError,
            PermissionError,
            ConnectionError,
            requests.RequestException,
        ) as exc:
            raise WriteNotAttempted("MT5 发送前账户或合约复核失败") from exc
        validate_order(request, spec)
        if self.contract:
            if (
                request.order_type != "market"
                or not request.submit_before
                or (request.side == "sell") != request.reduce_only
                or (
                    request.reduce_only
                    and (
                        not positions or request.position_id != positions[0].position_id
                    )
                )
                or (not request.reduce_only and (positions or request.position_id))
            ):
                raise WriteNotAttempted("unsupported_managed_order")
        payload = request.model_dump(
            mode="json", exclude={"stop_price", "replaces_order_id"}
        )
        payload.setdefault("submit_before", None)
        if not ready():
            raise WriteNotAttempted("order_expired_or_condition_unavailable")
        row = self._rpc("/order/send", payload, write=True)
        code = row.get("retcode") if isinstance(row, dict) else None
        if code not in {
            10004,
            10006,
            10007,
            10008,
            10009,
            10010,
            10013,
            10014,
            10015,
            10016,
            10017,
            10018,
            10019,
            10020,
            10021,
            10022,
            10024,
            10026,
            10027,
            10030,
            10033,
            10034,
            10035,
            10036,
            10038,
            10040,
        } or (
            code in {10008, 10009, 10010}
            and (
                type(row.get("order")) is not int
                or row["order"] <= 0
                or (
                    code == 10009
                    and request.order_type == "market"
                    and Decimal(str(row.get("volume", 0))) != request.quantity
                )
                or (
                    code == 10010
                    and not 0 < Decimal(str(row.get("volume", 0))) < request.quantity
                )
            )
        ):
            self.failures, self.connected, self.error_code = (
                self.threshold,
                False,
                "write_outcome_unknown",
            )
            raise BridgeTransportError(self.error_code, True)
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
        """交易连接可以在停单时撤单，纯观察连接不允许写入。"""
        if not self.connected or not self.allow_orders:
            raise PermissionError("MT5 只读连接禁止撤单")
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
                    order_id=str(row["order"]) if fill and row.get("order") else None,
                    client_order_id=(row.get("comment") or None) if fill else None,
                    position_id=str(row["position_id"])
                    if fill and row.get("position_id")
                    else None,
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
