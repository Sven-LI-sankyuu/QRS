"""VN.py 历史组合引擎。用原生委托、撮合和回调，把双边深度和逐笔保护接到同一账户。"""

from collections import Counter
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from pydantic_core import from_json, to_json
from vnpy.trader.constant import Direction, Exchange, Offset, OrderType, Status
from vnpy.trader.object import BarData
from vnpy_portfoliostrategy.backtesting import BacktestingEngine

from .account import Account
from .contracts import Context, Fee, Fill, Frame, Report, Snapshot
from .journal import Journal
from .native import GATEWAY, Template, native_order, native_trade
from .query import view
from .worker import load_rule


class Recorded(BacktestingEngine):
    """固定反馈复算。历史端按规则逐事件重算，不再次撮合已发生的委托。"""

    def __init__(self, scope, rule, state=None):
        """共享实时模板，时间由原始回调而非当前系统时间决定。"""
        super().__init__()
        self.scope = scope
        self.rule = rule
        self.vt_symbols = [s + ".SMART" for s in scope.symbols]
        self.priceticks = {s: float(scope.tick) for s in self.vt_symbols}
        self.add_strategy(Template, {})
        self.strategy.on_init()
        self.strategy.restore(state)
        self.strategy.on_start()

    def send_order(
        self, strategy, vt_symbol, direction, offset, price, volume, lock, net
    ):
        """模板生成的普通委托先进入账户。仅在账户准许后才创建历史撮合原票。"""
        c = strategy.intent
        if (
            vt_symbol != c.symbol + ".SMART"
            or (direction == Direction.LONG) != (c.side == "buy")
            or Decimal(str(price)) != c.limit_price
            or volume != c.quantity
            or lock
            or net
        ):
            raise ValueError("历史模板委托条款不符")
        return [f"{GATEWAY}.{c.client_order_id}"]

    def dispatch(self, value, at):
        """送入已知原件，按同一策略检查点和动作核对。"""
        s = self.strategy
        s.at = self.datetime = at
        s.actions = []
        s.fact = value
        if isinstance(value, Context):
            s.context = value
            s.on_bars({})
        elif isinstance(value, Report):
            s.update_order(native_order(value))
        elif isinstance(value, Fill):
            s.update_trade(native_trade(value))
        elif isinstance(value, Fee):
            s.notify("on_fee")
        else:
            raise TypeError("未知回放事件")
        return s.checkpoint(), s.actions


def recompute(folder, plan, path):
    """从已验证日志重放指定版本每次实际交付的输入，首个差异即报出。"""
    from .native import Realtime

    store = Journal(path, readonly=True)
    drivers = []
    previous = None
    counts = Counter()
    events = []
    types = {t.__name__: t for t in (Context, Report, Fill, Fee)}
    try:
        for batch in store.read():
            for kind, row in batch["events"]:
                if kind == "loaded" and row["owner"] == plan.scope.strategy:
                    drivers = []
                if kind != "checkpoint" or row["owner"] != plan.scope.strategy:
                    continue
                expected = row["state"]
                e = row["evidence"]
                if row["release"] != folder.name or not e:
                    previous = expected
                    drivers = []
                    continue
                if not drivers:
                    drivers = [
                        cls(
                            plan.scope,
                            load_rule(folder, plan),
                            from_json(to_json(previous)),
                        )
                        for cls in (Recorded, Realtime)
                    ]
                cls = types[e["kind"]]
                for engine in drivers:
                    payload = cls.model_validate(e["payload"])
                    state, actions = engine.dispatch(
                        payload, datetime.fromisoformat(e["at"])
                    )
                    if (
                        from_json(to_json(state)) != expected
                        or from_json(to_json(actions)) != e["actions"]
                    ):
                        where = (type(engine).__name__, store.sequence, e["kind"])
                        raise ValueError(f"首个不一致回调 {where}")
                counts[e["kind"]] += 1
                events.append(
                    dict(
                        sequence=store.sequence,
                        cursor=row["cursor"],
                        input=row["input"],
                        kind=e["kind"],
                        actions=e["actions"],
                        state=expected,
                    )
                )
                previous = expected
    finally:
        store.close()
    if not events:
        raise ValueError("该发布没有已消费的可核对回调")
    return dict(release=folder.name, counts=counts, events=events)


# ---------- 独立历史撮合。订单和成交直接由组合回测引擎管理。 ----------


class History(Recorded):
    """对原生限价撮合逐次提供本次可用的一侧和数量，未穿价的长期止损保留原票。"""

    capabilities = frozenset(
        {"per_fill", "gtc_stop", "same_ticket", "limit", "cancel", "lookup", "fills"}
    )

    def __init__(self, plan, rule, release):
        """历史账户完全隔离。唯一的成交来源是本引擎的原生成交回调。"""
        if not plan.simulation or plan.scope.broker != "paper_sim":
            raise PermissionError("独立历史撮合需要隔离的现金与费用模型")
        super().__init__(plan.scope, rule, plan.initial_state())
        self.model = plan.simulation
        self.identity = ("paper_sim", "paper", plan.scope.account)
        self.capital = self.model.cash
        self.datetime = self.scope.start
        self.pending = []
        self.triggered = set()
        self.events = []
        self.account = a = Account(Journal(), lambda: self.datetime, self)
        a.prepare(self.scope, release)
        a.claim(self.snapshot(), plan.adopted)
        if opening := plan.initial_state():
            a.checkpoint(owner=self.scope.strategy, cursor=0, state=opening)
        a.control(
            mode="ACTIVE",
            paused=False,
            operator="history",
            reason="replay",
            expected=a.epoch,
        )

    def snapshot(self):
        """按原生成交独立复核账面资金和仓位。权益以最后可知买一计。"""
        qty = Counter({k: n for k, (n, _) in self.model.inventory.items()})
        cash = self.model.cash
        sales = Decimal(0)
        day = self.scope.trade_day(self.datetime)
        for fill in self.trades.values():
            n = int(fill.volume)
            signed = n if fill.direction == Direction.LONG else -n
            qty[fill.symbol] += signed
            cash -= Decimal(str(fill.price)) * signed + self.model.fee * n
            if signed < 0 and self.scope.trade_day(fill.datetime) == day:
                sales += Decimal(str(fill.price)) * n
        positions = {k: n for k, n in qty.items() if n}
        values = {
            s: n
            * (
                self.account.quotes[s].bid
                if s in self.account.quotes
                else self.model.inventory[s][1]
            )
            for s, n in positions.items()
        }
        return Snapshot(
            account=self.scope.account,
            cash=cash,
            settled=cash - sales,
            currency="USD",
            equity=cash + sum(values.values()),
            position_values=values,
            positions=positions,
            open_tickets=tuple(self.active_limit_orders),
            at=self.datetime,
        )

    def _report(self, order, state):
        """每次回报取整票累计量，不把本次深度当作原始委托量。"""
        self.pending.append(
            Report(
                ref=order.reference,
                ticket=order.vt_orderid,
                symbol=order.symbol,
                side="buy" if order.direction == Direction.LONG else "sell",
                kind="stop" if order.type == OrderType.STOP else "limit",
                tif="gtc" if order.type == OrderType.STOP else "day",
                price=str(order.price),
                quantity=int(order.volume),
                filled=int(order.traded),
                state=state,
                at=self.datetime,
            )
        )

    def write(self, c, gate, wire):
        """历史指令沿用账户否决。历史撮合没有传输写出时间。"""
        gate()
        if c.op == "cancel":
            if c.ticket not in self.active_limit_orders:
                raise ValueError("历史撤单原票已不在场")
            self.cancel_order(self.strategy, c.ticket)
            wire(local=True)
            return
        if c.op == "submit":
            buy = c.side == "buy"
            (key,) = BacktestingEngine.send_order(
                self,
                self.strategy,
                c.symbol + ".SMART",
                Direction.LONG if buy else Direction.SHORT,
                Offset.OPEN if buy else Offset.CLOSE,
                float(c.price),
                c.quantity,
                False,
                False,
            )
            order = self.active_limit_orders[key]
            order.reference = c.ref
            order.type = OrderType.STOP if c.kind == "stop" else OrderType.LIMIT
            order.status = Status.NOTTRADED
        else:
            order = self.active_limit_orders[c.ticket]
            if (
                order.reference != c.ref
                or order.type != OrderType.STOP
                or c.quantity <= order.traded
            ):
                raise ValueError("历史改量原票未核实")
            order.volume = c.quantity
            order.price = float(c.price)
        if Decimal(str(order.price)) != c.price:
            raise ValueError("原生限价取整改变了授权条款")
        wire(local=True)
        self._report(order, "working")

    def capture_order(self, partial):
        """原生引擎对流动性切片的终态回报，映射回原票累计和余量。"""
        if partial.gateway_name != self.gateway_name:
            raise ValueError("历史行情引入其他成交来源")
        if partial.status == Status.CANCELLED:
            self._report(partial, "canceled")
            return
        if partial.status != Status.ALLTRADED:
            raise ValueError("切片成交状态异常")
        order = self.limit_orders[partial.vt_orderid]
        order.traded += partial.traded
        done = order.volume == order.traded
        order.status = Status.ALLTRADED if done else Status.PARTTRADED
        self._report(order, "filled" if done else "working")

    def capture_trade(self, trade):
        """原生成交价必须等于实际对手价。一次只按原生实际数量收取费用。"""
        if (
            trade.gateway_name != self.gateway_name
            or Decimal(str(trade.price)) != self.side_price
        ):
            raise ValueError("历史成交穿过实际报价")
        order = self.limit_orders[trade.vt_orderid]
        n = int(trade.volume)
        self.pending.extend(
            [
                Fill(
                    ref=order.reference,
                    ticket=order.vt_orderid,
                    symbol=order.symbol,
                    entry_id=trade.vt_tradeid,
                    at=trade.datetime,
                    price=self.side_price,
                    quantity=n if trade.direction == Direction.LONG else -n,
                ),
                Fee(
                    entry_id=trade.vt_tradeid,
                    at=self.datetime,
                    amount=n * self.model.fee,
                    currency="USD",
                ),
            ]
        )

    def _advance(self, value, cursor):
        """决策状态与产生的委托共同交给账户。历史回报同样只消费一次。"""
        a = self.account
        s = self.strategy
        state = from_json(to_json(s.checkpoint()))
        a.checkpoint(
            owner=self.scope.strategy,
            cursor=cursor,
            state=state,
            input_id=value.input_version if isinstance(value, Context) else None,
            evidence=dict(
                kind=type(value).__name__,
                at=self.datetime,
                payload=value,
                actions=s.actions,
            ),
        )
        self.events.append(
            dict(
                at=self.datetime,
                kind=type(value).__name__,
                payload=value,
                actions=s.actions,
                state=state,
                cursor=cursor,
            )
        )
        for c in s.actions:
            a.propose(c, epoch=a.epoch, release=a.release)
        a.flush()

    def _drain(self):
        """先交付本次撮合及必要保护，再处理可用回报或下一次决策。"""
        a = self.account
        flow = a.feedback[self.scope.strategy]
        while self.pending or flow.cursor < len(flow.items):
            if self.pending:
                batch, self.pending = self.pending, []
                first = self.model.snapshot_first and any(
                    isinstance(f, Fill) for f in batch
                )
                if first:
                    a.reconcile(self.snapshot())
                for fact in batch:
                    a.receive(fact)
                if not first:
                    a.reconcile(self.snapshot())
                a.flush()
                continue
            event = flow.items[flow.cursor]
            self.dispatch(event, self.datetime)
            self._advance(event, flow.cursor + 1)

    def cross_limit_order(self):
        """每侧每次深度只扣一次，撮合调用原生实现。无新行情的证券不参与。"""
        q = self.quote
        if q is not None:
            a = self.account
            a.receive(q)
            book = self.active_limit_orders
            supply = {True: q.ask_size, False: q.bid_size}

            def priority(order):
                """买价优先、卖价优先，同价保留原生委托次序。"""
                return (
                    -order.price if order.direction == Direction.LONG else order.price
                )

            for order in sorted(book.values(), key=priority):
                if order.symbol != q.symbol:
                    continue
                key = order.vt_orderid
                buy = order.direction == Direction.LONG
                self.side_price = q.ask if buy else q.bid
                stop = order.type == OrderType.STOP
                if stop and q.bid <= Decimal(str(order.price)):
                    self.triggered.add(key)
                if stop and key not in self.triggered:
                    continue
                n = min(order.volume - order.traded, supply[buy])
                if n <= 0:
                    continue
                price = float(self.side_price)
                partial = replace(
                    order,
                    volume=n,
                    traded=0,
                    status=Status.NOTTRADED,
                    price=price if stop else order.price,
                )
                bar = self.bars[order.vt_symbol]
                self.bars[order.vt_symbol] = replace(
                    bar, open_price=price, low_price=price, high_price=price
                )
                self.active_limit_orders = {key: partial}
                try:
                    super().cross_limit_order()
                    if key not in self.active_limit_orders:
                        supply[buy] -= n
                        if order.traded == order.volume:
                            del book[key]
                finally:
                    self.active_limit_orders = book
                    self.bars[order.vt_symbol] = bar
            if not self.pending:
                a.reconcile(self.snapshot())
                a.flush()
            self._drain()
        self.strategy.context = (
            self.account.context(self.sample) if self.sample else None
        )
        self.strategy.at = self.datetime
        self.strategy.actions = []

    def step(self, frame):
        """按实际时钟前进一次，受理过期撤单后撮合当前深度，再交决策输入。"""
        frame.check(self.scope, self.datetime)
        self.events = []
        self.datetime = frame.at
        a = self.account
        a.mark()
        a.flush()
        self._drain()
        observed = frame.quotes or (None,)
        for i, q in enumerate(observed):
            self.bars.clear()
            self.history_data.clear()
            if q:
                old = a.quotes.get(q.symbol)
                if old and q.observed_at <= old.observed_at:
                    if q != old:
                        raise ValueError("历史报价重复或倒序")
                    q = None
            self.quote = q
            self.sample = frame.input if i == len(observed) - 1 else None
            if q:
                key = q.symbol + ".SMART"
                self.history_data[frame.at, key] = BarData(
                    symbol=q.symbol,
                    exchange=Exchange.SMART,
                    datetime=frame.at,
                    gateway_name=self.gateway_name,
                    open_price=float(q.ask),
                    close_price=float(q.bid),
                    high_price=float(q.ask),
                    low_price=float(q.bid),
                )
            super().new_bars(frame.at)
            if self.sample:
                self._advance(
                    self.strategy.context, a.feedback[self.scope.strategy].cursor
                )
                self._drain()
        return dict(at=frame.at, events=self.events, account=view(a))


def run_history(folder, plan, path):
    """仅读取显式历史样本，不连接已登记的券商或实时账户。"""
    driver = History(plan, load_rule(folder, plan), folder.name)
    rows = []
    try:
        with path.open("rb") as source:
            for line in source:
                rows.append(driver.step(Frame.model_validate_json(line)))
        if not rows:
            raise ValueError("没有历史输入")
        return dict(
            release=folder.name,
            engine=BacktestingEngine.__name__,
            frames=rows,
        )
    finally:
        driver.account.store.close()
