"""VN.py 组合模板。两端共享业务规则，订单和成交先恢复归属再交给原生组合引擎。"""

from decimal import Decimal

from vnpy.event import Event, EventEngine
from vnpy.trader.constant import Direction, Exchange, Offset, OrderType, Product, Status
from vnpy.trader.event import EVENT_ORDER, EVENT_TICK, EVENT_TRADE
from vnpy.trader.object import ContractData, OrderData, TickData, TradeData
from vnpy_portfoliostrategy.engine import StrategyEngine
from vnpy_portfoliostrategy.template import StrategyTemplate

from .contracts import Context, Fee, Fill, OrderIntent, RaiseStop, Report

GATEWAY = "ACCOUNT"


def native_order(r):
    """用稳定客户引用重建原生票。部分成交与待核状态独立。"""
    status = {
        "pending": Status.SUBMITTING,
        "canceling": Status.SUBMITTING,
        "inactive": Status.SUBMITTING,
        "working": Status.PARTTRADED if r.filled else Status.NOTTRADED,
        "filled": Status.ALLTRADED,
        "canceled": Status.CANCELLED,
        "rejected": Status.REJECTED,
    }[r.state]
    return OrderData(
        symbol=r.symbol,
        exchange=Exchange.SMART,
        orderid=r.ref,
        type=OrderType.STOP if r.kind == "stop" else OrderType.LIMIT,
        direction=Direction.LONG if r.side == "buy" else Direction.SHORT,
        offset=Offset.OPEN if r.side == "buy" else Offset.CLOSE,
        price=float(r.price),
        volume=r.quantity,
        traded=r.filled,
        status=status,
        datetime=r.at,
        gateway_name=GATEWAY,
    )


def native_trade(f):
    """原生仓位从一次可信逐笔推进。"""
    return TradeData(
        symbol=f.symbol,
        exchange=Exchange.SMART,
        orderid=f.ref,
        tradeid=f.entry_id,
        direction=Direction.LONG if f.quantity > 0 else Direction.SHORT,
        offset=Offset.OPEN if f.quantity > 0 else Offset.CLOSE,
        price=float(f.price),
        volume=abs(f.quantity),
        datetime=f.at,
        gateway_name=GATEWAY,
    )


class Template(StrategyTemplate):
    """只在原生行情和回报入口调用策略，自身不拥有账户权限。"""

    def on_init(self):
        """实际规则由冻结插件构造。"""
        self.rule = self.strategy_engine.rule
        self.actions = []
        self.inited = True
        self.trading = True

    def restore(self, state):
        """恢复已消费的原生视图，尚未消费的反馈由账户逐条重放。"""
        if state is None:
            return
        self.rule.load_state(state["rule"])
        self.pos_data.update(state["positions"])
        for row in state["orders"]:
            order = native_order(Report.model_validate(row))
            self.active_orderids.add(order.vt_orderid)
            super().update_order(order)
        self.working = {row["ref"]: row for row in state["orders"]}

    def checkpoint(self):
        """规则状态、原生持仓及已消费的活动票作为单个检查点返回。"""
        return dict(
            rule=self.rule.dump_state(),
            positions=dict(self.pos_data),
            orders=list(getattr(self, "working", {}).values()),
        )

    def act(self, actions):
        """委托经模板和组合引擎送达账户接口，业务条款不从浮点数反推。"""
        for intent in actions or ():
            if isinstance(intent, RaiseStop):
                # 原生持仓和活动单仍由回报更新。托管原票的改价不能新建第二张卖单。
                self.actions.append(intent)
                continue
            if not isinstance(intent, OrderIntent):
                intent = OrderIntent.model_validate(intent)
            self.intent = intent
            send = self.buy if intent.side == "buy" else self.sell
            ids = send(
                intent.symbol + ".SMART", float(intent.limit_price), intent.quantity
            )
            if not ids:
                raise RuntimeError("组合引擎拒绝委托转换")
            self.actions.append(intent)

    def on_tick(self, tick):
        """实时引擎按完整可知输入推进一次。"""
        self.act(self.rule.on_bar(self.context))

    def on_bars(self, bars):
        """历史引擎使用相同的规则入口。"""
        if self.context is not None:
            self.act(self.rule.on_bar(self.context))

    def update_trade(self, trade):
        """先更新原生仓位，逐笔反馈保持原始精度。"""
        if trade.gateway_name != GATEWAY:
            self.strategy_engine.capture_trade(trade)
            return
        super().update_trade(trade)
        self.notify("on_fill")

    def update_order(self, order):
        """活动原单和策略预留分别维护，终态回报不生成虚构逐笔。"""
        if order.gateway_name != GATEWAY:
            self.strategy_engine.capture_order(order)
            return
        if order.is_active():
            self.active_orderids.add(order.vt_orderid)
        super().update_order(order)
        if not hasattr(self, "working"):
            self.working = {}
        if order.is_active():
            self.working[self.fact.ref] = self.fact.model_dump(mode="json")
        else:
            self.working.pop(self.fact.ref, None)
        self.notify("on_order")

    def notify(self, name):
        """策略明确声明回报入口时才消费相应业务事实。"""
        if method := getattr(self.rule, name, None):
            self.act(method(self.fact, at=self.at))


class Destination:
    """原生组合引擎的现金股票订单出口，客户引用替代进程相关的流水号。"""

    def __init__(self, scope):
        """绑定整数股和逐票价格步长。"""
        self.scope = scope
        self.contracts = {s + ".SMART": self._contract(s) for s in scope.symbols}

    def get_contract(self, vt_symbol):
        """只允许实际冻结的标的。"""
        return self.contracts[vt_symbol]

    def _contract(self, s):
        """在启动时装配整数股美股合约。"""
        return ContractData(
            symbol=s,
            exchange=Exchange.SMART,
            name=s,
            product=Product.EQUITY,
            size=1,
            pricetick=float(self.scope.tick),
            min_volume=1,
            gateway_name=GATEWAY,
        )

    def convert_order_request(self, req, gateway, lock, net):
        """现金股票禁止锁仓、反手或拆出多张意外指令。"""
        if gateway != GATEWAY or lock or net:
            raise ValueError("仅支持单票整股")
        return [req]

    def send_order(self, req, gateway):
        """核对原生组合引擎实际请求，再交账户做最终裁决。"""
        c = self.strategy.intent
        if (
            req.symbol != c.symbol
            or req.volume != c.quantity
            or Decimal(str(req.price)) != c.limit_price
            or (req.direction == Direction.LONG) != (c.side == "buy")
            or req.type != OrderType.LIMIT
        ):
            raise ValueError("原生请求改变了策略经济条款")
        return f"{gateway}.{c.client_order_id}"

    def update_order_request(self, req, key, gateway):
        """每个原生请求绑定一次客户引用。"""
        if key in self.strategy.active_orderids:
            raise ValueError("原生请求身份冲突")


class Realtime(StrategyEngine):
    """使用实时组合引擎的三个原生事件入口。回调异常传播至策略进程。"""

    def __init__(self, scope, rule, state=None):
        """单进程只有一份冻结策略，账户进程独立记账。"""
        super().__init__(Destination(scope), EventEngine())
        self.rule = rule
        self.classes["Template"] = Template
        self.add_strategy(
            "Template", scope.strategy, [s + ".SMART" for s in scope.symbols], {}
        )
        self.strategy = self.strategies[scope.strategy]
        self.main_engine.strategy = self.strategy
        self.strategy.on_init()
        self.strategy.restore(state)
        for key in self.strategy.active_orderids:
            self.orderid_strategy_map[key] = self.strategy
        self.strategy.on_start()

    def call_strategy_func(self, strategy, func, params=None):
        """原生默认只写日志。此账户要求异常时不能确认消费进度。"""
        if params is None:
            func()
        else:
            func(params)

    def dispatch(self, event, at):
        """调用原生事件驱动，投递前先绑定原单，避免模板去重丢掉迟到逐笔。"""
        s = self.strategy
        s.at = at
        s.actions = []
        if isinstance(event, Context):
            s.context = event
            key = next(iter(event.quotes), s.vt_symbols[0].removesuffix(".SMART"))
            tick = TickData(
                symbol=key, exchange=Exchange.SMART, datetime=at, gateway_name=GATEWAY
            )
            if q := event.quotes.get(key):
                tick.bid_price_1 = float(q.bid)
                tick.ask_price_1 = float(q.ask)
            self.process_tick_event(Event(EVENT_TICK, tick))
        else:
            s.fact = event
            if isinstance(event, Fee):
                s.notify("on_fee")
            elif isinstance(event, (Fill, Report)):
                self.orderid_strategy_map[f"{GATEWAY}.{event.ref}"] = s
                if isinstance(event, Fill):
                    self.process_trade_event(Event(EVENT_TRADE, native_trade(event)))
                else:
                    self.process_order_event(Event(EVENT_ORDER, native_order(event)))
            else:
                raise TypeError("未知原生事件")
        return s.checkpoint(), s.actions
