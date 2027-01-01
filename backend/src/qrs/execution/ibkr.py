"""盈透模拟适配器。官方连接收发同票，独立回读核对仓位、美元现金、原始委托和逐笔。"""

import re
import select
import time
from copy import copy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ibapi.const import UNSET_DECIMAL, UNSET_DOUBLE
from ibapi.contract import Contract
from ibapi.execution import ExecutionFilter
from ibapi.order import Order
from ibapi.order_cancel import OrderCancel

from qrs.storage.locking import ResourceBusy, exclusive_lock

from .account import Denied
from .contracts import EASTERN, Quote, Snapshot
from .ib_events import (
    DEFAULT_STOP_TRIGGER,
    STATES,
    Terms,
    commission,
    instrument,
    number,
    original,
    progress,
    stamp,
    trade,
)
from .ib_socket import Incoming, Socket
from .journal import as_bytes
from .market import MAX_WATCH_SECONDS, Capacity, Market, MinuteArchive, Minutes, reserve

MARKET_REQUESTS = 36
MARKET_WINDOW = 1.01
# 本地按每条连接每秒 50 条封顶。收尾保留 3 条退订，另给保护、撤单和退出留出空间。
INQUIRY_LIMIT = 45
ORDER_LIMIT = 47


def quote_tick(event):
    """写前回放和正常消费共用官方字段解释。未设值不能延用上一帧的量。"""
    _, field, *values = event.args
    if event.name == "marketDataType":
        return "type", field
    if event.name == "tickPrice" and field in {1, 2}:
        return ("bid" if field == 1 else "ask"), (
            values[0] if values[0] != UNSET_DOUBLE else None
        )
    if event.name == "tickSize" and field in {0, 3}:
        return ("bid_size" if field == 0 else "ask_size"), (
            values[0] if values[0] != UNSET_DECIMAL else None
        )


def settled_usd(at, schedule, amount):
    """按美东当日读取美元已结算余额。每个日期报累计值，未来款项不能提前使用。"""
    if schedule is None:
        return amount
    today = at.astimezone(EASTERN).date()
    previous = None
    current = None
    for record in schedule.split(";"):
        if not re.fullmatch(r"[0-9]{8}:-?[0-9]+(?:\.[0-9]+)?", record):
            raise ValueError("美元结算日期或金额格式错误")
        key, value = record.split(":")
        try:
            day = datetime.strptime(key, "%Y%m%d").date()
        except ValueError as exc:
            raise ValueError("美元结算日期无效") from exc
        if previous is not None and day <= previous:
            raise ValueError("美元结算日期重复或倒序")
        previous = day
        if day == today:
            current = Decimal(value)
    if amount is not None and current != Decimal(amount):
        raise ValueError("当日美元结算余额与分币种回报冲突")
    return current


def _same_receipt(prior, row):
    """核实原票、逐笔或费用的完整内容，允许查询编号和本地接收时间不同。"""

    def fields(values):
        """沿用账本小数表示，使重启后原件仍可直接核对。"""
        return {k: v for k, v in values.items() if k not in {"request", "at", "ns"}}

    return as_bytes(fields(prior)) == as_bytes(fields(row))


def opening_receipts(a, current=None):
    """只读比对开账前逐笔、原费和仍可回读的原件。冲突时保留原有待核状态。"""
    original = a.opening_evidence
    if original is None:
        return {}, {}
    old = {e["entry"]: e for e in original["executions"]}
    fees = {e["entry"]: e for e in original["fees"]}
    if len(old) != len(original["executions"]) or len(fees) != len(original["fees"]):
        raise ValueError("开账逐笔或费用重复")
    for key, row in old.items():
        if key in a.fills or a.scope.trade_day(stamp(row["time"])) >= a.first_day:
            raise Denied("开账原件含本账成交或本交易日未核实的逐笔")
    if current is not None:
        for row in current["executions"]:
            if (prior := old.get(row["entry"])) and not _same_receipt(prior, row):
                raise ValueError("开账前的逐笔与回读冲突")
    matched = {}
    for key in old.keys() & fees.keys():
        fact = Terms.fee(fees[key])
        prior = a.unassigned_fees.get(key) or a.prior_fees.get(key)
        if prior and (prior.currency, prior.amount) != (fact.currency, fact.amount):
            raise ValueError("开账费用与待核或已核原件冲突")
        matched[key] = fact
    if current is not None:
        for row in current["fees"]:
            key = row["entry"]
            if key in old:
                fact = Terms.fee(row)
                prior = (
                    matched.get(key)
                    or a.unassigned_fees.get(key)
                    or a.prior_fees.get(key)
                )
                if prior and (prior.currency, prior.amount) != (
                    fact.currency,
                    fact.amount,
                ):
                    raise ValueError("开账费用与回读冲突")
    return old, matched


class Inquiry:
    """先核齐本次账户基线，继续监听余额和持仓变化。原单与逐笔始终走交易回调。"""

    def __init__(self, link, *, completed):
        """同一连接至多一次账户查询，所有请求编号独立。"""
        self.link = link
        self.at = datetime.now(UTC)
        self.deadline = time.monotonic() + 30
        self.cash_id = link.next()
        self.fill_id = link.next()
        self.required = {
            "accountDownloadEnd",
            "accountUpdateMultiEnd",
            "positionEnd",
            "openOrderEnd",
            "execDetailsEnd",
        }
        if completed:
            self.required.add("completedOrdersEnd")
        self.positions = {}
        self.portfolio = {}
        self.cash = {}
        self.values = {}
        self.orders = {}
        self.earlier_orders = []
        self.done = {}
        self.executions = {}
        self.fees = {}
        self.statuses = []
        self.complete = completed

    def start(self):
        """先打开只读查询，再等每项独立完成。"""
        api = self.link.api
        api.reqAccountUpdates(True, self.link.account)
        api.reqAccountUpdatesMulti(self.cash_id, self.link.account, "", False)
        api.reqPositions()
        api.reqAllOpenOrders()
        if self.complete:
            api.reqCompletedOrders(False)
        api.reqExecutions(self.fill_id, ExecutionFilter())
        self.link.pacing.extend([time.monotonic()] * (5 + int(self.complete)))

    def accept(self, e, row):
        """只接收相应账户、当次查询号及实际到达的字段。"""
        name = e.name
        args = e.args
        account = self.link.account
        if name in self.required:
            if name == "execDetailsEnd" and args[0] != self.fill_id:
                return
            if name == "accountUpdateMultiEnd" and args[0] != self.cash_id:
                return
            if name == "accountDownloadEnd" and args[0] != account:
                raise PermissionError("估值回报账户变化")
            self.required.remove(name)
        elif name == "position":
            who, c, qty, cost = args
            if who != account:
                raise PermissionError("持仓回报账户变化")
            self.positions[c.conId] = dict(
                contract=instrument(c), quantity=number(qty), cost=cost, at=e.at
            )
        elif name == "updatePortfolio":
            c, qty, price, value, cost, unrealized, realized, who = args
            if who != account:
                raise PermissionError("估值回报账户变化")
            self.portfolio[c.conId] = dict(
                contract=instrument(c),
                quantity=number(qty),
                price=price,
                value=value,
                cost=cost,
                unrealized=unrealized,
                realized=realized,
                at=e.at,
            )
        elif name == "updateAccountValue":
            key, value, currency, who = args
            if who != account:
                raise PermissionError("估值身份变化")
            if key in {
                "AccountReady",
                "NetLiquidation",
                "AvailableFunds",
                "TotalCashValue",
                "SettledCashByDate",
                "AccruedCash",
            }:
                self.values[key, currency] = value
        elif name == "accountUpdateMulti":
            request, who, model, key, value, currency = args
            if request != self.cash_id:
                return
            if who != account or model:
                raise PermissionError("分币种现金身份变化")
            key = key.removeprefix("$LEDGER-")
            if key in {"CashBalance", "SettledCash"} and currency != "BASE":
                self.cash.setdefault(currency, {})[key] = value
        elif name == "openOrder":
            ticket = row["ticket"]
            if prior := self.orders.get(ticket):
                self.earlier_orders.append(prior)
            self.orders[ticket] = row
        elif name == "orderStatus":
            self.statuses.append(row)
        elif name == "completedOrder":
            prior = self.done.setdefault(row["perm"], row)
            if prior is not row and not _same_receipt(prior, row):
                raise ValueError("已结束单的永久编号对应冲突原件")
        elif name in {"execDetails", "commissionAndFeesReport"}:
            records = self.executions if name == "execDetails" else self.fees
            prior = records.setdefault(row["entry"], row)
            if prior is not row and not _same_receipt(prior, row):
                raise ValueError(f"{name} 同一逐笔或费用回报内容冲突")

    def end(self, *, subscribed=True):
        """明确释放估值与持仓订阅，不遗留第二个估值请求。"""
        api = self.link.api
        if api.isConnected():
            api.cancelAccountUpdatesMulti(self.cash_id)
            if subscribed:
                self.link.cancel_account()
            api.cancelPositions()
            self.link.pacing.extend([time.monotonic()] * (2 + int(subscribed)))

    def change(self, e):
        """增量只用于否定已有依据。未更新的字段保留原回读时刻，不拼接整户。"""
        args = e.args
        if e.name == "accountUpdateMulti":
            request, who, model, key, value, currency = args
            if request != self.cash_id:
                return None
            if who != self.link.account or model:
                raise PermissionError("分币种增量身份不符")
            key = key.removeprefix("$LEDGER-")
            if currency == "BASE" or key not in {"CashBalance", "SettledCash"}:
                return None
            if self.cash.get(currency, {}).get(key) != value:
                return dict(field=key, currency=currency, value=value)
        elif e.name == "updateAccountValue":
            key, value, currency, who = args
            if who != self.link.account:
                raise PermissionError("账户增量身份不符")
            if (
                key
                in {
                    "AccountReady",
                    "NetLiquidation",
                    "SettledCashByDate",
                    "AvailableFunds",
                    "TotalCashValue",
                    "AccruedCash",
                }
                and self.values.get((key, currency)) != value
            ):
                return dict(field=key, currency=currency, value=value)
        elif e.name in {"position", "updatePortfolio"}:
            if e.name == "position":
                who, contract, qty, _ = args
                previous = self.positions.get(contract.conId)
            else:
                contract, qty, _, value, *_, who = args
                previous = self.portfolio.get(contract.conId)
            if who != self.link.account:
                raise PermissionError("持仓增量身份不符")
            if (
                not previous
                or previous["quantity"] != number(qty)
                or e.name == "updatePortfolio"
                and previous["value"] != value
            ):
                return dict(field=e.name, contract=instrument(contract), quantity=qty)
        return None

    def snapshot(self):
        """逐项核对原币现金和两路真实数量，保留原始估值。"""
        if self.required:
            raise TimeoutError(f"盈透没有完整回读 {sorted(self.required)}")
        if self.values.get(("AccountReady", "")) != "true":
            raise ValueError("盈透标记账户尚不可用")
        if (
            "CashBalance" not in self.cash.get("USD", {})
            or ("NetLiquidation", "USD") not in self.values
        ):
            raise ValueError("盈透独立美元现金或整户权益未核实")
        raw = dict(
            start=self.at,
            end=datetime.now(UTC),
            cash=self.cash,
            values={f"{k}:{c}": v for (k, c), v in self.values.items()},
            positions=list(self.positions.values()),
            portfolio=list(self.portfolio.values()),
            orders=list(self.orders.values()),
            earlier_orders=self.earlier_orders,
            completed=list(self.done.values()) if self.complete else None,
            executions=list(self.executions.values()),
            fees=list(self.fees.values()),
            statuses=self.statuses,
        )
        quantities = {
            k: q["quantity"] for k, q in self.positions.items() if q["quantity"]
        }
        if quantities != {
            k: q["quantity"] for k, q in self.portfolio.items() if q["quantity"]
        }:
            raise ValueError("盈透估值和持仓数量不同步")
        inventory = {}
        for k, n in quantities.items():
            c = self.positions[k]["contract"]
            priced = self.portfolio[k]["contract"]
            if (
                self.link.gateway.contracts.get(c["symbol"]) != k
                or c["sec_type"] != "STK"
                or c["currency"] != "USD"
                or c["symbol"] in inventory
                or any(
                    c[field] != priced[field]
                    for field in ("symbol", "sec_type", "con_id", "currency")
                )
            ):
                raise ValueError("持仓、估值与冻结的美元股票合约不一致")
            inventory[c["symbol"]] = n
        snap = Snapshot(
            account=self.link.digest,
            at=self.at,
            cash=self.cash["USD"]["CashBalance"],
            settled=settled_usd(
                self.at,
                self.values.get(("SettledCashByDate", "USD")),
                self.cash["USD"].get("SettledCash"),
            ),
            position_values={
                self.positions[k]["contract"]["symbol"]: Decimal(
                    str(self.portfolio[k]["value"])
                )
                for k in quantities
            },
            # 本次独立模拟的美元分币种回读最多显示四位。保留更高精度的成交与费用。
            cash_unit=Decimal("0.0001"),
            currency="USD",
            equity=self.values["NetLiquidation", "USD"],
            positions=inventory,
            open_tickets=tuple(self.orders),
        )
        return snap, raw


# ---------- 独立连接、合约身份与接管 ----------


def stock(symbol, identifier):
    """使用静态核验过的合约号，仍要求网关确认证券、币种和路由。"""
    c = Contract()
    c.symbol = symbol
    c.conId = identifier
    c.secType = "STK"
    c.currency = "USD"
    c.exchange = "SMART"
    return c


class Contracts:
    """只负责本次请求的原生合约核验。准备下一版期间，旧策略和托管沿用当前映射。"""

    def __init__(self, plan):
        """每份映射重新确认原生权限、路由和报价步长。"""
        self.plan = plan
        self.symbols = {k: stock(k, n) for k, n in plan.gateway.contracts.items()}
        self.remaining = list(self.symbols)
        self.pending = {}
        self.found = {}
        self.failure = None

    def request(self, link, count):
        """合约查询分批占用同一连接的消息预算，原仓和交易请求优先。"""
        for _ in range(min(count, len(self.remaining))):
            symbol = self.remaining.pop()
            key = link.next()
            self.pending[key] = symbol
            link.api.reqContractDetails(key, self.symbols[symbol])
            link.pacing.append(time.monotonic())

    def match(self, prices):
        """两个网关须使用相同合约、主交易所和价格步长。"""
        if self.found.keys() != prices.found.keys() or any(
            prices.found[s][field] != row[field]
            for s, row in self.found.items()
            for field in ("contract", "primary", "min_tick")
        ):
            raise Denied("行情和交易连接的合约身份或价格步长不符")

    @staticmethod
    def retain(details, positions):
        """换版或重连须继续支持原仓的止损委托，独立于新策略的开仓要求。"""
        for lot in positions.values():
            if (
                lot.qty
                and lot.stop
                and (
                    lot.symbol not in details
                    or not {"STP", "GTC"}
                    <= set(details[lot.symbol]["orders"].split(","))
                )
            ):
                raise Denied(f"缺少原仓的持续止损能力 {lot.symbol}")

    def accept(self, e):
        """每份合约仅接受一个明确结果和一次完成回调。"""
        if e.name not in {"contractDetails", "contractDetailsEnd"}:
            raise ValueError(f"合约核验期间收到意外回调 {e.name}")
        k = e.args[0]
        symbol = self.pending[k]
        if e.name == "contractDetailsEnd":
            if symbol not in self.found:
                raise ValueError(f"缺少合约 {symbol}")
            del self.pending[k]
            return
        d = e.args[1]
        c = d.contract
        if (
            symbol in self.found
            or c.conId != self.plan.gateway.contracts[symbol]
            or c.symbol != symbol
            or c.currency != "USD"
            or c.secType != "STK"
            or c.exchange != "SMART"
            or not c.primaryExchange
            or d.minTick <= 0
            or self.plan.scope.tick % Decimal(str(d.minTick))
        ):
            raise ValueError(f"合约、币种或价格步长不匹配 {symbol}")
        kinds = set(d.orderTypes.split(","))
        need = {"LMT", "DAY"}
        if self.plan.scope.protection == "required" or any(
            p.symbol == symbol and p.protect_at for p in self.plan.adopted
        ):
            need.update(["STP", "GTC"])
        if not need <= kinds:
            raise PermissionError(f"合约缺少委托能力 {symbol} {sorted(need - kinds)}")
        self.symbols[symbol].primaryExchange = c.primaryExchange
        self.found[symbol] = dict(
            contract=instrument(c),
            primary=c.primaryExchange,
            orders=d.orderTypes,
            min_tick=d.minTick,
            zone=d.timeZoneId,
            hours=d.liquidHours,
        )


class Interactive:
    """每个账户只有一个官方客户端。发送、查询与订阅在同一个账户线程调度。"""

    capabilities = frozenset(
        {"limit", "cancel", "lookup", "fills", "per_fill", "gtc_stop", "same_ticket"}
    )

    def __init__(self, plan, resources):
        """仅装配已冻结的独立模拟账户。"""
        self.plan = plan
        self.s = s = plan.scope
        self.g = g = plan.gateway
        if not g or s.environment != "paper" or s.broker != "ibkr":
            raise PermissionError("本入口未验收实盘")
        self.link = Socket(resources.quota, g, s.account, market_only=g.market_only)
        # 行情连接只持有其客户号和行情配额。整户回读、发送和原票始终属于交易连接。
        self.feed = (
            Socket(resources.market_quota, g.source, g.source.account, market_only=True)
            if g.source
            else self.link
        )
        self.api = self.link.api
        self.resources = resources
        self.terms = Terms(g)
        self.prior_executions = {}
        self.market = Market(g, s.max_age)
        self.retired = {}
        self.releasing = {}
        self.minutes = Minutes()
        self.symbols = {k: stock(k, i) for k, i in g.contracts.items()}
        self.checking = None
        self.abandoned = set()
        self.change_deadline = 0
        self.readonly = True
        self.identity = None
        self.batch = []
        self.proof = None
        self.baseline = None
        self.query = None
        self.live = None
        self.account_changed = False
        self.account_lock = False
        self.account_conflict = False
        self.last_sample = None
        self.reused = False
        self.current = None
        self.next_check = 0
        self.latest_change = datetime.min.replace(tzinfo=UTC)
        self.reservation_dirty = False
        self.limited = 0
        self.schedule_at = 0
        self.rotate_after = 0
        self.market_active = False
        self.feed_failed = False
        self.stream = None
        self.opens = self.closes = None
        self.minute_end = None
        self.latest_minute = None
        self.archive = None
        self.history = {}
        self.history_failures = {}
        self.history_retired = set()
        self.history_at = 0
        self.coverage_at = 0
        self.watchlist = ()
        self.data_events = []
        self.account = None

    @staticmethod
    def hours(scope):
        """常规交易所日历和冻结授权分别有效。"""
        import exchange_calendars as calendars

        cal = calendars.get_calendar("XNYS")
        day = scope.trade_day(scope.start).isoformat()
        left = cal.session_open(day).to_pydatetime()
        right = cal.session_close(day).to_pydatetime()
        if not left <= scope.start < scope.end <= right:
            raise Denied("非授权常规交易时段")
        return left, right

    def connect(self):
        """首次握手尚未托管，等待全部合约回读成功。"""
        self.opens, self.closes = self.hours(self.s)
        self.proof = self.link.connect()
        self.identity = ("ibkr", "paper", self.link.digest)
        check = self._contracts(self.link)
        self.symbols = check.symbols
        self.proof["contracts"] = check.found
        self.proof["messages"] = self.link.messages.copy()
        self.proof["quotes"] = self.g.quotes
        if self.feed is not self.link:
            source = self.feed.connect()
            prices = self._contracts(self.feed)
            check.match(prices)
            self.proof["market_source"] = dict(
                source,
                account=self.feed.digest,
                contracts=prices.found,
                messages=self.feed.messages.copy(),
            )

    def _contracts(self, link):
        """每个连接单独检查交易所、币种、合约号和价格步长。"""
        check = Contracts(self.plan)

        def process(e):
            """连接身份与合约详情走各自的校验。"""
            if not link.header(e):
                check.accept(e)

        while check.remaining:
            check.request(link, self._budget(32, link=link, wait=True))
            link.wait(lambda: not check.pending, process, 20)
        return check

    # ---------- 原连接核实下一份发布，逐笔、止损和控制仍由正常循环处理 ----------

    def _compatible(self, plan, at):
        """同日保留分钟席位。换日须在新场开盘前完成下一组合约核对。"""
        g = plan.gateway
        changing = {"contracts", "priority", "bars", "rotation_seconds", "record_only"}
        left, right = self.hours(plan.scope)
        if (
            not g
            or g.market_only
            or self.g.model_dump(exclude=changing) != g.model_dump(exclude=changing)
            or self.identity != ("ibkr", plan.scope.environment, plan.scope.account)
            or any(v != g.contracts.get(s, v) for s, v in self.g.contracts.items())
            or self.g.quotes != "ibkr"
            and g != self.g
        ):
            raise Denied("同一连接只能沿用原网关、行情源和既有合约身份")
        if left == self.opens:
            if g != self.g or at >= plan.scope.end:
                raise Denied("当场合约与订阅必须保持一致，授权应仍有效")
        elif not self.closes <= at < left or left <= self.opens:
            raise Denied("换日仅限本场收盘后至下一场开盘前")
        return left, right

    def begin_change(self, plan, at):
        """仅启动原生合约确认，不改活跃映射或权限。"""
        self._compatible(plan, at)
        if self.checking:
            raise Denied("已有待核合约")
        self.checking = {self.link: Contracts(plan)}
        if self.feed is not self.link:
            self.checking[self.feed] = Contracts(plan)
        self.change_deadline = time.monotonic() + 20

    def change_ready(self):
        """请求与在场行情共用节流。出错、超时或响应不完整保留当前版本。"""
        now = time.monotonic()
        if now >= self.change_deadline:
            raise Denied("待换版本的合约请求超时")
        for link, check in self.checking.items():
            if check.failure:
                raise Denied(check.failure)
            if link.receipts.loss or not link.api.isConnected():
                raise Denied("合约核对期间连接失效")
        if self.releasing:
            return False
        for link, check in self.checking.items():
            check.request(link, self._budget(30, link=link))
        if self.query or any(c.remaining or c.pending for c in self.checking.values()):
            return False
        if self.feed is not self.link:
            self.checking[self.link].match(self.checking[self.feed])
        return True

    def abandon_change(self):
        """已申请的编号不复用。晚到的合同不能改变当前版本。"""
        if self.checking:
            for link, check in self.checking.items():
                self.abandoned.update((link, k) for k in check.pending)
            self.checking = None

    def _contract_reply(self, link, e):
        """核验失败只否决候选。未请求的原生合约回报仍视为连接异常。"""
        if e.name not in {"contractDetails", "contractDetailsEnd", "error"}:
            return False
        if e.name == "error" and e.args[2] in {
            326,
            502,
            504,
            1100,
            1101,
            1102,
            1300,
            2110,
        }:
            return False
        key = e.args[0]
        if (link, key) in self.abandoned:
            self._note(
                "retired", request=key, at=e.at, prior="contracts", source=link.digest
            )
            if e.name == "contractDetailsEnd":
                self.abandoned.remove((link, key))
            return True
        check = self.checking and self.checking.get(link)
        if not check or key not in check.pending:
            if e.name == "error":
                return False
            raise PermissionError("未知的原生合约请求")
        if e.name == "error":
            check.failure = f"合约 {check.pending[key]} 查询失败 {e.args[2]}"
        elif not check.failure:
            try:
                check.accept(e)
            except (PermissionError, ValueError) as error:
                check.failure = str(error)
        return True

    def apply_change(self, plan, at):
        """不重建账户、原票索引和行情连接。跨日的连续成交从新开盘重新计算。"""
        check = self.checking and self.checking[self.link]
        if (
            not check
            or check.plan != plan
            or not self.change_ready()
            or check.found.keys() != plan.gateway.contracts.keys()
        ):
            raise Denied("合约尚未核实")
        left, right = self._compatible(plan, at)
        Contracts.retain(check.found, self.account.positions)
        if left != self.opens:
            if self.history:
                raise Denied("上一交易日的分钟请求尚未结束")
            self.minutes = Minutes()
            self.latest_minute = None
            self.archive = (
                MinuteArchive(left, plan.gateway.strategy_bars)
                if plan.gateway.recover_minutes
                else None
            )
            self.history_failures.clear()
            self.minutes.closed = int(left.timestamp())
            self.minute_end = left + timedelta(minutes=1)
        self.opens, self.closes = left, right
        self.plan, self.s, self.g = plan, plan.scope, plan.gateway
        self.terms.g = self.link.gateway = self.g
        self.symbols = check.symbols
        self.market.configure(self.g, self.s.max_age)
        self.account.quotes.clear()
        self.account.quote_ns.clear()
        self.watchlist = ()
        self.current = self.last_sample = None
        self.reused = False
        self.schedule_at = self.rotate_after = 0
        self.checking = None
        return check.found

    def _start(self, *, completed=True):
        """先释放上一份监听，再建立唯一的新基线。并行的行情连接不会取得该租约。"""
        if self.g.market_only:
            raise Denied("行情会话禁止订阅整户数据")
        if self.account_conflict:
            raise Denied("账户订阅冲突，须核对占用后重新连接")
        if self.query:
            raise RuntimeError("上次整户查询未结束")
        # 旧监听和新基线一并计费。额度不足时保留监听，下一轮再核，不阻塞交易。
        required = 5 + int(completed) + (3 if self.live else 0)
        if self._budget(INQUIRY_LIMIT, link=self.link) < required:
            return False
        if self.live:
            self.live.end()
            self.live = None
        if not self.account_lock:
            self.link.leases.enter_context(
                exclusive_lock(self.link.directory / "account-subscription.lock")
            )
            self.account_lock = True
        self.reused = False
        self.query = Inquiry(self.link, completed=completed)
        self.query.start()
        return True

    def _parse(self, e):
        """将原生回调一次性转换为可核验原件。"""
        match e.name:
            case "openOrder" | "completedOrder":
                return original(e, self.link.account)
            case "orderStatus":
                return progress(e)
            case "execDetails":
                return trade(e, self.link.account)
            case "commissionAndFeesReport":
                return commission(e)

    def _read(self, *, completed=True):
        """独立完整查询，不借用历史账户运行库。"""
        if not self._start(completed=completed):
            raise Denied("盈透整户回读消息额度不足")
        q = self.query

        def receive(e):
            """只读时不交付策略。"""
            if not self.link.header(e):
                q.accept(e, self._parse(e))

        try:
            self.link.wait(lambda: not q.required, receive, 30)
            result = q.snapshot()
            if self.account is not None:
                self.live = q
            return result
        finally:
            self.query = None
            if self.live is not q:
                q.end()

    def verify(self):
        """完整只读核对与交易同一路径。缺少已结束原票屏障时报告失败。"""
        self.api.query_only = True
        self.connect()
        snap, raw = self._read()
        return dict(
            identity=self.identity,
            verification=self.proof,
            snapshot=snap,
            executions=len(raw["executions"]),
            completed=len(raw["completed"]),
            fees=len(raw["fees"]),
            traffic=self.traffic(),
        )

    def traffic(self):
        """同一连接只计一次。分离时按来源和交易端分别保存协议分类。"""
        if self.feed is self.link:
            return [self.link.traffic()]
        return [self.link.traffic(), self.feed.traffic()]

    def _before_account(self, a, row):
        """只排除早于本账首个交易日的逐笔。跨日换版不移动这个边界。"""
        if self.s.trade_day(stamp(row["time"])) >= a.first_day:
            return False
        key = row["entry"]
        prior = self.prior_executions.setdefault(key, row)
        if key in a.fills or not _same_receipt(prior, row):
            raise ValueError("开账前的逐笔与原始记录冲突")
        if pending := a.unassigned_fees.get(key):
            a.prior_fee(pending, row)
        return True

    def _opening_orders(self, raw):
        """首次接管没有原账可追溯。旧条款、在场状态和数量都须在这次回读内稳定。"""
        seen = {}
        states = {}
        for row in [*raw.get("earlier_orders", ()), *raw["orders"], *raw["statuses"]]:
            ticket = row["ticket"]
            state = STATES.get(row["status"])
            if not state or row["status"] == "WarnState":
                raise Denied("首次接管遇到警告或未知状态")
            prior = seen.setdefault((ticket, "ref" in row), row)
            if states.setdefault(ticket, state) != state or (
                prior is not row and not _same_receipt(prior, row)
            ):
                raise Denied("首次接管期间原票已变化")
        for row in raw["statuses"]:
            self.terms.update(row)
        facts = []
        for row in raw["orders"]:
            value = self.terms.update(row)
            if value is None:
                raise Denied("回读未核实完整原票条款和数量")
            facts.append(value)
        return facts

    def _restore_facts(self, a, raw, facts):
        """合并查询中各类回报。账户逐条接收后，下一条才能用最新原票状态裁决。"""
        updates = [(r["ns"], "orderStatus", r, None) for r in raw["statuses"]]
        for row in [*raw.get("earlier_orders", ()), *raw["orders"]]:
            updates.append((row["ns"], "openOrder", row, None))
        # 已结束单可缺客户号和单号。独立依据晚到时，排在取得这份依据的时点。
        receipts = sorted([*raw["statuses"], *raw["executions"]], key=lambda r: r["ns"])
        for row in raw["completed"]:
            if order := a.orders.get(row["ref"]):
                basis = self.terms.completed_basis(row, order, receipts)
                ns = max(row["ns"], basis[1]["ns"]) if basis else row["ns"]
                updates.append((ns, "completedOrder", row, basis))
        updates.extend((item[2], None, item, None) for item in facts)
        for ns, name, row, basis in sorted(updates, key=lambda item: item[0]):
            if name is None:
                yield row
                continue
            ref = row.get("ref", a.tickets.get(row["ticket"]))
            if ref not in a.orders:
                if (
                    name != "orderStatus"
                    or row["status"] not in STATES
                    or row["status"] == "WarnState"
                ):
                    raise Denied("回读遇到未核实原票的警告或未知状态")
                continue

            pair = self._order_report(a, ref, row, ns, name, basis)
            if pair is not None:
                report, original = pair
                if ns != row["ns"]:
                    report = report.model_copy(update={"at": basis[1]["at"]})
                yield report, original, ns, report.at

    def refresh(self, a):
        """首次接管只接受明确归属的原单。恢复时按原票和实际逐笔重新建立对应关系。"""
        Contracts.retain(self.proof["contracts"], a.positions)
        self.account = a
        snap, raw = self._read()
        self.baseline = raw
        facts = []
        first = a.snapshot is None
        if not first:
            # 网关的跨日窗口可能已滚动。整组核对后才解除对应旧费的待核状态。
            old, matched = opening_receipts(a, raw)
            for key, row in old.items():
                self._before_account(a, row)
                if key in matched:
                    a.prior_fee(matched[key], row)
        for ticket in a.tickets:
            client, num = ticket.split(":")
            if int(client) != self.g.client_id:
                raise Denied("原票与当前客户号不一致")
            self.link.number = max(self.link.number, int(num) + 1)
        orders = [*raw.get("earlier_orders", ()), *raw["orders"]]
        for row in [*orders, *raw["completed"]]:
            self.link.number = max(self.link.number, row["order"] + 1)
            if self._crossed(row):
                raise Denied("回读原票与已登记的客户引用冲突")
            if not first and not row["completed"] and row["ref"] not in a.orders:
                raise Denied("网关存在归属不明的在场委托")
        if first:
            facts = self._opening_orders(raw)
        executions = {}
        for entry in a.fills:
            if self.terms.correction(entry):
                raise Denied("历史逐笔含更正，须先核实原账")
        for row in raw["executions"]:
            if first or row["ref"] not in a.orders:
                if not self._before_account(a, row):
                    raise Denied("本交易日存在未归属的逐笔或累计买入，须单独核实")
                continue
            if prior := self.terms.correction(row["entry"]):
                raise Denied(f"盈透逐笔更正 {prior} 与 {row['entry']}，须核实原账")
            f = self.terms.execution(row, a.original_fills.get(row["entry"]))
            if f.entry_id in executions:
                raise ValueError("整户回读出现重复逐笔")
            executions[f.entry_id] = f
            facts.append((f, row, row["ns"], row["at"]))
        for row in raw["fees"]:
            # 整户查询的结束标记只证明本次响应结束。未决原票的逐笔还可能晚到。
            if row["entry"] in self.prior_executions:
                a.prior_fee(
                    self.terms.fee(row), self.prior_executions[row["entry"]], row
                )
            elif (
                row["entry"] in executions
                or row["entry"] in a.fills
                or row["entry"] in a.unassigned_fees
                or (not first and a.unsettled)
            ):
                facts.append((self.terms.fee(row), row, row["ns"], row["at"]))
        if not first:
            facts = self._restore_facts(a, raw, facts)
        self._subscribe()
        return time.monotonic_ns(), facts, snap

    # ---------- 按已登记客户号同票下发，任何结果未知只查原票 ----------

    def allocate(self, c, prior=None):
        """在写前提交中包含未来实际下发的官方客户号和订单号。"""
        if (
            self.readonly
            or self.g.market_only
            or c.op != "submit"
            or c.symbol not in self.s.symbols
            or not self.link.number
            or self.link.number >= 900000
        ):
            raise Denied("客户号、可用票号或模拟发送授权缺失")
        if c.source == "protection" and not self._budget(ORDER_LIMIT, link=self.link):
            raise Denied("盈透交易消息额度不足")
        # 客户编号已前进时不倒退。仅最后一张从未传输的预留票仍可按原编号首挂。
        if prior and prior.ticket == f"{self.g.client_id}:{self.link.number - 1}":
            return prior.ticket
        number = self.link.number
        self.link.number += 1
        return f"{self.g.client_id}:{number}"

    def _pending_quotes(self, symbols, pending):
        """只投影命令依赖的线路。保留队列顺序和原件，连接锁内不派发回调或修改账户。"""
        feed = self.feed
        if (
            self.feed_failed
            or feed.receipts.interrupted
            or feed.receipts.loss
            or not feed.api.isConnected()
        ):
            raise Denied("行情来源已中断")
        if self.g.quotes == "alpaca_iex" and (not self.stream or self.stream.failure):
            raise Denied("单场所行情已中断")
        if feed is not self.link:
            pending = feed.receipts.items.copy()
        lines = {}
        updates = {}
        for e in pending:
            if e.name == "managedAccounts":
                raise Denied("行情来源身份待核实")
            if e.name == "iex":
                kind, data = e.args
                if kind == "market_failure" or (
                    kind == "market_subscription"
                    and set(data["quotes"]) != self.symbols.keys()
                ):
                    raise Denied("单场所行情已中断")
                if kind == "market_invalid_quote" and data["symbol"] in symbols:
                    updates[data["symbol"]] = None
                if kind == "quote" and data.instrument_id in symbols:
                    s = data.instrument_id
                    updates[s] = self._iex_quote(data, e.at)
                continue
            if e.name not in {"error", "marketDataType", "tickPrice", "tickSize"}:
                continue
            key = self.market.requests.get(e.args[0])
            if not key or key[0] != "quote" or key[1] not in symbols:
                continue
            if e.name == "error" or (e.name == "marketDataType" and e.args[1] != 1):
                raise Denied("报价订阅已失效")
            if tick := quote_tick(e):
                if key not in lines:
                    lines[key] = copy(self.market.lines[key])
                updates[key[1]] = lines[key].price(key[1], *tick, e.at, self.s.max_age)
        return updates

    def _confirmed_repeat(self, event, command=None):
        """仅放行同一原件且重算结果与已采纳原票相同的回报，改撤未决时先核实。"""
        if event.name != "orderStatus" and event.args[-2].account != self.link.account:
            return False
        row = self._parse(event)
        ticket = row["ticket"]
        ref = self.account.tickets.get(ticket)
        order = self.account.orders.get(ref)
        if (
            not order
            or order.confirming
            or order.report is None
            or STATES.get(row["status"]) != order.report.state
            or order.pending
            and order.pending is not command
        ):
            return False
        known = self.terms.status if event.name == "orderStatus" else self.terms.terms
        if ticket not in known or not _same_receipt(known[ticket], row):
            return False
        match = self.terms.match(row, order.initial)
        return (
            match is not None
            and match[0].model_copy(update={"at": order.report.at}) == order.report
        )

    def _linked_refs(self, ref, ticket, entry=None):
        """协议只解析逐笔更正号。引用与原票的独立归属均从账户读取。"""
        if entry:
            entry = self.terms.correction(entry, record=False) or entry
        return self.account.linked_refs(ref, ticket, entry)

    def _crossed(self, row):
        """同票或同一逐笔指向别的客户引用时，先核清两方身份。"""
        ref = row["ref"]
        return self._linked_refs(ref, row["ticket"], row.get("entry")) - {ref}

    def _order_changed(self, c, pending):
        """主动撤单核本票。保护和卖出核同标的。买入还要核其他证券对账户的影响。"""
        cancel = c.op == "cancel" and c.source != "protection"

        def affected(ref, ticket, symbol, entry=None):
            """即使回报合约出错，同票也须核查。"""
            if ref == c.ref or ticket == c.ticket:
                return True
            refs = self._linked_refs(ref, ticket, entry)
            if cancel:
                return c.ref in refs
            return (
                c.side == "buy"
                or symbol == c.symbol
                or any(self.account.orders[key].symbol == c.symbol for key in refs)
            )

        for e in pending:
            if e.name == "execDetails":
                _, contract, execution = e.args
                if not affected(
                    execution.orderRef,
                    f"{execution.clientId}:{execution.orderId}",
                    contract.symbol,
                    execution.execId,
                ):
                    continue
                prior = self.account.original_fills.get(execution.execId)
                if (
                    not prior
                    or execution.acctNumber != self.link.account
                    or not _same_receipt(prior, trade(e, self.link.account))
                ):
                    return True
            elif e.name in {"openOrder", "completedOrder"}:
                contract, order, _ = e.args[-3:]
                oid = order.orderId if e.name == "completedOrder" else e.args[0]
                if affected(
                    order.orderRef, f"{order.clientId}:{oid}", contract.symbol
                ) and not self._confirmed_repeat(e, c):
                    return True
            elif e.name in {"orderStatus", "error"}:
                if e.name == "error":
                    if e.args[2] == 2109:
                        continue
                    client = self.g.client_id
                else:
                    client = e.args[8]
                ticket = f"{client}:{e.args[0]}"
                ref = self.account.tickets.get(ticket)
                if e.name == "error" and not ref:
                    continue
                if affected(ref, ticket, None) and (
                    e.name == "error" or not self._confirmed_repeat(e, c)
                ):
                    return True
            elif e.name == "commissionAndFeesReport" and c.side == "buy" and not cancel:
                return True
        return False

    def write(self, c, gate, wire):
        """真实订单、同票增减量与单票取消均要求相同客户号、引用和下发终点。"""
        if (
            self.readonly
            or self.g.market_only
            or not c.ticket
            or c.symbol not in self.symbols
            or c.symbol not in self.s.symbols
            or not self.account
        ):
            raise Denied("当前盈透连接未获模拟写权限")
        client, oid = map(int, c.ticket.split(":"))
        origin = self.account.orders[c.ref]
        if (
            client != self.g.client_id
            or c.ref != origin.initial.ref
            or origin.ticket != c.ticket
        ):
            raise Denied("原客户或票号无法控制")
        if c.op != "submit" and self.terms.bindings.get(c.ref) != (
            c.ticket,
            int(origin.broker_ref or 0),
            self.g.contracts[c.symbol],
        ):
            raise Denied("原订单永久编号或控制权未核实")
        if c.op == "cancel":
            packet = self.api.encode(oid, None, None, OrderCancel())
        else:
            order = Order()
            order.orderId = oid
            order.account = self.link.account
            order.action = c.side.upper()
            order.orderType = "STP" if c.kind == "stop" else "LMT"
            order.tif = c.tif.upper()
            order.outsideRth = False
            order.orderRef = c.ref
            order.totalQuantity = Decimal(c.quantity)
            if Decimal(str(float(c.price))) != c.price:
                raise Denied("协议精度改变价格")
            if c.kind == "stop":
                order.auxPrice = float(c.price)
                order.triggerMethod = DEFAULT_STOP_TRIGGER
            else:
                order.lmtPrice = float(c.price)
            packet = self.api.encode(oid, self.symbols[c.symbol], order, None)

        def review(symbols):
            """在连接锁内按同一批回调重核原单、资金及本次动作所需的行情。"""
            receipts = self.link.receipts
            pending = receipts.items.copy()
            if (
                self.readonly
                or receipts.loss
                or receipts.interrupted
                or any(e.name == "managedAccounts" for e in pending)
            ):
                raise Denied("会话已不可写")
            if self._order_changed(c, pending):
                raise Denied("成交、原票或费用回报已到，须先核实")
            if (
                c.side == "buy"
                and c.op != "cancel"
                and (
                    self.query is not None
                    or self.account_lock
                    and self.live is None
                    or self.account_changed
                    or self.account_conflict
                    or any(
                        event.name == "error"
                        and event.args[2] in {2100, 2101}
                        or self.live
                        and self.live.change(event)
                        for event in pending
                    )
                )
            ):
                raise Denied("账户增量到达，须重新核实资金和原仓")
            limit = (
                INQUIRY_LIMIT if c.side == "buy" and c.op != "cancel" else ORDER_LIMIT
            )
            if not self._budget(limit, link=self.link):
                raise Denied("盈透交易消息额度不足")
            return self._pending_quotes(symbols, pending) if symbols else None

        self.api.transmit(packet, lambda: gate(review), wire)
        self.link.pacing.append(time.monotonic())
        self.latest_change = datetime.now(UTC)
        self.next_check = time.monotonic() + 2

    def _order_report(self, a, ref, row, ns, name, basis=None):
        """恢复和实时回调共用原票裁决。待核时只冻结该票，仍接收独立逐笔。"""
        order = a.orders[ref]
        status = row["status"]
        if name == "completedOrder" and order.settled and order.report:
            # 已结清的证券可以退出新日池。只略过身份、终态和累计量一致的历史回读。
            client, number_id = map(int, order.ticket.split(":"))
            if (
                row["client"] in (0, client)
                and row["order"] in (0, number_id)
                and str(row["perm"]) == order.broker_ref
                and row["contract"]["symbol"] == order.symbol
                and STATES.get(status) == order.report.state
                and row["filled"] == order.filled
            ):
                return None
        if status not in STATES:
            # 没有可验证的业务含义时，不能再用旧半份回报凑齐条款。
            self.terms.terms.pop(order.ticket, None)
            self.terms.status.pop(order.ticket, None)
            reason = "ibkr_order_status"
        else:
            pair = self.terms.update(row, order, basis)
            if (
                name == "orderStatus"
                and order.ticket not in self.terms.terms
                and self.terms.matches_previous(row, order)
            ):
                # 沿已确认的条款只准减少覆盖。占用不变，仍须等独立原票才能重新受保。
                prior = order.report
                if STATES[status] == "canceling":
                    fact = prior.model_copy(
                        update={"state": "canceling", "at": row["at"]}
                    )
                    return fact, dict(previous=prior, status=row)
                return None
            if status == "WarnState":
                reason = "ibkr_order_warning"
            elif pair is not None:
                fact, evidence = pair
                if (
                    order.terminal
                    and fact.state in {"filled", "canceled"}
                    and fact.filled != order.report.filled
                ):
                    # 终态累计量变化先恢复占用再停单，只接受更高的已核累计量。
                    order.validate_terms(fact)
                    conflict = dict(previous=order.report, current=evidence, ns=ns)
                    a.mark(ns)
                    if fact.filled > order.report.filled:
                        a.await_report(
                            ref,
                            conflict,
                            row["at"],
                            required="filled" if fact.state == "filled" else "terminal",
                        )
                    a.mismatch("ibkr_terminal_quantity", conflict)
                    if fact.filled < order.report.filled:
                        return None
                if (
                    order.aborted
                    and order.initial.action in a.writes
                    and fact.state in {"inactive", "canceled", "rejected"}
                    and not fact.filled
                ):
                    # 已经实际写出并收到明确拒绝。后续同票零成仅是附加证据。
                    order.validate_terms(fact)
                    a.record(
                        "observation", stage="refused_receipt", ref=ref, raw=evidence
                    )
                    return None
                if fact.state not in {"canceled", "rejected"} or (
                    order.verification != "filled"
                    and evidence["terms"]["status"] != "Filled"
                ):
                    return pair
                # 全成与零撤交错。两条原件均不能单独释放占用。
                reason = "ibkr_order_conflict"
                row = dict(evidence, ns=ns, event=name, at=row["at"])
            elif STATES[status] not in {"filled", "canceled"} and (
                not order.report or order.terminal
            ):
                a.record("observation", stage="await_terms", raw=row)
                return None
            else:
                reason = None
        a.mark(ns)
        required = "terms"
        if status == "Filled" or reason == "ibkr_order_conflict":
            required = "filled"
        elif STATES.get(status) == "canceled":
            required = "terminal"
        a.await_report(ref, row, row["at"], required=required)
        if reason:
            a.mismatch(reason, row)
        self.latest_change = datetime.now(UTC)
        self.next_check = 0
        return None

    def _handle_order(self, a, e, row, *, queued=False):
        """未知结果不释放原归属。即时逐笔按已持久票号验明，费用单独到达。"""
        fact = None
        name = e.name
        if name in {"openOrder", "completedOrder", "execDetails"}:
            if name != "execDetails":
                self.link.number = max(self.link.number, row["order"] + 1)
            elif row["ref"] not in a.orders and self._before_account(a, row):
                return
            if self._crossed(row):
                self._receipt_failure(a, e, row, None)
                return
        if name in {"openOrder", "completedOrder", "orderStatus"}:
            ref = row.get("ref", a.tickets.get(row["ticket"]))
            if ref not in a.orders:
                if name == "completedOrder":
                    return
                symbol = (
                    row["contract"]["symbol"]
                    if name == "openOrder" and row["action"] == "SELL"
                    else None
                )
                a.mismatch("unknown_order", row, order_symbol=symbol)
                return
            pair = self._order_report(a, ref, row, e.ns, name)
            if pair is None:
                if a.orders[ref].confirming:
                    if queued:
                        a.commit()
                    else:
                        a.flush()
                return
            fact, row = pair
        elif name == "execDetails":
            if row["ref"] not in a.orders:
                a.mismatch(
                    "unknown_execution",
                    row,
                    fill_symbol=row["contract"]["symbol"]
                    if row["side"] != "BOT"
                    else None,
                )
                return
            if prior := self.terms.correction(row["entry"]):
                a.mismatch(
                    "ibkr_execution_correction",
                    dict(prior=prior, raw=row),
                    fill_symbol=row["contract"]["symbol"],
                    related={a.orders[row["ref"]].symbol} - {row["contract"]["symbol"]},
                )
                a.commit()
                return
            fact = self.terms.execution(row, a.original_fills.get(row["entry"]))
        elif name == "commissionAndFeesReport":
            fact = self.terms.fee(row)
            if fact.entry_id in self.prior_executions:
                a.prior_fee(fact, self.prior_executions[fact.entry_id], row)
                return
        if fact is None:
            return
        a.mark(e.ns)
        if a.receive(fact, row, arrived_at=e.at):
            if queued:
                a.commit()
            else:
                a.flush()
            self.schedule_at = 0
            self.latest_change = datetime.now(UTC)
            self.next_check = time.monotonic() + 2

    def _connectivity(self, link, e, a):
        """本机套接字仍在时保留客户号。上游恢复只允许核账和按需重订，不能解除停单。"""
        code = e.args[2]
        events = link.receipts
        self._note("connectivity", code=code, at=e.at, source=link.digest)
        if code == 1102 and not events.interrupted:
            return
        restored = code in {1101, 1102}
        if link is self.feed:
            self.market.quotes.clear()
            if a:
                a.quotes.clear()
                a.quote_ns.clear()
            # 1101 已由上游撤掉全部订阅。旧编号作废，原有十分钟配额记录继续有效。
            if code == 1101:
                self.releasing.clear()
                for k in tuple(self.market.requests):
                    kind, symbol = self.market.drop(k, e.seconds)
                    self.retired[k] = code
                    self._note(
                        "remove",
                        request=k,
                        stream=kind,
                        symbol=symbol,
                        reason=code,
                        seconds=e.seconds,
                        active=len(self.market.lines),
                    )
                self.reservation_dirty = True
            else:
                for line in self.market.lines.values():
                    line.bid = line.ask = line.valid = None
                    if restored:
                        line.since = e.seconds
            self.schedule_at = 0
        if link is self.link and a:
            a.connected = False
            self.account_changed = True
            self.latest_change = e.at
            self.next_check = 0
            if self.query:
                self.live, self.query = self.query, None
        if a and code != 1102:
            a.mismatch("ibkr_connectivity", dict(code=code, source=link.digest))
            a.commit()
        if restored:
            events.restored_ns = e.ns

    def _error(self, e, a, *, link=None):
        """只释放出错的请求。受理未明的订单错误仍需查询，不能充当撤单或拒绝终态。"""
        request, _, code, text, *_ = e.args
        link = link or self.link
        if code in {1100, 1101, 1102, 2110}:
            self._connectivity(link, e, a)
            return
        if link is self.feed and request in self.history:
            self._end_history(request, e.at, problem=f"ibkr_{code}")
            return
        if link is self.feed and request in self.history_retired:
            self._note("retired", request=request, at=e.at, prior="history", code=code)
            return
        if link is self.link and a and code in {2100, 2101}:
            if link.cancelled(e):
                return
            # 上游已撤销本连接的估值权限。保留原票与保护，不能向其他客户抢回订阅。
            self.account_conflict = True
            if current := self.query or self.live:
                current.end(subscribed=False)
            self.live = self.query = None
            a.mismatch("ibkr_account_subscription", dict(code=code, at=e.at))
            a.commit()
            return
        if link is self.feed and request in self.market.requests:
            self._note(
                "market_error",
                request=request,
                code=code,
                at=e.at,
                message=text.replace(link.account, "[account]")[:300],
            )
            self._remove(request, e.seconds, code)
            if a:
                a.quotes = self._strategy_quotes()
            return
        if (
            link is self.feed
            and request in self.retired
            and code
            in {
                300,
                354,
                420,
                10089,
                10090,
                10091,
                10197,
            }
        ):
            self._note(
                "retired",
                request=request,
                code=code,
                at=e.at,
                prior=self.retired[request],
            )
            return
        if (
            link is self.link
            and a
            and (ref := a.tickets.get(f"{self.g.client_id}:{request}"))
        ):
            a.mark(e.ns)
            o = a.orders[ref]
            raw = dict(
                ref=ref,
                request=request,
                code=code,
                at=e.at,
                ns=e.ns,
                message=text.replace(link.account, "[account]"),
            )
            a.record("observation", stage="order_error", **raw)
            if (
                code == 201
                and o.pending
                and o.pending.op == "submit"
                and not o.filled
                and not o.report
                and not o.confirming
            ):
                a.record("refused", action=o.pending.action, reason="ibkr_201")
            elif (
                code in {104, 10148}
                and not o.aborted
                and (not o.report or o.report.state != "filled")
            ):
                # 已经看到零撤也须重新占用。只能由足额原票和逐笔解除。
                a.await_report(ref, raw, e.at, required="filled")
                a.mismatch("ibkr_order_result", raw)
            elif code != 2109 and not o.aborted and not o.terminal:
                # 202 只证明收到撤单提示，仍需确切累计量。
                required = "terminal" if code == 202 else "terms"
                a.await_report(ref, raw, e.at, required=required)
                if code != 202:
                    a.mismatch("ibkr_order_result", raw)
            elif code not in {202, 2109} and not o.settled:
                a.mismatch("ibkr_order_result", raw)
            self.next_check = 0
            a.commit()
            return
        link.header(e)

    # ---------- 行情分配与回调。正式交易和只读验收共用本段 ----------

    def _subscribe(self):
        """固定使用签收的独立行情源。任何一方断线均不切换。"""
        if self.g.quotes == "ibkr":
            self.feed.api.reqMarketDataType(1)
            self.feed.pacing.append(time.monotonic())
            if self.g.bars:
                at = self.account.clock() if self.account else datetime.now(UTC)
                start = max(at.replace(second=0, microsecond=0), self.opens)
                self.minutes.closed = int(start.timestamp())
                self.minute_end = min(start, self.closes) + timedelta(minutes=1)
                if self.g.recover_minutes and not self.api.market_only:
                    self.archive = MinuteArchive(self.opens, self.g.strategy_bars)
                if self.archive and self.account is not None:
                    sources = self.account.session_sources
                    if start >= self.closes and not any(
                        row["kind"] == "minute" for row in sources
                    ):
                        self.archive.resume_close(
                            self.account.session_bars, self.g.contracts, self.closes
                        )
                    else:
                        self.archive.restore_minutes(
                            self.account.session_bars,
                            sources,
                            self.g.contracts,
                            min(start, self.closes),
                        )
            self.market_active = True
            return
        from qrs.data.instruments.subscription import InstrumentSubscription
        from qrs.data.sources.us.alpaca.stream import (
            AlpacaMarketData,
            MarketDataConfig,
            alpaca_credentials,
        )

        from .release import stock_quota

        keys = alpaca_credentials()
        directory = stock_quota(self.resources.settings, keys[0])
        if directory != self.resources.market_quota:
            raise Denied("单场所行情凭据在订阅前变化")
        self.link.leases.enter_context(exclusive_lock(directory / "stream.lock"))
        cfg = MarketDataConfig(
            feed="iex", max_symbols=2, validation_scope="engineering"
        )
        self.stream = AlpacaMarketData(cfg, self, direct=True, quotes_only=True)
        self.stream.start(
            [
                InstrumentSubscription(symbol=s, instrument_id=s, con_id=k)
                for s, k in self.g.contracts.items()
            ],
            keys=keys,
        )
        self.proof["subscription"] = self.stream.subscription
        self.proof["stream"] = self.g.iex_key_digest

    def put(self, item, timeout):
        """复用共享订阅接收线程。保留解码前时点，分钟与修订不参与报价。"""
        kind, data = item
        if kind != "bar":
            ns = self.stream.received_ns or time.monotonic_ns()
            self.link.receipts.push(
                Incoming(ns, datetime.now(UTC), "iex", (kind, data))
            )

    def _iex_quote(self, data, at):
        """原始手数必须为正。账户只取实时双边定价，不把整手当成可成交股数。"""
        if (
            data.feed != "iex"
            or data.provider != "alpaca"
            or data.coverage != "single_venue_iex"
            or data.instrument_id not in self.symbols
            or data.timestamp_semantics != "exchange"
        ):
            raise Denied("收到未登记的单场所行情")
        if self.feed_failed or not data.bid_lots or not data.ask_lots:
            return None
        q = Quote(
            symbol=data.instrument_id,
            bid=data.bid,
            ask=data.ask,
            bid_at=data.market_at,
            ask_at=data.market_at,
        )
        return (
            q
            if q.fresh(at, self.s.max_age) and data.market_at <= data.received_at <= at
            else None
        )

    def _iex(self, e, a):
        """单场所双边使用交易所事件时间。断流保留交易连接的查单和撤单能力。"""
        kind, data = e.args
        book = self.market.quotes
        if kind == "quote":
            s = data.instrument_id
            q = self._iex_quote(data, e.at)
            if q is not None:
                book[s] = q
            else:
                book.pop(s, None)
            self._note(
                "price", symbol=s, at=e.at, ns=e.ns, raw=data, valid=q is not None
            )
            if a:
                self._deliver(a, e, s, q)
            return
        if kind == "market_invalid_quote":
            book.pop(data["symbol"], None)
            if a:
                self._deliver(a, e, data["symbol"], None)
        elif kind == "market_failure":
            self._lost_market(a, ConnectionError(data["error_type"]))
        elif (
            kind != "market_subscription" or set(data["quotes"]) != self.symbols.keys()
        ):
            self._lost_market(a, ConnectionError("独立订阅范围发生变化"))
        self._note(kind, at=e.at, ns=e.ns, data=data)

    def _note(self, kind, **values):
        """按处理顺序保留观察原件。换订和配额事件同时保留本机时刻。"""
        if (self.g.record_only or self.account is None) and "at" not in values:
            values["at"] = datetime.now(UTC)
        self.data_events.append(dict(kind=kind, **values))

    def _stage_market(self, account):
        """把已接收的行情原件交给账户当前批次，由账户统一提交。"""
        if self.data_events:
            account.record("observation", stage="market", events=self.data_events)
            self.data_events = []

    def _strategy_quotes(self):
        """恢复报价缓存时也只交付交易账户声明的标的。"""
        book = self.market.quotes
        if not self.g.record_only:
            return dict(book)
        return {k: v for k, v in book.items() if k in self.s.symbols}

    def _budget(self, limit=MARKET_REQUESTS, *, link=None, wait=False):
        """统计实际发送后的时间。仅握手和退出允许等待，账户循环拿不到额度就让出。"""
        history = (self.feed if link is None else link).pacing
        while True:
            now = time.monotonic()
            history[:] = [t for t in history if now - t < MARKET_WINDOW]
            slots = max(0, limit - len(history))
            if slots or not wait:
                return slots
            time.sleep(MARKET_WINDOW - (now - history[-limit]) + 0.001)

    def _release_lines(self, *, wait=False):
        """出错回调可同秒抵达。未发出的撤订继续占据配额，不阻塞交易线程。"""
        while self.releasing:
            if not self.feed.api.isConnected() or not self._budget(wait=wait):
                return
            k = next(iter(self.releasing))
            if self.releasing[k] == "bar":
                self.feed.api.cancelRealTimeBars(k)
            else:
                self.feed.api.cancelMktData(k)
            self.feed.pacing.append(time.monotonic())
            del self.releasing[k]
            if wait and self.releasing:
                # 仅在退出时匀速释放，避免接收端一次读到相邻两批退订。
                time.sleep(MARKET_WINDOW / MARKET_REQUESTS)

    def _remove(self, k, now, reason):
        """先使请求在本地失效，释放后旧回调无法重新激活。"""
        kind, symbol = self.market.drop(
            k,
            now,
            failed=reason not in {"rotate", "release", "refresh", "stale"},
            silent=reason == "stale",
            competing=reason == 10197,
        )
        self.retired[k] = reason
        # 券商已拒绝无效或无权的查询。重新核实前不重复撤销或换订。
        if reason in {354, 420, 10089, 10091}:
            self.market.retry[kind, symbol] = float("inf")
        else:
            self.releasing[k] = kind
        key = (kind, symbol)
        self._note(
            "remove",
            request=k,
            stream=kind,
            symbol=symbol,
            reason=reason,
            seconds=now,
            failures=self.market.failures.get(key, 0),
            active=len(self.market.lines),
        )
        if reason != "rotate":
            self.schedule_at = 0
        self.reservation_dirty = True

    def _schedule(self, now, a):
        """保护需求可抢普通报价。只在实际变更时触碰网关配额文件。"""
        if (
            self.stream
            or self.feed_failed
            or self.feed.receipts.interrupted
            or now < self.schedule_at
        ):
            return
        self.schedule_at = now + 0.25
        book = self.market
        if a:
            urgent = [
                p.symbol
                for p in sorted(
                    (p for p in a.positions.values() if p.gap_at and not p.revoked),
                    key=lambda p: p.gap_at,
                )
            ]
            held = [o.symbol for o in a.working()] + [
                p.symbol for p in a.positions.values() if p.qty
            ]
        else:
            urgent = held = []
        budget = self._budget()
        for request, key in tuple(book.requests.items()):
            if budget - len(self.releasing) <= 6:
                break
            if not book.includes(key):
                self._remove(request, now, "release")
        for k in tuple(book.stalled(now)):
            # 剩余名额留给紧急报价或新请求。超龄价格即使仍分配线路也不可交易。
            if budget - len(self.releasing) <= 6:
                break
            if book.requests[k][0] == "bar" and not (
                self.opens + timedelta(seconds=15) <= datetime.now(UTC) < self.closes
            ):
                # 仅订常规时段。盘前预订的连续线从开盘才有应到回调。
                continue
            # 正常双边到龄可立即换号，换号后仍收不到双边才按断流退避。
            key = book.requests[k]
            refresh = key[0] == "quote" and book.lines[key].valid is not None
            self._remove(k, now, "refresh" if refresh else "stale")
        wanted = book.wanted(now, urgent, held, self.watchlist)
        add = [key for key in wanted if key not in book.lines]
        remove = [line.request for key, line in book.lines.items() if key not in wanted]
        if a:
            a.quotes = self._strategy_quotes()
        if not (add or remove or self.reservation_dirty):
            return
        budget = max(0, budget - len(self.releasing))
        # 普通报价分散至整个轮换周期，避免同一时刻清空报价。新原仓可立即抢占。
        priority = set(urgent + held) | set(self.g.priority) | set(self.watchlist)
        swaps = sum(kind == "quote" and symbol in priority for kind, symbol in add)
        swaps = max(0, swaps - book.quote_room(wanted))
        if now >= self.rotate_after:
            swaps = max(swaps, 1)
        for k in remove[: min(swaps, budget // 2)]:
            self._remove(k, now, "rotate")
            self.rotate_after = now + self.g.rotation_seconds / (
                self.g.lines - len(self.g.bars)
            )
            budget -= 1
        if a:
            a.quotes = self._strategy_quotes()
        self._release_lines()
        if self.releasing:
            return
        # 按保护、持仓、常驻的既定次序补报价。分批退订时只用本批实际释放的名额。
        quotes = [key for key in add if key[0] == "quote"][: book.quote_room(wanted)]
        bars = [key for key in add if key[0] == "bar"] if now >= self.limited else []
        add = quotes + bars
        add = add[: min(self.g.lines - len(book.lines), budget)]
        if not (add or self.reservation_dirty):
            return
        target = len(book.lines) + len(add)
        try:
            requested = sum(k == "bar" for k, _ in add)
            granted, delay = reserve(
                self.feed.directory, self.g, target, requested, partial=True
            )
        except (Capacity, ResourceBusy) as error:
            delay = error.delay if isinstance(error, Capacity) else 0.1
            self.schedule_at = now + delay
            self._note("capacity", reason=str(error), delay=delay, seconds=now)
            return
        if granted < requested:
            add = add[: len(add) - requested + granted]
            self.limited = now + delay
            self._note(
                "capacity",
                reason="bar_pacing",
                delay=delay,
                seconds=now,
                requested=requested,
                granted=granted,
            )
        self.reservation_dirty = False
        for key in add:
            k = self.feed.next()
            kind, symbol = key
            c = self.symbols[symbol]
            book.subscribe(key, k, now)
            if kind == "bar":
                self.feed.api.reqRealTimeBars(k, c, 5, "TRADES", True, [])
            else:
                self.feed.api.reqMktData(k, c, "", False, False, [])
            self.feed.pacing.append(time.monotonic())
            self._note(
                "subscribe",
                at=datetime.now(UTC),
                request=k,
                stream=kind,
                symbol=symbol,
                seconds=now,
                sent_ns=time.monotonic_ns(),
                active=len(book.lines),
                urgent=symbol in urgent,
            )

    def _data(self, e, a):
        """实时双边到齐时直接推进等待的原始成交，不等待下轮轮询或整户估值。"""
        if self.feed.receipts.interrupted:
            return
        now = e.seconds
        k = e.args[0]
        key = self.market.requests.get(k)
        if not key or not self.market.includes(key):
            return
        kind, symbol = key
        if e.name == "realtimeBar":
            if kind != "bar":
                raise ValueError("报价请求收到连续线")
            _, t, o, h, low, c, volume, wap, count = e.args
            data = dict(
                time=t,
                open=o,
                high=h,
                low=low,
                close=c,
                volume=volume,
                wap=wap,
                count=count,
            )
            try:
                outcome = self.minutes.receive(symbol, data, e.at)
            except ValueError as error:
                self._note(
                    "bar",
                    request=k,
                    symbol=symbol,
                    data=data,
                    result="invalid",
                    reason=str(error),
                    at=e.at,
                    ns=e.ns,
                )
                return
            if outcome == "received":
                self.market.valid(key, now)
            self._note(
                "bar",
                request=k,
                symbol=symbol,
                data=data,
                result=outcome,
                at=e.at,
                ns=e.ns,
            )
            return
        if not (tick := quote_tick(e)):
            return
        field, value = tick
        if field == "type" and value != 1:
            self._remove(k, now, f"market_type_{value}")
            if a:
                a.quotes.pop(symbol, None)
                a.quote_ns.pop(symbol, None)
            return
        conflict = self.market.conflicts.get(key)
        _, q = self.market.price(k, field, value, e.at, now)
        if conflict is not None and q is not None:
            self._note(
                "quote_recovered",
                request=k,
                symbol=symbol,
                rejected=conflict,
                quote=q,
                at=e.at,
                ns=e.ns,
            )
        if not a or self.g.record_only:
            self._note(
                "price",
                request=k,
                symbol=symbol,
                field=field,
                value=value,
                valid=q is not None,
                at=e.at,
                ns=e.ns,
            )
        if a and symbol in self.s.symbols:
            self._deliver(a, e, symbol, q)

    def _deliver(self, a, e, symbol, q):
        """新报价到达时立即重试仍欠保护的仓位。保留原始成交的缺口起点。"""
        if q is None:
            a.quotes.pop(symbol, None)
            a.quote_ns.pop(symbol, None)
        else:
            a.mark(e.ns)
            if a.receive(q) and any(s == symbol for _, s in a.waiting):
                a.flush()

    # ---------- 盘中接管。只补当日收齐的历史分钟，独立于实时信号和报价 ----------

    def _schedule_history(self, now):
        """保护与实时订阅优先。每秒最多四个新请求，至多八个并行，同一缺口至多两次。"""
        if not self.archive or self.feed_failed or self.feed.receipts.interrupted:
            return
        for k, item in tuple(self.history.items()):
            if now >= item["deadline"] and self._budget():
                self.feed.api.cancelHistoricalData(k)
                self.feed.pacing.append(time.monotonic())
                self._end_history(k, datetime.now(UTC), problem="timeout")
        at = self.account.clock() if self.account else datetime.now(UTC)
        if (
            at >= self.closes + timedelta(minutes=1)
            or (not self.latest_minute and at < self.closes + timedelta(seconds=3))
            or now < self.history_at
            or len(self.history) >= 8
            or not self._budget()
        ):
            return
        end = self.minute_end - timedelta(minutes=1)
        busy = {item["symbol"] for item in self.history.values()}
        needed = [
            s
            for s, start in self.archive.through.items()
            if start < end and s not in busy
        ]
        if not needed:
            return
        positions = self.account.positions.values() if self.account else ()
        held = {lot.symbol for lot in positions if lot.qty}
        for symbol in sorted(needed, key=lambda s: s not in held):
            start = self.archive.through[symbol]
            failed, wait = self.history_failures.get((symbol, start), (0, 0))
            if failed >= 2 or wait > now:
                continue
            k = self.feed.next()
            seconds = int((end - start).total_seconds())
            self.history[k] = dict(
                symbol=symbol, start=start, end=end, rows={}, deadline=now + 25
            )
            self._note(
                "history_request",
                request=k,
                symbol=symbol,
                start=start,
                end=end,
                con_id=self.g.contracts[symbol],
                at=datetime.now(UTC),
            )
            self.feed.api.reqHistoricalData(
                k,
                self.symbols[symbol],
                end.strftime("%Y%m%d-%H:%M:%S"),
                f"{seconds} S",
                "1 min",
                "TRADES",
                1,
                2,
                False,
                [],
            )
            self.feed.pacing.append(time.monotonic())
            self.history_at = now + 0.25
            return

    def _end_history(self, k, at, problem=None):
        """等结束标记再采纳。错误响应整批隔离，缺失区间继续限制相应合约。"""
        item = self.history.pop(k)
        self.history_retired.add(k)
        s, start, end = item["symbol"], item["start"], item["end"]
        issue = problem or item.get("error")
        used = 0
        if not issue and at >= self.closes + timedelta(minutes=1):
            issue = "late"
        if not issue:
            for point, value in item["rows"].items():
                used += self.archive.accept(s, point, value, historical=True)
            if self.archive.through[s] < end:
                issue = "missing"
        if issue:
            attempts, _ = self.history_failures.get((s, start), (0, 0))
            self.history_failures[s, start] = attempts + 1, time.monotonic() + 20
        self._note(
            "history_end",
            request=k,
            at=at,
            symbol=s,
            start=start,
            end=end,
            through=self.archive.through[s],
            received=len(item["rows"]),
            used=used,
            problem=issue,
        )
        # 最后一分钟封口后没有下一根实时线。只补连续的收盘量价，保留已交付的分钟和缺片。
        if (
            used
            and self.archive.through[s] == self.closes
            and self.minute_end > self.closes
        ):
            self._save_continuous(self.closes, at)

    def _historical(self, e):
        """原生时间为片段起点。只收本请求范围内已结束、时价量完整的一分钟成交。"""
        k = e.args[0]
        if k not in self.history:
            self._note("unmatched_history", request=k, at=e.at, name=e.name)
            return
        if e.name == "historicalDataEnd":
            self._end_history(k, e.at)
            return
        r = self.history[k]
        bar = e.args[1]
        try:
            start = datetime.fromtimestamp(int(bar.date), UTC)
            end = start + timedelta(minutes=1)
            values = dict(
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=Decimal(str(bar.volume)),
            )
            if (
                start.second
                or start < r["start"]
                or end > min(e.at, r["end"])
                or end in r["rows"]
                or not 0
                < bar.low
                <= min(bar.open, bar.close)
                <= max(bar.open, bar.close)
                <= bar.high
                < UNSET_DOUBLE
                or not values["volume"].is_finite()
                or not 0 <= values["volume"] < UNSET_DECIMAL
            ):
                raise ValueError("回补时间或量价冲突")
        except (ValueError, ArithmeticError, OverflowError, OSError) as exc:
            r["error"] = str(exc)
            self._note("invalid_history", request=k, at=e.at, value=str(bar))
            return
        r["rows"][end] = values
        self._note(
            "history_bar", request=k, at=e.at, symbol=r["symbol"], end=end, bar=values
        )

    def with_minute(self, row):
        """只交付本连接的实时分钟。收盘量价可由原账户已提交的连续进度恢复。"""
        d = row.decision
        if {"minute", "closing"} & d.features.keys() or not set(
            row.quote_symbols
        ) <= set(self.s.symbols):
            raise Denied("时钟不能指定分钟、收盘内容或请求未核实的合约")
        features = d.features.copy()
        delivered = d.available_at
        if self.latest_minute:
            when, minute = self.latest_minute
            delivered = max(delivered, when)
            features["minute"] = minute
            if self.archive and row.history_after:
                history = self.archive.preceding(row.history_after, minute)
                if history:
                    features["minute"] = dict(minute, history=history)
                    delivered = max(delivered, self.account.at)
        completed = self.account.session_bars
        if (
            completed
            and completed["start"] == self.opens.isoformat()
            and completed["end"] == self.closes.isoformat()
        ):
            sealed = datetime.fromisoformat(completed["available_at"])
            delivered = max(delivered, sealed)
            features["closing"] = {
                s: item
                for s, item in completed["complete"].items()
                if s in self.g.strategy_bars
                and self.g.contracts[s] == completed["contracts"][s]
            }
        if features == d.features:
            return row
        return row.model_copy(
            update=dict(
                decision=d.model_copy(
                    update=dict(
                        available_at=delivered,
                        features=features,
                    )
                )
            )
        )

    def _save_continuous(self, end, now):
        """按当前完整前缀保存收盘价、成交量与其中由历史响应补齐的分钟数。"""
        symbols = {s: self.g.contracts[s] for s in self.g.strategy_bars}
        complete = {
            s: dict(close=self.archive.last_close[s], volume=self.archive.volume[s])
            for s in symbols
            if self.archive.through[s] == end
        }
        row = dict(
            available_at=now.isoformat(),
            start=self.opens.isoformat(),
            end=end.isoformat(),
            contracts=symbols,
            complete=complete,
            historical_minutes={
                s: self.archive.historical_minutes[s] for s in complete
            },
        )
        if self.account is None:
            # 连续核账仅输出本次连接实收的连续前缀，不修改原账的收盘进度。
            self._note("session_bars", at=now, **row)
            return
        self.account.record("session_bars", **row)
        # 历史结束回报之后可能立即提交账户快照。汇总与它依赖的分钟原件须同时可恢复。
        self._stage_market(self.account)

    def _rollup(self, received, now):
        """只累计从开盘起连续收到的同一份合约。持久化后可从下一分钟接续。"""
        if self.archive:
            for symbol, bar in received.items():
                self.archive.accept(symbol, self.minute_end, bar)
            self._save_continuous(self.minute_end, now)
            return
        previous = self.account.session_bars
        start = self.minute_end - timedelta(minutes=1)
        totals = {}
        identities = {s: self.g.contracts[s] for s in self.g.strategy_bars}
        for symbol, bar in received.items():
            volume = Decimal(str(bar["volume"]))
            if start != self.opens:
                if (
                    not previous
                    or previous["start"] != self.opens.isoformat()
                    or previous["end"] != start.isoformat()
                    or previous["contracts"].get(symbol) != identities[symbol]
                    or symbol not in previous["complete"]
                ):
                    continue
                volume += Decimal(previous["complete"][symbol]["volume"])
            totals[symbol] = dict(close=bar["close"], volume=volume)
        self.account.record(
            "session_bars",
            available_at=now.isoformat(),
            start=self.opens.isoformat(),
            end=self.minute_end.isoformat(),
            contracts=identities,
            complete=totals,
        )

    def _finish_minutes(self, *, now=None):
        """给最后一片留出接收时间。迟到或缺失按原分钟记录，禁止追溯造价。"""
        if not self.g.bars:
            return
        now = now or datetime.now(UTC)
        if self.minute_end is None:
            raise RuntimeError("连续线尚未订阅")
        while self.minute_end <= self.closes and now >= self.minute_end + timedelta(
            seconds=3
        ):
            queue = self.feed.receipts.items
            if queue and queue[0].at < self.minute_end + timedelta(seconds=3):
                return
            result = self.minutes.finish(self.minute_end, self.g.bars)
            self._note("minute", **result, at=now, expected=self.g.bars)
            if expected := self.g.strategy_bars:
                received = {
                    s: bar for s, bar in result["received"].items() if s in expected
                }
                if self.account is not None or self.archive:
                    self._rollup(received, now)
                end = self.minute_end.isoformat()
                self.latest_minute = (
                    now,
                    dict(
                        end=end,
                        replay=False,
                        bars=received,
                        missing=sorted(set(expected) - received.keys()),
                        allocation=dict(end=end, expected=list(expected)),
                    ),
                )
            self.minute_end += timedelta(minutes=1)

    def _receipt_failure(self, a, e, row, error):
        """在传播协议冲突前，先保存已脱敏原件、上次核准条款和同票累计量。"""
        ref = row.get("ref", a.tickets.get(row.get("ticket")))
        order = a.orders.get(ref)
        ticket = order.ticket if order else row.get("ticket")
        refs = self._linked_refs(ref, row.get("ticket"), row.get("entry"))
        raw = dict(
            event=e.name,
            ns=e.ns,
            at=e.at,
            error=type(error).__name__ if error is not None else "identity_conflict",
            related_refs=sorted(refs),
            arrival=row,
            status=self.terms.status.get(ticket),
            accepted=order.report if order else None,
        )
        a.mark(e.ns)
        symbol = row.get("contract", {}).get("symbol") or (
            order.symbol if order else None
        )
        if e.name in {"openOrder", "orderStatus", "completedOrder"}:
            for key in sorted(refs):
                a.await_report(
                    key,
                    raw,
                    e.at,
                    required="filled" if row["status"] == "Filled" else "terms",
                )
        a.mismatch(
            "ibkr_invalid_receipt",
            raw,
            fill_symbol=symbol if e.name == "execDetails" else None,
            order_symbol=symbol
            if e.name in {"openOrder", "orderStatus", "completedOrder"}
            else None,
            related={a.orders[key].symbol for key in refs} - {symbol},
        )
        a.commit()

    def _drain(self, a):
        """按官方解码顺序分批交付，给人工控制留出响应机会。"""
        for e in self.link.batch():
            if self._contract_reply(self.link, e):
                continue
            elif e.name in {"historicalData", "historicalDataEnd"}:
                if self.feed is not self.link:
                    raise PermissionError("交易连接收到来源不符的分钟回补")
                self._historical(e)
            elif e.name == "iex":
                self._iex(e, a)
            elif e.name in {"marketDataType", "tickPrice", "tickSize", "realtimeBar"}:
                if self.feed is not self.link:
                    raise PermissionError("交易连接收到不属于该连接的行情")
                self._data(e, a)
            elif e.name == "error":
                self._error(e, a)
            elif not self.link.header(e):
                row = self._parse(e)
                if self.query:
                    self.query.accept(e, row)
                elif (
                    self.live
                    and not self.link.receipts.interrupted
                    and (change := self.live.change(e) or (row if a is None else None))
                ):
                    self.account_changed = True
                    self.latest_change = e.at
                    self.next_check = 0
                    if a is None:
                        self._note(
                            "account_change", at=e.at, event=e.name, change=change
                        )
                        continue
                    a.record(
                        "observation", stage="account_update", at=e.at, change=change
                    )
                    if change["field"] == "AccountReady" and change["value"] != "true":
                        a.mismatch("account_not_ready", change)
                    a.commit()
                if row and a:
                    # 一批最多 256 条。先逐条归属已到的原单和成交，末尾统一派发。
                    # 交易锁内仍须再查本批之后新到的回报。
                    try:
                        self._handle_order(a, e, row, queued=True)
                    except (
                        ValueError,
                        PermissionError,
                        KeyError,
                        ArithmeticError,
                    ) as exc:
                        if not a.store.failed:
                            self._receipt_failure(a, e, row, exc)
                            # 同一逐笔的费用争议不改变仓位。保留首份金额并停单核账，
                            # 继续交付排队中的成交，防止无关仓位失去保护。
                            if e.name == "commissionAndFeesReport" and isinstance(
                                exc, ValueError
                            ):
                                continue
                        raise
                elif row and not a and not self.query:
                    raise PermissionError("行情专用会话出现交易回报")
        if a and a.scheduled:
            a.flush()
        if self.link.messages:
            self._note("service", messages=self.link.messages.copy())
            self.link.messages.clear()
        if self.link.receipts.loss or not self.api.isConnected():
            raise ConnectionError("网关已失联，须核对原票后重连")
        if self.feed is not self.link and not self.feed_failed:
            self._drain_market(a)

    def _drain_market(self, a):
        """外部行情和交易请求号可以重合。此处只收行情，失联后继续处理交易连接的原单。"""
        feed = self.feed
        for e in feed.batch():
            if e.name in {"historicalData", "historicalDataEnd"}:
                self._historical(e)
                continue
            if e.name in {"marketDataType", "tickPrice", "tickSize", "realtimeBar"}:
                self._data(e, a)
                continue
            try:
                if self._contract_reply(feed, e):
                    continue
                if e.name == "error":
                    self._error(e, a, link=feed)
                elif not feed.header(e):
                    raise PermissionError(f"独立行情收到非行情回调 {e.name}")
            except (PermissionError, ConnectionError) as exc:
                self._lost_market(a, exc)
                return
        if feed.messages:
            self._note("service", messages=feed.messages.copy(), source=feed.digest)
            feed.messages.clear()
        if feed.receipts.loss or not feed.api.isConnected():
            self._lost_market(a, ConnectionError("独立行情连接中断"))

    def _lost_market(self, a, exc):
        """交易端的撤单和核账仍然可用。清除失效报价，保留明确停单直至核清。"""
        self.feed_failed = True
        self.market.quotes.clear()
        if a is None:
            raise exc
        a.quotes.clear()
        a.quote_ns.clear()
        iex = self.g.quotes == "alpaca_iex"
        a.mismatch(
            "market_source_lost",
            dict(source=self.g.quotes if iex else self.feed.digest, error=str(exc)),
        )
        a.commit()
        if iex:
            return
        self.feed.receipts.loss = True
        self.feed.api.disconnect()
        self.releasing.clear()
        now = time.monotonic()
        self._note("source_lost", seconds=now, at=datetime.now(UTC))
        for k in list(self.market.requests):
            self.market.drop(k, now)
        if self.market_active:
            try:
                reserve(self.feed.directory, self.g, 0)
            except ResourceBusy as error:
                self._note(
                    "capacity", reason=str(error), retained="until_close", seconds=now
                )
            else:
                self.market_active = False

    def _coverage(self, now, at):
        """独立观察与交易共用相同的分配和有效性口径。"""
        return dict(
            kind="coverage",
            seconds=now,
            at=at,
            source=self.g.quotes,
            bars=[s for k, s in self.market.lines if k == "bar"],
            allocated=(
                list(self.stream.subscription["quotes"])
                if self.stream and not self.stream.failure and not self.feed_failed
                else [s for k, s in self.market.lines if k == "quote"]
            ),
            valid=[
                s for s, q in self.market.quotes.items() if q.fresh(at, self.s.max_age)
            ],
        )

    def _valuation(self, now):
        """只读核账复用整户查询和增量否决。新一轮开始即撤回旧快照的可用性。"""
        if self.link.receipts.interrupted:
            raise ConnectionError("连续核账遇到上游中断，须重新核验")
        if q := self.query:
            if q.required and now < q.deadline:
                return
            snap, raw = q.snapshot()
            self.live, self.query = q, None
            self.account_changed = False
            self._note("valuation", snapshot=snap, raw=raw, at=raw["end"])
            self.next_check = now + max(
                0, self.s.max_age * 0.9 - (raw["end"] - q.at).total_seconds()
            )
        elif now >= self.next_check and self._start(
            completed=self.live is None or self.account_changed
        ):
            self._note(
                "valuation_pending", at=self.query.at, completed=self.query.complete
            )

    def watch(self, seconds, *, valuation=False):
        """行情专用连接不查账户。连续核账仅由同一交易账户的只读连接主动发起。"""
        if not self.readonly or self.account or not 1 <= seconds <= MAX_WATCH_SECONDS:
            raise Denied("行情观察需要独立只读会话和有界观察时段")
        if valuation and (self.g.market_only or self.api.market_only):
            raise Denied("行情专用发布禁止持续核账")
        self.api.query_only = True
        self.api.market_only = not valuation
        self.connect()
        self._subscribe()
        start = time.monotonic()
        yield dict(kind="start", verification=self.proof, at=datetime.now(UTC))
        deadline = start + seconds
        next_summary = start
        while (now := time.monotonic()) < deadline:
            if not self.link.receipts.items and not self.feed.receipts.items:
                select.select(self.inputs(), [], [], min(0.1, deadline - now))
            self._drain(None)
            if valuation:
                self._valuation(time.monotonic())
            self._schedule(time.monotonic(), None)
            self._finish_minutes()
            self._schedule_history(time.monotonic())
            if self.data_events:
                yield from self.data_events
                self.data_events.clear()
            if now >= next_summary:
                yield self._coverage(now, datetime.now(UTC))
                next_summary += 1
        self._end_inquiry()
        self._unsubscribe()
        yield dict(
            kind="end",
            at=datetime.now(UTC),
            duration=time.monotonic() - start,
            traffic=self.traffic(),
        )

    # ---------- 常驻推进 ----------

    def inputs(self):
        """收到市场和交易事件时直接唤醒账户。"""
        if self.feed is self.link or self.feed_failed:
            return [self.link.rx]
        return [self.link.rx, self.feed.rx]

    def _refresh_due(self, a):
        """末段留给刷新和传输。十秒上限下预留一秒，写前仍按原始回读时刻核验。"""
        return (a.at - a.snapshot.at).total_seconds() >= self.s.max_age * 0.9

    def sample(self, service, row, ns):
        """观察时钟和核账分开推进。只有仍在监听且未变、未过期的原回读可复用。"""
        a = service.a
        key = row.event_id
        if not self.current or self.current[0] != key:
            self.current = (key, ns)
            if row.quote_symbols != self.watchlist:
                self.watchlist = row.quote_symbols
                self.schedule_at = 0
            a.record("sample", stage="demand", key=key, demand=ns)
            a.commit()
        if (
            self.query
            or self.account_conflict
            or not a.connected
            or self.link.receipts.interrupted
        ):
            return None
        # 回读完成后可能先交付逐笔，再继续同一时钟请求。标识相同不能沿用已失效的依据。
        invalid = (
            self.account_changed
            or self.latest_change > a.snapshot.at
            or not 0 <= (a.at - a.snapshot.at).total_seconds() < self.s.max_age
        )
        if not self.last_sample or self.last_sample[0] != key or self.live and invalid:
            pending = any(
                o.pending or o.confirming or o.terminal and not o.settled
                for o in a.working()
            )
            if (
                not self.live
                or not a.trusted
                or pending
                or invalid
                or self._refresh_due(a)
            ):
                self._start(completed=pending)
                return None
            self.last_sample = key, ns
            self.reused = True
        _, ready = self.last_sample
        self.current = None
        a.record(
            "sample",
            stage="received",
            demand=ns,
            ns=ready,
            key=key,
            snapshot_at=a.snapshot.at,
            valid=[k for k, q in a.quotes.items() if q.fresh(a.at, self.s.max_age)],
        )
        return ready

    def pump(self, service):
        """核对未决结果和现金。查询发生交错时保留原回执，等待下一轮独立核实。"""
        a = service.a
        self._drain(a)
        now = time.monotonic()
        if (q := self.query) and (not q.required or now >= q.deadline):
            self.query = None
            self.live = q
            a.mark()
            try:
                snap, raw = q.snapshot()
            except (ValueError, TimeoutError) as ex:
                q.end()
                self.live = None
                a.mismatch(
                    "incomplete_portfolio",
                    dict(reason=str(ex), required=sorted(q.required)),
                )
                if self.current:
                    self.last_sample = self.current[0], a.ns
            else:
                if q.at < self.latest_change:
                    a.record("observation", discard="overlapping_snapshot", raw=raw)
                else:
                    a.reconcile(snap, raw=raw)
                    self.account_changed = False
                    if not a.connected and q.complete:
                        a.connected = True
                    if self.current:
                        self.last_sample = self.current[0], a.ns
            a.flush()
            self.next_check = now + 5
        if (
            not self.query
            and not self.account_conflict
            and now >= self.next_check
            and not self.link.receipts.interrupted
        ):
            if (
                not a.connected
                or any(
                    o.pending or o.confirming or (o.terminal and not o.settled)
                    for o in a.working()
                )
                or self.latest_change > a.snapshot.at
            ):
                self._start(completed=True)
            elif (
                self.reused
                and self.live
                and a.trusted
                and not a.paused
                and a.mode == "ACTIVE"
                and self._refresh_due(a)
            ):
                # 只在当前基线确实被复用后预取一次。无人继续观察时不周期性空查。
                self._start(completed=False)
        self._schedule(now, a)
        self._finish_minutes()
        self._schedule_history(now)
        if self.g.record_only and now >= self.coverage_at:
            self.data_events.append(self._coverage(now, datetime.now(UTC)))
            self.coverage_at = (
                self.coverage_at + 1 if now < self.coverage_at + 1 else now + 1
            )
        self._stage_market(a)

    def _unsubscribe(self):
        """正常退出时连同已失效但尚未撤掉的线路一并清理。"""
        if not self.market_active:
            return
        for k, (kind, _) in self.market.requests.items():
            self.releasing[k] = kind
        self._release_lines(wait=True)
        reserve(self.feed.directory, self.g, 0)
        self.market_active = False

    def _end_inquiry(self):
        """在统计本场请求前撤回估值、持仓与现金订阅。"""
        if current := self.query or self.live:
            current.end()
            self.query = self.live = None

    def close(self):
        """在连接关闭前撤去行情和估值订阅，交易原单和既有保护保持不动。"""
        try:
            if self.stream:
                self.stream.close()
            self._end_inquiry()
            self._unsubscribe()
        finally:
            try:
                if self.feed is not self.link:
                    self.feed.close()
            finally:
                self.link.close()
