"""使用既有供应商传输策略连接 Alpaca Trading API，查询分页且写请求不重试。"""

from datetime import UTC, datetime, time
from decimal import Decimal
from urllib.parse import quote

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
from qrs.config import Settings
from qrs.data.transport.transport_policy import build_http_session


class AlpacaBroker:
    """默认模拟端点；实盘须显式授权，密钥仅绑定本适配器会话。"""

    adapter_id = "alpaca"

    def __init__(
        self,
        settings: Settings,
        api_key: str,
        api_secret: str,
        environment="paper",
        allow_live=False,
    ):
        """拒绝未知环境和未授权实盘，禁止任意主机覆盖。"""
        if (
            type(allow_live) is not bool
            or environment not in {"paper", "live"}
            or (environment == "live" and not allow_live)
        ):
            raise ValueError("Alpaca 环境无效或实盘未授权")
        if not api_key or not api_secret:
            raise ValueError("Alpaca 凭据缺失")
        self.base_url = (
            "https://paper-api.alpaca.markets"
            if environment == "paper"
            else "https://api.alpaca.markets"
        )
        self.session = build_http_session("alpaca", settings)
        self.session.headers.update(
            {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
        )
        self.connected = False

    def _request(self, method, path, **kwargs):
        """委托已核验域名的共享限流会话，不把错误内容写入健康信息。"""
        response = self.session.request(
            method, self.base_url + path, allow_redirects=False, **kwargs
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise ValueError("Alpaca 不接受重定向")
        return response.json() if response.content else None

    def connect(self):
        """核验账户可读后建立会话。"""
        self.account_snapshot()
        self.connected = True

    def disconnect(self):
        """释放 HTTP 连接池。"""
        self.session.close()
        self.connected = False

    def health(self):
        """只报告已核验连接状态。"""
        return BrokerHealth(
            healthy=self.connected,
            state="connected" if self.connected else "disconnected",
        )

    def capabilities(self):
        """当前适配器开放整数美股订单及完整账户流水。"""
        return BrokerCapabilities()

    def symbol_spec(self, symbol):
        """核验资产可交易性，整数股和美股价格步长由真实报价决定。"""
        asset = self._request("GET", "/v2/assets/" + quote(symbol, safe=""))
        if (
            asset["class"] != "us_equity"
            or not asset["tradable"]
            or asset["status"] != "active"
        ):
            raise ValueError("Alpaca 标的未实现或不可交易")
        tick = (
            Decimal("0.01") if self.latest_quote(symbol).ask >= 1 else Decimal("0.0001")
        )
        return BrokerSymbolSpec(
            symbol=symbol,
            contract_size=1,
            volume_min=1,
            volume_step=1,
            price_tick=tick,
            currency="USD",
        )

    def latest_quote(self, symbol):
        """读取最新实际双边报价，缺项及零价由模型拒绝。"""
        response = self.session.get(
            "https://data.alpaca.markets/v2/stocks/"
            + quote(symbol, safe="")
            + "/quotes/latest",
            allow_redirects=False,
        )
        response.raise_for_status()
        row = response.json()["quote"]
        return BrokerQuote(
            symbol=symbol, bid=row["bp"], ask=row["ap"], observed_at=row["t"]
        )

    def account_snapshot(self):
        """读取账户真实现金、净资产与购买力。"""
        row = self._request("GET", "/v2/account")
        return BrokerAccountSnapshot(
            account_id=row["id"],
            currency=row["currency"],
            cash=row["cash"],
            equity=row["equity"],
            available_funds=row["buying_power"],
            observed_at=datetime.now(UTC),
        )

    def positions(self):
        """保留券商带符号净持仓。"""
        return [
            BrokerPosition(
                position_id=r["asset_id"],
                symbol=r["symbol"],
                quantity=r["qty"],
                average_price=r["avg_entry_price"],
                unrealized_pnl=r["unrealized_pl"],
            )
            for r in self._request("GET", "/v2/positions")
        ]

    def _order(self, row):
        """未知订单类型或状态明确失败，避免错误投影。"""
        states = {
            "new": "open",
            "accepted": "open",
            "pending_new": "open",
            "pending_cancel": "open",
            "pending_replace": "open",
            "accepted_for_bidding": "open",
            "partially_filled": "partially_filled",
            "filled": "filled",
            "canceled": "canceled",
            "expired": "canceled",
            "rejected": "rejected",
            "done_for_day": "open",
        }
        request = BrokerOrderRequest(
            client_order_id=row["client_order_id"],
            symbol=row["symbol"],
            side=row["side"],
            quantity=row["qty"],
            order_type=row["type"],
            limit_price=row["limit_price"],
            time_in_force=row["time_in_force"],
        )
        return BrokerOrderStatus(
            order_id=row["id"],
            request=request,
            state=states[row["status"]],
            filled_quantity=row["filled_qty"],
            average_price=row["filled_avg_price"],
            broker_status=row["status"],
        )

    def open_orders(self):
        """分页读取全部开放委托，无法无损推进的边界明确失败。"""
        result, after = [], None
        while True:
            params = dict(status="open", limit=500, direction="asc", nested=False)
            if after:
                params["after"] = after
            rows = self._request("GET", "/v2/orders", params=params)
            result.extend(self._order(r) for r in rows)
            if len(rows) < 500:
                return result
            cursor = rows[-1]["submitted_at"]
            if cursor == after or rows[-2]["submitted_at"] == cursor:
                raise ValueError("Alpaca 委托分页时间边界不唯一")
            after = cursor

    def submit_order(self, request):
        """只发送一次下单请求；不支持的减仓语义明确拒绝。"""
        if request.order_type == "stop" or request.replaces_order_id is not None:
            raise ValueError("unsupported_order_capability")
        if not self.connected:
            raise RuntimeError("Alpaca 未连接")
        validate_order(request, self.symbol_spec(request.symbol))
        if request.reduce_only or request.position_id is not None:
            raise ValueError("Alpaca 未提供原子 reduce_only 或独立仓位订单")
        body = request.model_dump(
            mode="json",
            exclude={"reduce_only", "position_id", "order_type"},
            exclude_none=True,
        )
        body["type"] = request.order_type
        body["qty"] = body.pop("quantity")
        return self._order(self._request("POST", "/v2/orders", json=body))

    def cancel_order(self, order_id):
        """按券商订单编号撤单，错误继续暴露。"""
        self._request("DELETE", "/v2/orders/" + quote(order_id, safe=""))

    def fetch_statement_entries(self, start, end_exclusive):
        """按活动 ID 翻页，保留成交和全部非成交净现金事件。"""
        validate_interval(start, end_exclusive)
        result, cursor, seen = [], None, set()
        while True:
            params = dict(
                after=start.isoformat(),
                until=end_exclusive.isoformat(),
                direction="asc",
                page_size=100,
            )
            if cursor:
                params["page_token"] = cursor
            rows = self._request("GET", "/v2/account/activities", params=params)
            for row in rows:
                if row["id"] in seen:
                    raise ValueError("Alpaca 流水分页重复")
                seen.add(row["id"])
                at = (
                    datetime.fromisoformat(row["transaction_time"])
                    if row.get("transaction_time")
                    else datetime.combine(
                        datetime.fromisoformat(row["date"]).date(), time(), UTC
                    )
                )
                if not start <= at < end_exclusive:
                    continue
                fill = row["activity_type"] == "FILL"
                quantity = (
                    Decimal(row["qty"]) * (1 if row["side"] == "buy" else -1)
                    if fill
                    else None
                )
                amount = (
                    -quantity * Decimal(row["price"])
                    if fill
                    else Decimal(row["net_amount"])
                )
                kind = (
                    "fill"
                    if fill
                    else {
                        "DIV": "dividend",
                        "INT": "interest",
                        "FEE": "fee",
                        "CSD": "cash",
                        "CSW": "cash",
                    }.get(row["activity_type"], "adjustment")
                )
                result.append(
                    BrokerStatementEntry(
                        entry_id=row["id"],
                        occurred_at=at,
                        kind=kind,
                        currency="USD",
                        cash_amount=amount,
                        notional=abs(amount) if fill else None,
                        symbol=row.get("symbol"),
                        quantity=quantity,
                        price=row.get("price") if fill else None,
                        source="alpaca",
                    )
                )
            if len(rows) < 100:
                return result
            cursor = rows[-1]["id"]
