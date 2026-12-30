"""使用既有供应商传输策略连接 Alpaca Trading API，查询分页且写请求不重试。"""

from datetime import UTC, datetime, time
from decimal import Decimal
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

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
    QuoteUnavailable,
    WriteNotAttempted,
    validate_interval,
    validate_order,
)
from qrs.config import Settings
from qrs.data.transport.transport_policy import build_http_session


class _OrderExpired(Exception):
    """报价或授权在限流期间失效，订单尚未进入网络。"""


class OvernightPaper(BaseModel):
    """限定某个美东夜间的模拟限价执行。指示报价单独标识，不宣称可成交。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    start: AwareDatetime
    end: AwareDatetime
    symbols: tuple[str, ...]
    max_quantity: int = Field(gt=0)
    max_fraction: Decimal = Field(gt=0, le=1)
    max_age: float = Field(gt=0)
    feed: str

    @model_validator(mode="after")
    def valid(self):
        """不可跨场次，不能把延迟行情或普通时段当作夜盘。"""
        from datetime import timedelta

        eastern = ZoneInfo("America/New_York")
        start = self.start.astimezone(eastern)
        day = (start + timedelta(hours=4)).date()
        if (
            self.feed not in {"overnight", "boats"}
            or not self.symbols
            or len(set(self.symbols)) != len(self.symbols)
            or day.weekday() >= 5
            or not datetime.combine(day - timedelta(days=1), time(20), eastern)
            <= self.start
            < self.end
            <= datetime.combine(day, time(4), eastern)
        ):
            raise ValueError("Alpaca 夜盘时段或行情来源无效")
        return self


class AlpacaBroker:
    """默认模拟端点；实盘须显式授权，密钥仅绑定本适配器会话。"""

    adapter_id = "alpaca"
    _account_id: str | None = None

    def __init__(
        self,
        settings: Settings,
        api_key: str,
        api_secret: str,
        environment="paper",
        allow_live=False,
        overnight=None,
        allow_orders=True,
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
        self.overnight = (
            OvernightPaper.model_validate(overnight) if overnight is not None else None
        )
        if self.overnight and environment != "paper":
            raise ValueError("夜间适配仅开放独立模拟账户")
        self.environment = environment
        self.require_open_session = False
        self.allow_orders = allow_orders is True
        self.session = build_http_session("alpaca", settings)
        self.session.headers.update(
            {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}
        )
        self.connected = False
        self._account_id = None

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
        account = self.account_snapshot()
        if self.overnight:
            self._permissions()
            for symbol in self.overnight.symbols:
                self.symbol_spec(symbol)
        self._account_id = account.account_id
        self.connected = True

    def risk_day(self, moment, timezone):
        """美东晚上八点开始归入下一交易日，午夜不二次重置基线。"""
        from datetime import timedelta

        if not self.overnight:
            return moment.astimezone(timezone).date()
        return (
            moment.astimezone(ZoneInfo("America/New_York")) + timedelta(hours=4)
        ).date()

    def daily_execution_start(self, moment, timezone):
        """夜间跨过自然日时仍统计当晚已成交的买单。"""
        from datetime import timedelta

        local = moment.astimezone(timezone)
        if not self.overnight:
            return local.replace(hour=0, minute=0, second=0, microsecond=0)
        day = self.risk_day(moment, timezone)
        return datetime.combine(
            day - timedelta(days=1), time(20), ZoneInfo("America/New_York")
        )

    def _permissions(self):
        """交易日与账户设置须在启动和写出前核实。"""
        day = self.risk_day(self.overnight.start, None).isoformat()
        if (
            self._request("GET", "/v2/account/configurations").get(
                "disable_overnight_trading"
            )
            is not False
        ):
            raise PermissionError("Alpaca 夜间权限未证实")
        days = self._request("GET", "/v2/calendar", params=dict(start=day, end=day))
        if len(days) != 1 or days[0]["date"] != day:
            raise ValueError("Alpaca 夜间交易日不符")

    def disconnect(self):
        """释放 HTTP 连接池。"""
        self.session.close()
        self.connected = False
        self._account_id = None

    def health(self):
        """只报告已核验连接状态。"""
        return BrokerHealth(
            healthy=self.connected,
            state="connected" if self.connected else "disconnected",
        )

    def capabilities(self):
        """当前适配器开放整数美股订单及完整账户流水。"""
        return (
            BrokerCapabilities(order_types=("limit",))
            if self.overnight
            else BrokerCapabilities(
                exit_types=("limit",) if self.require_open_session else ()
            )
        )

    def symbol_spec(self, symbol):
        """核验资产可交易性，整数股和美股价格步长由真实报价决定。"""
        return self.quoted_spec(symbol)[0]

    def quoted_spec(self, symbol):
        """在一次检查中用同一份真实报价核实价格阶梯和估值依据。"""
        asset = self._request("GET", "/v2/assets/" + quote(symbol, safe=""))
        if (
            asset["class"] != "us_equity"
            or not asset["tradable"]
            or asset["status"] != "active"
        ):
            raise ValueError("Alpaca 标的未实现或不可交易")
        if self.overnight and (
            symbol not in self.overnight.symbols
            or asset.get("symbol") != symbol
            or "overnight_tradable" not in asset.get("attributes", [])
            or "overnight_halted" in asset.get("attributes", [])
        ):
            raise PermissionError("Alpaca 合约没有可用夜间权限")
        current = self.latest_quote(symbol)
        tick = Decimal("0.01") if current.ask >= 1 else Decimal("0.0001")
        return BrokerSymbolSpec(
            symbol=symbol,
            contract_size=1,
            volume_min=1,
            volume_step=1,
            price_tick=tick,
            currency="USD",
        ), current

    def decision_quotes(self, symbols):
        """按同一行情源一次读取夜间双边。缺失项由组合逐项记录，不借用上一轮。"""
        symbols = tuple(dict.fromkeys(symbols))
        if not symbols:
            return {}
        if not self.overnight:
            return {s: self.latest_quote(s) for s in symbols}
        if not set(symbols) <= set(self.overnight.symbols):
            raise ValueError("超出冻结夜间标的")
        response = self.session.get(
            "https://data.alpaca.markets/v2/stocks/quotes/latest",
            params={"symbols": ",".join(symbols), "feed": self.overnight.feed},
            allow_redirects=False,
            timeout=(4, 5),
        )
        response.raise_for_status()
        rows = response.json()["quotes"]
        if not isinstance(rows, dict) or not set(rows) <= set(symbols):
            raise ValueError("夜盘报价响应范围错误")
        return {
            s: BrokerQuote(symbol=s, bid=row["bp"], ask=row["ap"], observed_at=row["t"])
            for s, row in rows.items()
            if row and 0 < row["bp"] <= row["ap"]
        }

    def latest_quote(self, symbol):
        """读取最新实际双边报价，缺项及零价由模型拒绝。"""
        if self.overnight:
            current = self.decision_quotes((symbol,)).get(symbol)
            if current is None:
                raise QuoteUnavailable(symbol, "夜间有效双边缺失")
            return current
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
        if self._account_id is not None and row["id"] != self._account_id:
            raise PermissionError("Alpaca 账户身份已改变")
        if (self.overnight or self.require_open_session) and (
            row["status"] != "ACTIVE"
            or row["currency"] != "USD"
            or any(
                row[k] is not False
                for k in (
                    "account_blocked",
                    "trading_blocked",
                    "trade_suspended_by_user",
                )
            )
        ):
            raise PermissionError("Alpaca 模拟账户不可交易")
        return BrokerAccountSnapshot(
            account_id=row["id"],
            currency=row["currency"],
            cash=row["cash"],
            cash_by_currency={row["currency"]: row["cash"]}
            if row["currency"] == "USD"
            else None,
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

    def _verified(self, row, request, *, extended=None):
        """只恢复本地时效和触发证据，核对券商持有的全部经济条款。"""
        result = self._order(row)
        expected = request.model_copy(update=dict(condition=None, submit_before=None))
        if self._local_exit(request):
            expected = expected.model_copy(update={"reduce_only": False})
        if result.request != expected or row.get("extended_hours", False) != (
            bool(self.overnight) if extended is None else extended
        ):
            raise ValueError("Alpaca 原票条款或时段不符")
        if result.filled_quantity > request.quantity or (
            result.state == "filled" and result.filled_quantity != request.quantity
        ):
            raise ValueError("Alpaca 成交数量不符")
        return result.model_copy(update={"request": request})

    def lookup_submission(self, request, start, end):
        """按原客户引用只读查单。无匹配不推定拒绝，也不重投。"""
        if not self.connected or request.replaces_order_id:
            raise PermissionError("Alpaca 原单查询范围无效")
        row = self._request(
            "GET",
            "/v2/orders:by_client_order_id",
            params={"client_order_id": request.client_order_id},
        )
        if not row or not row.get("submitted_at"):
            return None
        at = datetime.fromisoformat(row["submitted_at"])
        if not start <= at < end:
            return None
        return self._verified(row, request).model_copy(update={"submitted_at": at})

    def settled_order(self, ticket, request, *, direct):
        """只读查验历史原票。独立直控的普通票不能被后来的夜盘配置改写。"""
        if self.allow_orders or self.environment != "paper":
            raise PermissionError("历史交接要求只读模拟连接")
        row = self._request("GET", "/v2/orders/" + quote(ticket, safe=""))
        if row["id"] != ticket or row["status"] not in {
            "filled",
            "canceled",
            "expired",
            "rejected",
        }:
            raise ValueError("历史原票身份或终态未确认")
        return self._verified(
            row, request, extended=False if direct else bool(self.overnight)
        )

    def order_status(self, ticket, request):
        """按原券商编号核查实时状态，不能用挂单消失推断成交。"""
        row = self._request("GET", "/v2/orders/" + quote(ticket, safe=""))
        if row["id"] != ticket:
            raise ValueError("Alpaca 原票编号不符")
        return self._verified(row, request)

    def _local_exit(self, request):
        """只有受管模拟会话可用本地净多头核验。交易所不提供原子只减仓。"""
        return (
            (self.require_open_session or self.overnight is not None)
            and self.environment == "paper"
            and request.reduce_only
            and request.side == "sell"
            and request.order_type == "limit"
            and request.time_in_force == "day"
            and request.submit_before is not None
            and request.position_id is None
            and request.condition is None
        )

    def submit_order(self, request):
        """仅普通委托可直接走适配器。夜盘强制经过账户会话的最终检查。"""
        if request.reduce_only:
            raise ValueError("Alpaca 未提供原子 reduce_only")
        if self.overnight:
            raise PermissionError("夜间仅支持受管模拟会话")
        return self.submit_checked(request, lambda: True)

    def submit_checked(self, request, ready):
        """只发送一次下单请求；不支持的减仓语义明确拒绝。"""
        if not self.allow_orders or request.arca_session:
            raise PermissionError("Alpaca 发送未授权或指定路由不支持")
        if request.order_type == "stop" or request.replaces_order_id is not None:
            raise ValueError("unsupported_order_capability")
        if not self.connected:
            raise RuntimeError("Alpaca 未连接")
        if not self.overnight:
            validate_order(request, self.symbol_spec(request.symbol))
        if (
            request.reduce_only
            and not self._local_exit(request)
            or request.position_id is not None
        ):
            raise ValueError("Alpaca 未提供原子 reduce_only 或独立仓位订单")
        body = request.model_dump(
            mode="json",
            include={
                "symbol",
                "side",
                "quantity",
                "client_order_id",
                "time_in_force",
                "limit_price",
            },
            exclude_none=True,
        )
        body["type"] = request.order_type
        body["qty"] = body.pop("quantity")
        try:
            latest = self._preflight(request, body)
        except QuoteUnavailable:
            return BrokerOrderStatus(
                order_id="retired:" + request.client_order_id,
                request=request,
                state="canceled",
                broker_status="not_submitted",
                reason="quote_unavailable_before_send",
            )
        except PermissionError as exc:
            raise WriteNotAttempted(str(exc)) from exc

        def fresh():
            """重用本次最终双边，只更新检验时钟，不在写出前新增网络查询。"""
            at = datetime.now(UTC)
            if request.submit_before is not None and at >= request.submit_before:
                return False
            return not self.overnight or (
                self.overnight.start <= at < self.overnight.end
                and 0
                <= (at - latest.observed_at).total_seconds()
                <= self.overnight.max_age
            )

        def boundary():
            """共享限流结束后，复核本地控制和实际时限。"""
            from qrs.brokers.risk.stop import cross_boundary

            if not fresh():
                raise _OrderExpired

            try:
                cross_boundary()
            except Exception as exc:
                raise WriteNotAttempted("发送前账户核验已改变") from exc
            if not fresh():
                raise _OrderExpired

        if fresh() and ready() and fresh():
            try:
                row = self._request(
                    "POST", "/v2/orders", json=body, before_write=boundary
                )
            except _OrderExpired:
                pass
            else:
                return self._verified(row, request)
        return BrokerOrderStatus(
            order_id="retired:" + request.client_order_id,
            request=request,
            state="canceled",
            broker_status="not_submitted",
        )

    def _preflight(self, request, body):
        """发送前检查交易资格、当前账户和余量。仅夜盘返回最后取得的双边。"""
        latest = None
        if self.overnight:
            scope = self.overnight
            if (
                request.time_in_force != "day"
                or request.order_type != "limit"
                or not request.submit_before
                or request.submit_before > scope.end
                or request.quantity > scope.max_quantity
            ):
                raise ValueError("Alpaca 夜间限价条款或数量不符")
            self._permissions()
            account = self.account_snapshot()
            held = self.positions()
            if self.open_orders():
                raise PermissionError("夜间独立模拟仍有活动委托")
            if request.side == "buy":
                if held or request.quantity * request.limit_price > min(
                    account.cash,
                    account.available_funds,
                    account.equity * scope.max_fraction,
                ):
                    raise PermissionError("夜间独立模拟资金或敞口不足")
            elif (
                len(held) != 1
                or held[0].symbol != request.symbol
                or held[0].quantity < request.quantity
            ):
                raise PermissionError("夜间独立模拟只可卖出已有数量")
            spec, latest = self.quoted_spec(request.symbol)
            validate_order(request, spec)
            body["extended_hours"] = True
        elif self.require_open_session:
            if not self._request("GET", "/v2/clock")["is_open"]:
                raise PermissionError("当前常规时段已关闭")
        if self._local_exit(request):
            current = self.positions()
            held = [p for p in current if p.symbol == request.symbol]
            if (
                len(held) != 1
                or held[0].quantity < request.quantity
                or self.overnight
                and (len(current) != 1 or held[0].quantity != request.quantity)
                or self.open_orders()
            ):
                raise PermissionError("模拟账户可卖余量或在途委托变化")
        return latest

    def cancel_order(self, order_id):
        """按券商订单编号撤单，错误继续暴露。"""
        if not self.allow_orders:
            raise PermissionError("Alpaca 撤单未授权")
        path = "/v2/orders/" + quote(order_id, safe="")
        self._request("DELETE", path)
        from time import monotonic, sleep

        until = monotonic() + 8
        while monotonic() < until:
            row = self._request("GET", path)
            if row["id"] != order_id:
                raise ValueError("Alpaca 撤单回执身份不符")
            if row["status"] in {"filled", "canceled", "expired"}:
                return
            sleep(0.15)
        raise TimeoutError("Alpaca 撤单结果待核对")

    def _activities(self, start, end_exclusive):
        """按活动 ID 读取同一请求区间，保留日期精度和逐笔精度的原始区别。"""
        validate_interval(start, end_exclusive)
        cursor, seen = None, set()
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
                yield row
            if len(rows) < 100:
                return
            cursor = rows[-1]["id"]

    def fetch_statement_entries(self, start, end_exclusive):
        """逐笔时钟沿用左闭右开区间，日期汇总另从同一来源核对。"""
        result = []
        for row in self._activities(start, end_exclusive):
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
                    order_id=row.get("order_id") if fill else None,
                )
            )
        return result

    def settled_cash(self, opening, start, end, entries):
        """独立模拟交接核实历史整户现金。日期汇总留在交接原件，绝不向逐笔补零费用。"""
        if (
            self.allow_orders
            or self.environment != "paper"
            or opening["currency"] != "USD"
        ):
            raise PermissionError("日费核对只允许只读美元模拟账户")
        closing = self.account_snapshot()
        if closing.currency != "USD" or closing.account_id != opening["account_id"]:
            raise ValueError("账户身份或币种变化")
        fills = {
            v.entry_id: v for v in entries if v.kind == "fill" and v.source == "alpaca"
        }
        if not fills or any(
            v.kind not in {"fill", "fee"} or v.source != "alpaca" or v.currency != "USD"
            for v in entries
        ):
            raise ValueError("整户现金含有未归属流水")
        fees, matched = {}, set()
        for row in self._activities(start, end):
            key = row["id"]
            if row["activity_type"] == "FEE":
                day = datetime.fromisoformat(row["date"]).date()
                if (
                    not start.date() <= day < end.date()
                    or Decimal(row["net_amount"]) >= 0
                ):
                    raise ValueError("日费日期或金额尚未核清")
                fees[key] = dict(
                    day=day.isoformat(),
                    net_amount=row["net_amount"],
                    description=row.get("description"),
                )
            elif row["activity_type"] == "FILL":
                item = fills.get(key)
                if (
                    not item
                    or item.cash_amount != -item.quantity * item.price
                    or item.order_id != row["order_id"]
                    or item.symbol != row["symbol"]
                    or item.price != Decimal(row["price"])
                    or item.quantity
                    != Decimal(row["qty"]) * {"buy": 1, "sell": -1}[row["side"]]
                    or item.occurred_at
                    != datetime.fromisoformat(row["transaction_time"])
                ):
                    raise ValueError("历史逐笔与券商原件不符")
                matched.add(key)
            else:
                raise ValueError("存在日费以外的非交易流水，需核对")
        if (
            matched != fills.keys()
            or not fees
            or any(
                v.entry_id not in fees
                or Decimal(fees[v.entry_id]["net_amount"]) != v.cash_amount
                for v in entries
                if v.kind == "fee"
            )
        ):
            raise ValueError("逐笔或整户费用未收齐")
        cash_flow = sum((v.cash_amount for v in fills.values()), Decimal(0))
        charges = sum((Decimal(v["net_amount"]) for v in fees.values()), Decimal(0))
        if Decimal(str(opening["cash"])) + cash_flow + charges != closing.cash:
            raise ValueError("原币现金与逐笔及日费未对平")
        return dict(
            opening=str(opening["cash"]),
            closing=str(closing.cash),
            net_fills=str(cash_flow),
            fees=fees,
            charges=str(charges),
            fills=sorted(matched),
            currency="USD",
            allocation="account",
        )
