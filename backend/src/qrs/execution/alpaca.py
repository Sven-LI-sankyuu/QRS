"""Alpaca 独立模拟。按客户引用查原票，按活动 ID 查逐笔，查齐前保留占用。"""

import hashlib
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import quote

import requests
from dotenv import dotenv_values
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from websockets.exceptions import WebSocketException

from qrs.data.sources.us.alpaca.stream import open_stock_stream
from qrs.data.transport.transport_policy import build_http_session
from qrs.storage.locking import exclusive_lock

from .account import Denied, Refused
from .contracts import EASTERN, AccountFee, Fill, Quote, Report, Snapshot
from .journal import as_bytes
from .release import stock_quota

TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2"
STATES = {
    "new": "working",
    "accepted": "working",
    "pending_new": "pending",
    "pending_cancel": "canceling",
    "accepted_for_bidding": "working",
    "partially_filled": "working",
    "filled": "filled",
    "canceled": "canceled",
    "expired": "canceled",
    "rejected": "rejected",
    "done_for_day": "inactive",
}


def shares(value):
    """拒绝把零碎股截成整数。"""
    qty = Decimal(value)
    if qty != int(qty):
        raise ValueError("模拟账户只接受整数股原件")
    return int(qty)


def report(row, ref=None):
    """读回整张券商原票的实际条款。账户另核验数量、价格和方向。"""
    if (
        (ref and ref != row["client_order_id"])
        or row["type"] != "limit"
        or row["time_in_force"] != "day"
        or row.get("extended_hours") is not True
        or row.get("replaces")
        or row.get("replaced_by")
    ):
        raise ValueError("原票引用、类型或延长时段条款不符")
    return Report(
        ref=row["client_order_id"],
        ticket=row["id"],
        symbol=row["symbol"],
        side=row["side"],
        price=row["limit_price"],
        quantity=shares(row["qty"]),
        filled=shares(row["filled_qty"]),
        kind="limit",
        tif="day",
        state=STATES[row["status"]],
        at=row["updated_at"] or row["submitted_at"],
    )


def execution(row, order):
    """终态不产生逐笔。活动 ID 独立去重，金额保留券商精度。"""
    if row["activity_type"] != "FILL" or row["order_id"] != order.ticket:
        raise ValueError("成交活动与原票不符")
    return Fill(
        ref=order.ref,
        ticket=order.ticket,
        entry_id=row["id"],
        symbol=row["symbol"],
        price=row["price"],
        quantity=shares(row["qty"]) * {"buy": 1, "sell": -1}[row["side"]],
        at=row["transaction_time"],
    )


def quotes(rows, symbols, at, max_age):
    """逐侧检查成交单位、可知时间和价格。每次从空报价集开始。"""
    if not isinstance(rows, dict) or set(rows) - set(symbols):
        raise ValueError("行情源返回范围与冻结证券不符")
    valid, reasons = {}, {}
    for symbol in symbols:
        row = rows.get(symbol)
        if not row or any(row.get(k) is None for k in ("bp", "ap", "bs", "as", "t")):
            reasons[symbol] = "missing"
        elif not (0 < row["bp"] <= row["ap"] and min(row["bs"], row["as"]) > 0):
            reasons[symbol] = "invalid"
        else:
            q = Quote(
                symbol=symbol,
                bid=row["bp"],
                ask=row["ap"],
                bid_size=shares(row["bs"]),
                ask_size=shares(row["as"]),
                bid_at=row["t"],
                ask_at=row["t"],
            )
            if q.fresh(at, max_age):
                valid[symbol] = q
            else:
                reasons[symbol] = "stale_or_future"
    return valid, reasons


class StockQuotes:
    """只保留本次连接每个标的最后一份原件，缺边、越时和断连都使该报价失效。"""

    def __init__(self, feed, scope, credentials):
        """读线程只有行情连接。交易线程核对时不需要等待它完成网络请求。"""
        self.feed, self.scope = feed, scope
        self.keys = credentials["ALPACA_API_KEY"], credentials["ALPACA_API_SECRET"]
        self.changed = threading.Condition()
        self.rows = {}
        self.receipts = {}
        self.socket = self.thread = self.failure = None
        self.connection = 0

    def start(self):
        """订阅成功后才启用新连接。接收前先清空上次的所有原件。"""
        self.close()
        self.rows.clear()
        self.receipts.clear()
        self.failure = None
        self.socket = open_stock_stream(self.feed, *self.keys, direct=True)
        try:
            symbols = self.scope.symbols
            self.socket.send(json.dumps(dict(action="subscribe", quotes=symbols)))
            msg = self.socket.recv(timeout=10)
            ns = time.monotonic_ns()
            ack, *tail = json.loads(msg, parse_float=Decimal)
            if ack["T"] != "subscription" or sorted(ack["quotes"]) != sorted(symbols):
                raise PermissionError("实际报价订阅与冻结标的不符")
            self.connection += 1
            self.proof = dict(connection=self.connection, at=datetime.now(UTC), raw=ack)
            self._update(tail, ns)
            self.thread = threading.Thread(
                target=self._listen, name="alpaca-quotes", daemon=True
            )
            self.thread.start()
        except BaseException:
            self.close()
            raise

    def _update(self, messages, ns):
        """迟到的旧原件不覆盖已知新值。同一包的全部标的按一批发布。"""
        with self.changed:
            for row in messages:
                if row["T"] != "q" or row["S"] not in self.scope.symbols:
                    raise ValueError("收到未订阅频道或标的")
                symbol = row["S"]
                old = self.rows.get(symbol)
                if old and datetime.fromisoformat(row["t"]) < datetime.fromisoformat(
                    old["t"]
                ):
                    continue
                self.rows[symbol] = row
                self.receipts[symbol] = ns
            self.changed.notify_all()

    def _listen(self):
        """收包立即打点。断线后唤醒等待方，任何旧报价都不能再放行。"""
        try:
            while True:
                message = self.socket.recv()
                ns = time.monotonic_ns()
                self._update(json.loads(message, parse_float=Decimal), ns)
        except Exception as exc:
            with self.changed:
                self.failure = exc
                self.changed.notify_all()

    def confirm(self, symbol):
        """最后一次核对行情线程已收到的双边。有效限价保持不变，失效报价阻止提交。"""
        with self.changed:
            if self.failure:
                raise Denied("下单前行情连接中断")
            now = datetime.now(UTC)
            row = self.rows.get(symbol)
            _, reasons = quotes({symbol: row}, (symbol,), now, self.scope.max_age)
            if reasons:
                raise Denied(f"下单前报价失效 {symbol} {reasons[symbol]}")
            return dict(at=now, ns=self.receipts[symbol], raw=row)

    def sample(self, wait=3):
        """读取当前连接仍有效的原价量。仅缺报价时等更新，返回每侧原始时刻。"""
        begin = time.monotonic_ns()
        with self.changed:
            while True:
                if self.failure:
                    raise self.failure
                at = datetime.now(UTC)
                valid, reasons = quotes(
                    self.rows, self.scope.symbols, at, self.scope.max_age
                )
                ns = max(self.receipts.values(), default=0)
                remaining = wait - (time.monotonic_ns() - begin) / 1e9
                if not reasons or remaining <= 0:
                    return (
                        ns or begin,
                        valid,
                        dict(
                            at=at,
                            feed=self.feed,
                            raw=self.rows.copy(),
                            reasons=reasons,
                            subscription=self.proof,
                            received=self.receipts.copy(),
                            requested=begin,
                            timed_out=bool(reasons),
                        ),
                    )
                self.changed.wait(remaining)

    def close(self):
        """先关闭连接，确保原读线程完全退出后才能复用本对象。"""
        if self.socket is not None:
            self.socket.close()
            if self.thread is not None:
                self.thread.join(5)
                if self.thread.is_alive():
                    raise TimeoutError("行情读线程未退出")
            self.socket = self.thread = None


# ---------- 独立模拟写会话复用供应商限速和域名策略 ----------


class Veto(Exception):
    """阻止网络库把明确的本地否决当作连接失败重试。"""


class Wire:
    """将限定长度的头和请求体合成一次写。最后一次否决发生在握手和限流后。"""

    def __init__(self, method, body, gate, written):
        """每次交易独占一个写出证明。"""
        self.method = method.encode()
        self.body = body
        self.gate = gate
        self.written = written
        self.head = None
        self.started = False
        self.request_ns = time.monotonic_ns()
        self.connected_ns = None

    def send(self, data, transmit):
        """只接受已核实的单次报文。只有底层连接完成写入才记录时刻。"""
        if self.started:
            raise RuntimeError("同一次外发发生协议重试")
        if self.head is None:
            self.connected_ns = time.monotonic_ns()
            if not data.startswith(self.method + b" ") or not data.endswith(
                b"\r\n\r\n"
            ):
                raise ValueError("写入请求格式不符")
            if self.body:
                if f"content-length: {len(self.body)}\r\n".encode() not in data.lower():
                    raise ValueError("请求体长度不符")
                self.head = data
                return
        else:
            if data != self.body:
                raise ValueError("传输内容与核准请求体不符")
            data = self.head + data
        try:
            self.gate()
        except Denied as ex:
            raise Veto(str(ex)) from ex
        self.started = True
        transmit(data)
        self.written()


def session(settings, credentials, *, writer=None):
    """固定直连且禁用重定向。连接池只对本模拟账户生效。"""
    http = build_http_session("alpaca", settings)
    if http.policy.mode != "direct" or any(
        not credentials.get(k) for k in ("ALPACA_API_KEY", "ALPACA_API_SECRET")
    ):
        raise PermissionError("直连策略或模拟账户凭据缺失")
    http.headers.update(
        {
            "APCA-API-KEY-ID": credentials["ALPACA_API_KEY"],
            "APCA-API-SECRET-KEY": credentials["ALPACA_API_SECRET"],
            "Accept-Encoding": "identity",
        }
    )
    if writer is not None:

        class Connection(HTTPSConnection):
            """当前版本的请求体由单个字节串给出，不使用流式分块。"""

            def send(self, data):
                """只有验证过的直接安全连接能写入。"""
                if self.sock is None:
                    self.connect()
                if not self.is_verified or self.host != "paper-api.alpaca.markets":
                    raise PermissionError("连接与模拟端点不符")
                if writer.boundary is None:
                    if not data.startswith(b"GET "):
                        raise PermissionError("缺少连接写入授权")
                    super().send(data)
                else:
                    writer.boundary.send(data, super().send)

        class Pool(HTTPSConnectionPool):
            """隔离交易会话，避免修改全局 HTTP 连接类。"""

            ConnectionCls = Connection

        pool = http.get_adapter(TRADING).poolmanager
        pool.pool_classes_by_scheme = {"https": Pool}
        # 同一账户只提交到一个地址。预备固定首部，每张原单单独填正文和长度。
        writer.submit_request = http.prepare_request(
            requests.Request(
                "POST",
                TRADING + "/orders",
                headers={"Content-Type": "application/json"},
            )
        )
    return http


# ---------- 原始回读、身份和交易时段核验 ----------


class Alpaca:
    """一个只读线程。空单采样时先在交易连接核实身份，交还账户线程后才可提交。"""

    capabilities = frozenset({"limit", "cancel", "lookup", "fills"})

    def __init__(self, plan, resources):
        """冻结目标决定行情源。盘前不会带入夜盘的指示价。"""
        self.s = plan.scope
        if (
            self.s.broker != "alpaca"
            or self.s.environment != "paper"
            or self.s.session not in {"overnight", "premarket"}
        ):
            raise PermissionError("只允许延长时段独立模拟")
        self.feed = "overnight" if self.s.session == "overnight" else "iex"
        creds = dotenv_values(resources.settings.env_path, interpolate=False)
        self.http = session(resources.settings, creds)
        self.writer = session(resources.settings, creds, writer=self)
        self.stream = StockQuotes(self.feed, self.s, creds)
        self.quota = stock_quota(resources.settings, self.stream.keys[0])
        self.leases = ExitStack()
        self.disconnected = None
        self.identity = None
        self.boundary = None
        self.batch = []
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="quotes")
        self.rx, self.tx = socket.socketpair()
        self.rx.setblocking(False)
        self.job = None
        self.available = None
        self.next_read = 0
        self.latest = None
        self.last_receipt = None
        self.failures = 0
        self.missing = 0
        self.readonly = True

    def get(self, path, *, absent=False, warm=False, **params):
        """读取原始响应。在解析金额、时间和协议以前记录应用层收包时间。"""
        url = DATA if path.startswith("/stocks/") else TRADING
        http = self.writer if warm else self.http
        with http.get(
            url + path,
            params=params,
            allow_redirects=False,
            stream=True,
            timeout=(3, 4),
            max_attempts=2,
        ) as response:
            body = response.content
            ns = time.monotonic_ns()
            at = datetime.now(UTC)
            if absent and response.status_code == 404:
                return ns, at, None
            if not response.ok or not 200 <= response.status_code < 300:
                response.raise_for_status()
                raise PermissionError("不接受供应商重定向")
            if not body:
                raise ValueError("空白回读")
            return ns, at, response.json(parse_float=Decimal)

    def permissions(self):
        """回读交易日、夜盘设置和每只资产的实际状态。"""
        day = self.s.trade_day(self.s.start).isoformat()
        _, _, days = self.get("/calendar", start=day, end=day)
        if len(days) != 1 or days[0]["date"] != day:
            raise PermissionError("美股交易日未确认")
        night = self.s.session == "overnight"
        if night:
            _, _, cfg = self.get("/account/configurations")
            if cfg.get("disable_overnight_trading") is not False:
                raise PermissionError("夜间交易资格未确认")
        assets = {}
        for sym in self.s.symbols:
            _, _, row = self.get("/assets/" + quote(sym, safe=""))
            flags = row.get("attributes", [])
            if (
                row["symbol"] != sym
                or row["class"] != "us_equity"
                or row["status"] != "active"
                or row["tradable"] is not True
                or night
                and ("overnight_tradable" not in flags or "overnight_halted" in flags)
            ):
                raise PermissionError(f"{sym} 资产、权限或时段不合格")
            assets[sym] = flags
        return dict(day=days[0], feed=self.feed, assets=assets)

    def account(self, *, warm=False):
        """逐次核对不可变账户 ID、交易限制与美元购买力，仅持久化掩码身份。"""
        ns, at, row = self.get("/account", warm=warm)
        digest = hashlib.sha256(row["id"].encode()).hexdigest()[:20]
        if (
            digest != self.s.account
            or row["status"] != "ACTIVE"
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
            raise PermissionError("模拟账户身份、状态或币种不符")
        return (
            ns,
            at,
            dict(
                account=digest,
                cash=Decimal(row["cash"]),
                equity=Decimal(row["equity"]),
                buying_power=Decimal(row["buying_power"]),
            ),
        )

    def connect(self):
        """首次握手只允许读取。时间偏差和目标在接管前验证。"""
        self.leases.enter_context(exclusive_lock(self.quota / "stream.lock"))
        _, _, balance = self.account()
        checks = self.permissions()
        start = datetime.now(UTC)
        _, end, clock = self.get("/clock")
        broker = datetime.fromisoformat(clock["timestamp"])
        if not start - timedelta(seconds=2) <= broker <= end + timedelta(seconds=2):
            raise PermissionError("券商时钟与本机不一致")
        self.identity = ("alpaca", "paper", balance["account"])
        self.proof = dict(clock=clock, local=[start, end], **checks)

    def account_fees(self):
        """按实际入账编号完整回读汇总扣费，前一交易日的费用可以晚于新场开盘。"""
        fees, originals = {}, []
        params = dict(direction="desc", page_size=100)
        for _ in range(25):
            _, _, rows = self.get("/account/activities/FEE", **params)
            for row in rows:
                key = row["id"]
                if (
                    not key
                    or key in fees
                    or row["activity_type"] != "FEE"
                    or row["status"] != "executed"
                    or row.get("order_id")
                ):
                    raise ValueError("账户扣费重复、未入账或存在原票归属")
                fees[key] = AccountFee(
                    category=row["activity_sub_type"],
                    business_day=row["date"],
                    at=row["created_at"],
                    amount=-Decimal(row["net_amount"]),
                    currency=row["currency"],
                )
                originals.append(row)
            if len(rows) < params["page_size"]:
                return fees, originals
            params["page_token"] = rows[-1]["id"]
        raise ValueError("账户费用分页超出演练范围")

    def snapshot(self, *, warm=False):
        """同一轮完整回读。超过单页即偏离单股单票演练，禁止部分签收。"""
        _, start, rows = self.get("/orders", status="open", limit=500, nested="false")
        if len(rows) >= 500:
            raise ValueError("活动单超出独立账户核验能力")
        _, _, positions = self.get("/positions")
        fees, originals = self.account_fees()
        ns, at, balance = self.account(warm=warm)
        if len({r["symbol"] for r in positions}) != len(positions):
            raise ValueError("净持仓存在重复证券")
        snap = Snapshot(
            account=balance["account"],
            at=start,
            cash=balance["cash"],
            equity=balance["equity"],
            account_fees=fees,
            currency="USD",
            positions={r["symbol"]: shares(r["qty"]) for r in positions},
            open_tickets=tuple(r["id"] for r in rows),
        )
        proof = dict(
            positions=positions,
            open=rows,
            balance=balance,
            at=at,
            account_fees=originals,
        )
        return ns, snap, proof

    def market(self):
        """独立只读抽查批量报价，不向交易路径供价。"""
        if not self.readonly:
            raise Denied("交易只接受本次订阅的报价")
        ns, at, data = self.get(
            "/stocks/quotes/latest", symbols=",".join(self.s.symbols), feed=self.feed
        )
        valid, reasons = quotes(data["quotes"], self.s.symbols, at, self.s.max_age)
        return (
            ns,
            valid,
            dict(at=at, feed=self.feed, raw=data["quotes"], reasons=reasons),
        )

    def lookup(self, ref, ticket, filled, start):
        """查询客户引用或券商编号，按活动 ID 分页，终态早到时继续轮询缺少的逐笔。"""
        if ticket:
            ns, at, row = self.get("/orders/" + quote(ticket, safe=""))
        else:
            ns, at, row = self.get(
                "/orders:by_client_order_id", absent=True, client_order_id=ref
            )
        if not row:
            return [(ns, [], dict(ref=ref, missing=True, at=at))]
        original = report(row, ref)
        if ticket and original.ticket != ticket:
            raise ValueError("查单返回不同原票")
        results = [(ns, [(original, row)], dict(ref=ref, status=row["status"], at=at))]
        if original.filled <= filled:
            return results
        cursor = None
        seen = set()
        params = dict(
            after=(start - timedelta(seconds=5)).isoformat(),
            direction="desc",
            page_size=100,
        )
        for _ in range(25):
            if cursor:
                params["page_token"] = cursor
            ns, at, entries = self.get("/account/activities/FILL", **params)
            found = []
            for entry in entries:
                unique = entry["id"]
                if unique in seen:
                    raise ValueError("成交活动分页重复")
                seen.add(unique)
                if entry["order_id"] == original.ticket:
                    found.append((execution(entry, original), entry))
            results.append((ns, found, dict(ref=ref, activities=len(found), at=at)))
            if (
                len(entries) < 100
                or sum(abs(f.quantity) for f, _ in found) >= original.filled
            ):
                return results
            cursor = entries[-1]["id"]
        raise ValueError("按原票核对的逐笔分页超过独立模拟范围")

    def day_fills(self):
        """回查本交易日全部逐笔，盘前接管覆盖同一交易日的夜盘。"""
        day = self.s.trade_day(self.s.start)
        midnight = datetime.combine(day, datetime.min.time(), EASTERN)
        after = midnight - timedelta(hours=4, microseconds=1)
        params = dict(
            after=after.astimezone(UTC).isoformat(), direction="desc", page_size=100
        )
        found = {}
        for _ in range(25):
            _, _, rows = self.get("/account/activities/FILL", **params)
            for row in rows:
                at = datetime.fromisoformat(row["transaction_time"])
                if at.utcoffset() is None or row["id"] in found:
                    raise ValueError("逐笔回读存在重复或缺少时区")
                if self.s.trade_day(at) == day:
                    found[row["id"]] = row
            if len(rows) < params["page_size"]:
                return found
            params["page_token"] = rows[-1]["id"]
        raise ValueError("累计逐笔分页超出演练范围")

    def refresh(self, a):
        """首次接管确认基线。恢复只查本账户持久记录中的未结原票。"""
        facts = []
        for o in a.working():
            for _, updates, _ in self.lookup(
                o.initial.ref,
                o.ticket,
                o.filled,
                o.initial.expires_at - timedelta(days=1),
            ):
                facts.extend(updates)
        day = self.s.trade_day(self.s.start)
        previous = self.day_fills()
        expected = {
            f.entry_id: f
            for f in [*a.fills.values(), *(row[0] for row in facts)]
            if isinstance(f, Fill) and self.s.trade_day(f.at) == day
        }
        if previous.keys() != expected.keys() or any(
            execution(row, expected[k]) != expected[k] for k, row in previous.items()
        ):
            raise Denied("当日逐笔与已知原票不符，禁止按空账户重置累计额度")
        self.stream.start()
        self.proof["subscription"] = self.stream.proof
        ns, snap, raw = self.snapshot()
        raw["day_fills"] = list(previous.values())
        self.baseline = raw
        if a.snapshot is None:
            facts.extend((report(row), row) for row in raw["open"])
        return ns, facts, snap

    def verify(self):
        """独立只读检查，不创建账本、不发送交易。"""
        self.connect()
        fills = self.day_fills()
        self.stream.start()
        _, snap, raw = self.snapshot()
        _, valid, obs = self.stream.sample()
        return dict(
            identity=self.identity,
            verification=self.proof,
            snapshot=snap,
            funds=raw["balance"]["buying_power"],
            day_fills=len(fills),
            quotes=obs,
            valid=sorted(valid),
        )

    def close(self):
        """关闭只读会话和模拟传输连接，回收后台任务。"""
        self.readonly = True
        self.pool.shutdown(wait=True, cancel_futures=True)
        self.stream.close()
        self.leases.close()
        self.http.close()
        self.writer.close()
        self.rx.close()
        self.tx.close()
        self.identity = None

    # ---------- 账户线程执行写入，读线程只返回不可变输入和原件 ----------

    def write(self, c, gate, wire):
        """限价与撤单均只写一次。超时、冲突和未知受理只能按客户引用查单。"""
        if (
            self.readonly
            or c.kind != "limit"
            or c.op == "replace"
            or c.symbol not in self.s.symbols
        ):
            raise Denied("模拟账户写入范围不符")
        if c.op == "cancel":
            method = "DELETE"
            body = None
        else:
            if not self.latest:
                raise Denied("缺少本轮模拟账户回读")
            method = "POST"
            body = as_bytes(
                dict(
                    symbol=c.symbol,
                    side=c.side,
                    type="limit",
                    qty=str(c.quantity),
                    limit_price=str(c.price),
                    client_order_id=c.ref,
                    time_in_force="day",
                    extended_hours=True,
                )
            )

        confirmed = None

        def final():
            """交易前最后核对本轮整户快照、额度和卖出归属。"""
            nonlocal confirmed
            if method == "POST":
                if not self.latest or self.stream.failure:
                    raise Denied("缺少本轮模拟账户回读或行情断线")
                snap, funds = self.latest
                now = datetime.now(UTC)
                if (
                    (funds is None and (c.source != "manual" or c.side != "sell"))
                    or not 0 <= (now - snap.at).total_seconds() <= self.s.max_age
                    or snap.open_tickets
                    or c.quantity != 1
                    or c.expires_at > self.s.end
                    or c.price > snap.equity * self.s.max_fraction
                    or (c.side == "sell" and snap.positions != {c.symbol: c.quantity})
                    or (
                        c.side == "buy"
                        and (snap.positions or c.price > min(funds, snap.cash))
                    )
                ):
                    raise Denied("整户快照、可卖余量或美金余额不足")
            gate()
            if method == "POST":
                confirmed = self.stream.confirm(c.symbol)

        self.boundary = trace = Wire(method, body, final, wire)
        self.last_receipt = None
        try:
            if method == "POST":
                request = self.submit_request.copy()
                request.prepare_body(body, files=None)
                if self.writer.cookies:
                    request.prepare_cookies(self.writer.cookies)
                response = self.writer.send(
                    request, allow_redirects=False, timeout=(3, 4)
                )
            else:
                response = self.writer.request(
                    method,
                    TRADING + "/orders/" + quote(c.ticket, safe=""),
                    headers={"Content-Type": "application/json"},
                    allow_redirects=False,
                    timeout=(3, 4),
                )
        except Veto as ex:
            raise Denied(str(ex)) from ex
        except requests.RequestException as ex:
            if not self.boundary.started:
                raise Denied("写入前网络连接失败") from ex
            raise OSError("交易响应缺失") from ex
        finally:
            self.boundary = None
            self.latest = None
        ns = time.monotonic_ns()
        self.next_read = 0
        code = response.status_code
        self.last_receipt = dict(
            action=c.action,
            status=code,
            ns=ns,
            at=datetime.now(UTC),
            request_ns=trace.request_ns,
            connected_ns=trace.connected_ns,
            reserved=self.writer.used_reservation,
            final_quote=confirmed,
        )
        if method == "DELETE" and code == 204:
            return
        row = response.json(parse_float=Decimal) if response.content else {}
        self.last_receipt["raw"] = row
        if method == "POST" and code in {200, 201}:
            self.batch.append((ns, [(report(row, c.ref), row)], None))
            return
        # 唯一引用冲突也可能是历史受理，不作为新拒绝释放。
        if (
            method == "POST"
            and code in {400, 403, 422}
            and isinstance(row, dict)
            and "client_order_id" not in str(row.get("message", "")).lower()
        ):
            raise Refused(f"Alpaca 拒绝提交 {code} {row.get('code')}")
        raise OSError("交易结果须按原票核对")

    def inputs(self):
        """回读完成直接唤醒账户，无定时轮询附加等待。"""
        return [self.rx]

    def _start(self, kind, args, fn, *params):
        """同一轮只读请求串行执行，避免交叠账户快照。"""
        future = self.pool.submit(fn, *params)
        self.job = (kind, args, future)
        future.add_done_callback(lambda _: self.tx.sendall(b"1"))

    def _sample(self, check):
        """下单资格和可用资金先核。断线后仍用当前授权的订阅，禁止沿用旧连接缓存。"""
        if self.stream.socket is None or self.stream.failure:
            self.stream.start()
        proof = self.permissions() if check else None
        snapshot = self.snapshot(warm=True) if check else None
        if check:
            proof["request_window"] = self.writer.reserve_next(1.25)
        return proof, snapshot, self.stream.sample()

    def prepare_manual(self, a, expected):
        """独立核账取价。策略暂停、故障或未订阅采样时同样可以人工处置。"""
        if (
            expected != a.epoch
            or a.all_stopped
            or not a.connected
            or self.job
            or a.unsettled
            or a.proposals
        ):
            raise Denied("人工委托须核清原单、账户回读和最新权限")
        self.latest = None
        args = dict(
            epoch=expected, attempts=len(a.command_ids), demand=time.monotonic_ns()
        )
        self._start("manual", args, self._sample, True)

    def sample(self, service, row, ns):
        """接到策略输入需求就记录。保留实际需求、补齐行情和排队的各自起点。"""
        key = row.event_id
        a = service.a
        if self.available and self.available[:2] == (key, a.epoch):
            _, _, received = self.available
            self.available = None
            return received
        if self.job is None:
            self.available = None
            # 只有无在途单时才借用交易连接。收回本轮余额前普通委托不能进入写会话。
            self.latest = None
            args = dict(key=key, demand=ns, epoch=a.epoch, attempts=len(a.command_ids))
            a.record("sample", stage="demand", **args)
            a.commit()
            self._start("market", args, self._sample, not a.unsettled)
        return None

    def _failure(self, a, kind, args, error):
        """保留缺报。持续连接错误只停普通交易，继续查已发送原票。"""
        status = (
            error.response.status_code
            if isinstance(error, requests.HTTPError)
            else None
        )
        temporary = (
            status in {429, 500, 502, 503, 504}
            or isinstance(
                error,
                (
                    TimeoutError,
                    ConnectionError,
                    WebSocketException,
                    requests.Timeout,
                    requests.ConnectionError,
                ),
            )
            and not isinstance(error, requests.exceptions.SSLError)
        )
        self.failures += 1
        detail = dict(
            operation=kind,
            error=type(error).__name__,
            status=status,
            attempt=self.failures,
        )
        self.latest = None
        self.next_read = time.monotonic() + min(10, self.failures * 2)
        if kind == "market":
            a.quotes.clear()
            self.available = (args["key"], args["epoch"], time.monotonic_ns())
            a.record("sample", stage="missing", **args, **detail)
        else:
            a.record("diagnostic", **detail)
        if kind == "recheck" or status == 429 or not temporary or self.failures >= 3:
            a.mismatch("alpaca_read", detail)
        a.commit()

    @staticmethod
    def _older_listing(a, ref, snap, raw):
        """只识别同一原票已撤后，整户接口仍返回撤单前版本的情况。"""
        order = a.orders[ref]
        last = order.report
        if (
            not last
            or not order.settled
            or last.state != "canceled"
            or last.filled
            or snap.account != a.scope.account
            or snap.open_tickets != (last.ticket,)
            or snap.positions != a.net()
            or a.cash_check(snap) is None
        ):
            return False
        previous = report(raw["open"][0])
        return (
            previous.at < last.at
            and previous.state in {"pending", "working", "canceling"}
            and previous.model_copy(update={"at": last.at, "state": last.state}) == last
        )

    def _complete(self, service, kind, args, result):
        """先收原票、逐笔与快照，再把行情交给策略。旧回读不能覆盖新写入。"""
        a = service.a
        if kind == "lookup":
            self.missing = self.missing + 1 if result[0][2].get("missing") else 0
            for ns, facts, info in result:
                a.mark(ns)
                a.record("observation", ns=ns, **info)
                if self.missing == 3:
                    a.mismatch("submission_unknown", info)
                service.ingest(ns, facts)
                service.drain()
            if a.unsettled:
                # 查无原单不能推断未受理。转为低频核对，不重发，也不释放该笔占用。
                self.next_read = time.monotonic() + min(
                    60, 0.5 * 2 ** min(self.missing, 7)
                )
            else:
                self._start(
                    "confirm", (len(a.command_ids), result[0][2]["ref"]), self.snapshot
                )
            return
        if kind in {"confirm", "recheck"}:
            ns, snap, raw = result
            attempts, ref = args
            if attempts != len(a.command_ids) or a.unsettled:
                a.record("observation", discard="obsolete_snapshot", raw=raw)
            elif kind == "confirm" and self._older_listing(a, ref, snap, raw):
                # 先撤销整户可信度并保存矛盾原件，再完整回读一次。
                self.latest = None
                a.mark(ns)
                a.record(
                    "snapshot",
                    snapshot=snap,
                    matched=False,
                    raw=raw,
                    cash_delta=snap.cash - a.cash,
                    reason="older_open_order",
                    ref=ref,
                )
                a.commit()
                self._start("recheck", args, self.snapshot)
            else:
                service.ingest(ns, [], snap, raw=raw)
            return
        proof, balance, (ns, valid, obs) = result
        self.latest = None
        if balance and args["attempts"] == len(a.command_ids) and not a.unsettled:
            before, snap, raw = balance
            a.mark(before)
            if a.reconcile(snap, raw):
                self.latest = (snap, raw["balance"]["buying_power"])
            elif (
                kind == "manual" and not snap.open_tickets and snap.positions == a.net()
            ):
                # 现金未核清时只提供原仓证据。禁止把该读数用于新增风险或策略写入。
                self.latest = (snap, None)
        a.quotes.clear()
        if kind == "manual":
            a.mark(ns)
            a.record("observation", operation=kind, ns=ns, proof=proof, **args, **obs)
            a.commit()
            try:
                if (
                    args["epoch"] != a.epoch
                    or self.stream.failure
                    or self.latest is None
                ):
                    service.finish_manual("账户、行情或许可发生变化，人工指令未执行")
                    return
                for q in valid.values():
                    a.mark(obs["received"][q.symbol])
                    a.receive(q)
                service.finish_manual()
            finally:
                self.latest = None
                a.quotes.clear()
            return
        if args["epoch"] != a.epoch or self.stream.failure:
            self.latest = None
            cause = "epoch_changed" if args["epoch"] != a.epoch else "market_disconnect"
            a.record(
                "sample",
                stage="discard",
                reason=cause,
                **args,
                ns=ns,
                proof=proof,
                **obs,
            )
            if args["epoch"] == a.epoch:
                self.available = (args["key"], a.epoch, ns)
            return
        for q in valid.values():
            a.mark(obs["received"][q.symbol])
            a.receive(q)
        a.mark(ns)
        a.record("sample", stage="received", **args, ns=ns, proof=proof, **obs)
        self.available = (args["key"], a.epoch, max(ns, balance[0]) if balance else ns)

    def pump(self, service):
        """读线程不持有账户。终态早到、未决撤单、响应丢失均主动查原引用。"""
        a = service.a
        if self.stream.failure and self.disconnected != self.stream.connection:
            self.disconnected = self.stream.connection
            self.latest = None
            a.quotes.clear()
            a.record(
                "diagnostic",
                operation="market_disconnect",
                connection=self.disconnected,
                error=type(self.stream.failure).__name__,
            )
        if self.last_receipt:
            a.record("observation", **self.last_receipt)
            if self.last_receipt["status"] in {401, 403, 429}:
                a.mismatch("alpaca_write_access", self.last_receipt)
            self.last_receipt = None
        if self.job:
            try:
                self.rx.recv(1)
            except BlockingIOError:
                return
            kind, args, future = self.job
            self.job = None
            try:
                result = future.result()
            except (requests.RequestException, OSError, WebSocketException) as ex:
                self._failure(a, kind, args, ex)
                if kind == "manual":
                    service.finish_manual("人工委托独立回读失败，未执行")
                return
            self.failures = 0
            self._complete(service, kind, args, result)
        if not self.job and a.unsettled and time.monotonic() >= self.next_read:
            o = next(a.working())
            self._start(
                "lookup",
                None,
                self.lookup,
                o.initial.ref,
                o.ticket,
                o.filled,
                o.initial.expires_at - timedelta(minutes=5),
            )
