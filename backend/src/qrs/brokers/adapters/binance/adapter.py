"""隔离现货环境，使用限流会话签名。交易请求只允许显式授权的测试网。"""

import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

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
from qrs.data.instruments.binance import BinanceInstrument
from qrs.data.transport.transport_policy import build_http_session


def _time(value):
    """接口时间戳按毫秒解释，保留 UTC。"""
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(value))


class BinanceBroker:
    """只管理清单声明的 USDT 现货交易对，账户存在范围外非零资产时拒绝不完整估值。"""

    adapter_id = "binance"

    def __init__(
        self,
        *,
        settings,
        api_key,
        api_secret,
        environment,
        account_id,
        product,
        instruments,
        allow_orders=False,
        testnet_authorized=False,
    ):
        """清单须明确环境及账户，禁止替换网址或将实盘连接升级为发送者。"""
        if (
            environment not in {"paper", "live"}
            or product != "spot"
            or not api_key
            or not api_secret
            or not str(account_id).isdigit()
        ):
            raise ValueError("Binance 需要独立的现货环境、账户及凭据")
        if environment == "live" and (allow_orders or testnet_authorized):
            raise PermissionError("Binance 实盘仅允许只读")
        self.environment = environment
        self.can_write = (
            environment == "paper"
            and allow_orders is True
            and testnet_authorized is True
        )
        self.account_id = str(account_id)
        self._key, self._secret = api_key, api_secret.encode()
        self.session = build_http_session("binance", settings)
        rules = [BinanceInstrument.model_validate(i) for i in instruments]
        self.rules = {r.identity: r for r in rules}
        if (
            not rules
            or len(self.rules) != len(rules)
            or any(r.product != product for r in rules)
        ):
            raise ValueError("Binance 现货资产范围错误")
        self.connected = False
        self.owned = set()

    def _request(self, method, endpoint, *, signed=True, **params):
        """签名请求禁止重定向，失败只保留错误代码，不传播带签名的请求地址。"""
        if method != "GET" and (
            not self.connected
            or not self.can_write
            or self.environment != "paper"
            or not signed
            or (method, endpoint)
            not in {("POST", "order/test"), ("POST", "order"), ("DELETE", "order")}
        ):
            raise PermissionError("Binance 指令未授权")
        host = (
            "testnet.binance.vision"
            if self.environment == "paper"
            else "api.binance.com"
        )
        headers = {}
        if signed:
            params["timestamp"] = int(datetime.now(UTC).timestamp() * 1000)
            params["signature"] = hmac.new(
                self._secret, urlencode(params).encode(), hashlib.sha256
            ).hexdigest()
            headers["X-MBX-APIKEY"] = self._key
        try:
            response = self.session.request(
                method,
                f"https://{host}/api/v3/{endpoint}",
                params=params,
                headers=headers,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise RuntimeError(f"Binance 请求未确认 HTTP {response.status_code}")
            return response.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError("Binance 传输或响应未确认") from None

    def connect(self):
        """先核对规格、账户归属、估值与在途单，失败不建立发送权限。"""
        self.connected = False
        for rule in self.rules.values():
            self._verify(rule)
        self.account_snapshot()
        self.open_orders()
        self.connected = True

    def disconnect(self):
        """关闭连接并丢弃会话内的已核验委托。"""
        self.connected = False
        self.owned.clear()
        self.session.close()

    def health(self):
        """报告最近连接核验状态。"""
        return BrokerHealth(
            healthy=self.connected,
            state="connected" if self.connected else "disconnected",
        )

    def capabilities(self):
        """仅在测试网获准时声明限价能力，现货成交查询不覆盖充值提现。"""
        return self.configured_capabilities(self.can_write)

    @staticmethod
    def configured_capabilities(can_write):
        """发布预检和实际会话共用同一现货订单合同。"""
        return BrokerCapabilities(
            fractional=True,
            order_types=("limit",) if can_write else (),
            statements=True,
        )

    def _verify(self, rule):
        """拒绝已变化的交易过滤器和交易状态。"""
        (row,) = self._request("GET", "exchangeInfo", signed=False, symbol=rule.pair)[
            "symbols"
        ]
        current = BinanceInstrument.from_exchange(
            row, product="spot", revision=rule.revision, effective_at=rule.effective_at
        )
        if current != rule or rule.effective_at > datetime.now(UTC):
            raise ValueError("Binance 现行规格与冻结版本不同")
        if "LIMIT" not in row["orderTypes"]:
            raise ValueError("缺少限价能力")

    def symbol_spec(self, symbol):
        """按产品完整身份查找冻结规格。"""
        return BrokerSymbolSpec.from_binance(self.rules[symbol])

    def latest_quote(self, symbol):
        """使用本地接收时刻标记真实双边报价，不用 K 线构造报价。"""
        pair = self.rules[symbol].pair
        r = self._request("GET", "ticker/bookTicker", signed=False, symbol=pair)
        if r["symbol"] != pair:
            raise ValueError("返回了其他交易对报价")
        return BrokerQuote(
            symbol=symbol,
            bid=r["bidPrice"],
            ask=r["askPrice"],
            observed_at=datetime.now(UTC),
        )

    def _balances(self, *, available_only=False):
        """整账户以可卖价估值。未知成本不写零，冻结数量计入资产。"""
        data = self._request("GET", "account")
        if (
            str(data["uid"]) != self.account_id
            or self.can_write
            and data["canTrade"] is not True
        ):
            raise ValueError("现货账户身份或权限不符")
        balances = {
            r["asset"]: (Decimal(r["free"]), Decimal(r["locked"]))
            for r in data["balances"]
        }
        if len(balances) != len(data["balances"]) or any(
            not v.is_finite() or v < 0 for pair in balances.values() for v in pair
        ):
            raise ValueError("重复或非法资产余额")
        free, locked = balances.pop("USDT")
        positions = []
        for symbol, rule in self.rules.items():
            pair = balances.pop(rule.base, (Decimal(0), Decimal(0)))
            amount = pair[0] if available_only else sum(pair)
            if amount:
                quote = self.latest_quote(symbol)
                positions.append(
                    BrokerPosition(
                        position_id=symbol,
                        symbol=symbol,
                        quantity=amount,
                        average_price=None,
                        market_price=quote.bid,
                        market_value=quote.bid * amount,
                        valuation_at=quote.observed_at,
                        valuation_currency="USDT",
                    )
                )
        if any(any(pair) for pair in balances.values()):
            raise ValueError("现货账户有未纳入估值的非零资产")
        return free, locked, positions

    def account_snapshot(self):
        """冻结余额计入权益，只有自由现金用于新买入。"""
        free, locked, positions = self._balances()
        return BrokerAccountSnapshot(
            account_id=self.account_id,
            currency="USDT",
            cash=free + locked,
            equity=free + locked + sum(p.market_value for p in positions),
            available_funds=free,
            observed_at=datetime.now(UTC),
        )

    def positions(self):
        """返回资产数量及独立估值。"""
        return self._balances()[2]

    def _status(self, row, request=None):
        """核实交易对、买卖、限价和客户号，未知委托状态保留停单。"""
        symbol = "BINANCE:spot:" + row["symbol"]
        if (
            symbol not in self.rules
            or row["type"] != "LIMIT"
            or row["timeInForce"] != "GTC"
        ):
            raise ValueError("现货委托超出已验证能力")
        states = {
            "NEW": "open",
            "PARTIALLY_FILLED": "partially_filled",
            "FILLED": "filled",
            "CANCELED": "canceled",
            "REJECTED": "rejected",
            "EXPIRED": "canceled",
            "EXPIRED_IN_MATCH": "canceled",
        }
        parsed = BrokerOrderRequest(
            symbol=symbol,
            quantity=row["origQty"],
            limit_price=row["price"],
            order_type="limit",
            client_order_id=row.get("origClientOrderId", row["clientOrderId"]),
            side=row["side"].lower(),
            time_in_force="gtc",
            reduce_only=row["side"] == "SELL",
        )
        if request is not None:
            if request.model_copy(update={"submit_before": None}) != parsed:
                raise ValueError("Binance 原委托条款不符")
            parsed = request
        filled = Decimal(row["executedQty"])
        if (
            not filled.is_finite()
            or not 0 <= filled <= parsed.quantity
            or (row["status"] == "FILLED") != (filled == parsed.quantity)
            or row["status"] == "PARTIALLY_FILLED"
            and not filled
            or row["status"] in {"NEW", "REJECTED"}
            and filled
        ):
            raise ValueError("累计成交与订单数量不符")
        return BrokerOrderStatus(
            order_id=f"{row['symbol']}:{row['orderId']}",
            request=parsed,
            state=states[row["status"]],
            filled_quantity=filled,
            average_price=Decimal(row["cummulativeQuoteQty"]) / filled
            if filled
            else None,
            submitted_at=_time(row.get("time", row.get("transactTime"))),
            broker_status=row["status"],
        )

    def open_orders(self):
        """核对整账户挂单，不忽略范围外委托。"""
        return [self._status(row) for row in self._request("GET", "openOrders")]

    def submit_order(self, request):
        """发送一次已授权的测试网限价单，失败交由账户持久账本查原单。"""
        return self.submit_checked(request, lambda: True)

    def submit_checked(self, request, ready):
        """交易所预检不授予发送权，正式委托前重读本机限制与提交期限。"""
        if not self.can_write or not self.connected:
            raise PermissionError("交易发送未授权")
        if (
            request.order_type != "limit"
            or request.condition is not None
            or request.arca_session is not None
            or request.time_in_force != "gtc"
            or request.reduce_only != (request.side == "sell")
            or request.position_id
            or request.replaces_order_id
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", request.client_order_id)
        ):
            raise ValueError("现货订单条款不受支持")
        rule = self.rules[request.symbol]
        self._verify(rule)
        validate_order(request, self.symbol_spec(request.symbol), at=datetime.now(UTC))
        free, _, positions = self._balances(available_only=True)
        if request.side == "sell" and not any(
            p.symbol == request.symbol and p.quantity >= request.quantity
            for p in positions
        ):
            raise ValueError("现货卖出超过可用数量")
        if request.side == "buy" and request.quantity * request.limit_price > free:
            raise ValueError("现货买入超过可用资金")
        terms = dict(
            symbol=rule.pair,
            type="LIMIT",
            side=request.side.upper(),
            timeInForce="GTC",
            price=format(request.limit_price, "f"),
            quantity=format(request.quantity, "f"),
            newClientOrderId=request.client_order_id,
            newOrderRespType="RESULT",
        )
        if self._request("POST", "order/test", **terms) != {}:
            raise RuntimeError("测试网限价委托预检未确认")
        if (
            request.submit_before and datetime.now(UTC) >= request.submit_before
        ) or not ready():
            return BrokerOrderStatus(
                order_id="retired:" + request.client_order_id,
                request=request,
                state="canceled",
                broker_status="not_submitted",
            )
        result = self._status(self._request("POST", "order", **terms), request)
        self.owned.add(result.order_id)
        return result

    def order_status(self, order_id, request):
        """只恢复精确订单号和相同客户条款。"""
        pair, number = order_id.split(":")
        if self.rules[request.symbol].pair != pair:
            raise ValueError("委托市场不符")
        result = self._status(
            self._request("GET", "order", symbol=pair, orderId=int(number)), request
        )
        if result.order_id != order_id:
            raise ValueError("委托号不一致")
        self.owned.add(order_id)
        return result

    def lookup_submission(self, request, start, end):
        """超时按原客户号查询，查不到仍保留未知状态，不重新发送。"""
        result = self._status(
            self._request(
                "GET",
                "order",
                symbol=self.rules[request.symbol].pair,
                origClientOrderId=request.client_order_id,
            ),
            request,
        )
        if not start - timedelta(milliseconds=1) <= result.submitted_at <= end:
            raise ValueError("查到的同名委托不属于当前提交窗口")
        self.owned.add(result.order_id)
        return result

    def cancel_order(self, order_id):
        """只允许撤销本会话登记或从持久账本核验的测试网原单。"""
        if not self.can_write or not self.connected or order_id not in self.owned:
            raise PermissionError("未授权撤单或未核实归属")
        pair, number = order_id.split(":")
        row = self._request("DELETE", "order", symbol=pair, orderId=int(number))
        if (
            row["symbol"] != pair
            or str(row["orderId"]) != number
            or row["status"] != "CANCELED"
        ):
            raise RuntimeError("撤单结果未确认")

    def fetch_statement_entries(self, start, end_exclusive):
        """按交易对和时间窗读取真实成交。非计价币手续费保留原币，不能重复扣除。"""
        validate_interval(start, end_exclusive)
        seen = {}
        for symbol, rule in self.rules.items():
            left = int(start.timestamp() * 1000)
            stop = int(end_exclusive.timestamp() * 1000) + 1
            while left < stop:
                right = min(left + 86400000, stop)
                while True:
                    batch = self._request(
                        "GET",
                        "myTrades",
                        symbol=rule.pair,
                        startTime=left,
                        endTime=right - 1,
                        limit=1000,
                    )
                    if len(batch) < 1000:
                        break
                    if right - left <= 1:
                        raise ValueError("同毫秒成交超过分页覆盖，不能证明流水完整")
                    right = left + (right - left) // 2
                for row in batch:
                    if row["symbol"] != rule.pair or not left <= row["time"] < right:
                        raise ValueError("成交超出声明范围")
                    at = _time(row["time"])
                    if not start <= at < end_exclusive:
                        continue
                    ticket = f"{rule.pair}:{row['orderId']}"
                    key = f"{symbol}:{row['id']}"
                    fee = Decimal(row["commission"])
                    if (
                        type(row["isBuyer"]) is not bool
                        or not fee.is_finite()
                        or fee < 0
                    ):
                        raise ValueError("成交方向或手续费无效")
                    currency = row["commissionAsset"]
                    sign = 1 if row["isBuyer"] else -1
                    amount = Decimal(row["quoteQty"])
                    quote_fee = fee if currency == "USDT" else Decimal(0)
                    entries = [
                        BrokerStatementEntry(
                            entry_id=key,
                            occurred_at=at,
                            kind="fill",
                            symbol=symbol,
                            order_id=ticket,
                            source="binance_spot_myTrades",
                            currency="USDT",
                            quantity=sign * Decimal(row["qty"]),
                            price=row["price"],
                            cash_amount=-sign * amount - quote_fee,
                            notional=amount,
                            commission=quote_fee,
                        )
                    ]
                    if fee and currency != "USDT":
                        entries.append(
                            BrokerStatementEntry(
                                entry_id=key + ":fee",
                                occurred_at=at,
                                kind="fee",
                                symbol=symbol,
                                order_id=ticket,
                                source="binance_spot_myTrades",
                                currency=currency,
                                cash_amount=-fee,
                                linked_entry_id=key,
                            )
                        )
                    for entry in entries:
                        if seen.setdefault(entry.entry_id, entry) != entry:
                            raise ValueError("相同成交身份内容冲突")
                left = right
        return sorted(seen.values(), key=lambda x: (x.occurred_at, x.entry_id))
