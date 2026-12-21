"""使带账户规则的原生组合模板消费冻结事件，由稀疏历史引擎独立撮合、计费及结算。"""

from decimal import Decimal

import pandas as pd

from qrs.brokers.contracts import (
    BrokerOrderStatus,
    BrokerStatementEntry,
    QuoteUnavailable,
)
from qrs.brokers.orders.working import WorkingInstructions
from qrs.strategy.definition.core import PortfolioView, StrategyContext
from vnpy.trader.constant import Direction, Exchange, Offset, Status
from vnpy.trader.object import OrderData

from .intraday import SparseIntradayBacktestingEngine


class HistoricalOrders:
    """把稳定客户身份及撤改条款映射到本次历史引擎的原生票号。"""

    def __init__(self, engine):
        """保存单次实验的委托归属和真实回报。"""
        self.engine = engine
        self.clock = self
        self.requests = {}
        self.tickets = {}

    def now(self):
        """历史端以当前注入时间推进有效期。"""
        return self.engine.datetime

    def order_status(self, ticket, request):
        """确保原生回报对应当前有效请求。"""
        receipt = self.tickets[ticket]
        if receipt.request != request:
            raise ValueError("历史委托条款冲突")
        return receipt

    def latest_quote(self, symbol):
        """历史发送只能使用当时已揭示的双边行情。"""
        if symbol not in self.quotes:
            raise QuoteUnavailable(symbol, "当前时点没有已知报价")
        return self.quotes[symbol]

    def submit_order(self, request, *, allow_halted_reduction=False):
        """只使用原生历史撮合；补充保护单由稀疏引擎在真实行情上触发。"""
        if allow_halted_reduction:
            raise ValueError("历史引擎没有持续部署的停机发送授权")
        if request.condition and not request.condition.satisfied(self, self.now()):
            return BrokerOrderStatus(
                order_id="expired:" + request.client_order_id,
                request=request,
                state="canceled",
                broker_status="condition_unavailable",
            )
        engine = self.engine
        symbol = request.symbol + ".SMART"
        volume = int(request.quantity)
        if volume != request.quantity:
            raise ValueError("股票回测要求整股")
        direction = Direction.LONG if request.side == "buy" else Direction.SHORT
        offset = Offset.CLOSE if request.reduce_only else Offset.OPEN
        ticket = request.replaces_order_id
        if ticket:
            if ticket not in engine.protective_stops or request.order_type != "stop":
                raise ValueError("历史引擎仅支持同票修改保护性止损")
            trigger = engine.protective_stops[ticket]
            trigger.order.volume = volume
            trigger.order.price = trigger.trigger_price = float(request.stop_price)
        elif request.order_type == "limit":
            (ticket,) = engine.send_order(
                engine.strategy,
                symbol,
                direction,
                offset,
                float(request.limit_price),
                volume,
                False,
                False,
            )
        elif request.order_type == "market":
            ticket = engine.send_scheduled_market_order(
                symbol, direction, offset, volume, self.now(), "next_actual", "market"
            )
        elif request.side == "sell" and request.reduce_only:
            ticket = engine.send_protective_stop(
                symbol, volume, float(request.stop_price)
            )
        else:
            raise ValueError("历史信号引擎需要已实现的订单类型")
        self.requests[ticket] = request
        if request.client_order_id in engine.action_decisions:
            engine.order_decisions[ticket] = engine.action_decisions[
                request.client_order_id
            ]
        return BrokerOrderStatus(
            order_id=ticket, request=request, state="open", submitted_at=self.now()
        )

    def cancel_order(self, ticket):
        """撤销真实活动委托，状态回调写入本次引擎的回执。"""
        if ticket in self.engine.active_limit_orders:
            self.engine.cancel_order(self.engine.strategy, ticket)
        else:
            self.engine.cancel_custom_order(ticket)


class SignalBacktestingEngine(SparseIntradayBacktestingEngine):
    """以原生订单管理和逐日结算运行同一 SignalPortfolio 模板。"""

    def __init__(self):
        """每次运行单独建立原生订单、历史映射及待生效动作。"""
        super().__init__()
        self.working = WorkingInstructions({})
        self.port = HistoricalOrders(self)
        self.decisions = []
        self.action_decisions = {}

    def stage_actions(self, strategy, actions):
        """把当前原生回调产生的金融动作纳入有效期检查。"""
        if strategy is not self.strategy:
            raise ValueError("历史动作不属于本次实验")
        for intent in self.working.add(actions):
            self.action_decisions[intent.client_order_id] = strategy.current_decision_id
            self.decisions.append(
                {"datetime": self.datetime, **intent.model_dump(mode="json")}
            )

    def order_fact(self, order):
        """将原生历史委托回报与其最初的客户请求关联。"""
        ticket = order.vt_orderid
        request = self.port.requests[ticket]
        state = {
            Status.SUBMITTING: "open",
            Status.NOTTRADED: "open",
            Status.PARTTRADED: "partially_filled",
            Status.ALLTRADED: "filled",
            Status.CANCELLED: "canceled",
            Status.REJECTED: "rejected",
        }[order.status]
        receipt = BrokerOrderStatus(
            order_id=ticket,
            request=request,
            state=state,
            filled_quantity=Decimal(str(order.traded)),
            submitted_at=order.datetime,
        )
        self.port.tickets[ticket] = receipt
        return receipt, self.datetime

    def trade_fact(self, trade):
        """从唯一撮合生成的逐笔回报中提取数量、费用和稳定订单身份。"""
        req = self.port.requests[trade.vt_orderid]
        qty = Decimal(str(trade.volume)) * (1 if req.side == "buy" else -1)
        price = Decimal(str(trade.price))
        fee = abs(qty) * price * Decimal(str(self.rates[trade.vt_symbol]))
        fact = BrokerStatementEntry(
            entry_id=trade.vt_tradeid,
            occurred_at=trade.datetime,
            kind="fill",
            currency="USD",
            cash_amount=-qty * price - fee,
            symbol=req.symbol,
            quantity=qty,
            price=price,
            commission=fee,
            source="vnpy",
            client_order_id=req.client_order_id,
            order_id=trade.vt_orderid,
        )
        return fact, self.datetime

    def consume(self, at, bars, decision, quotes):
        """先执行此前已生效的指令并撮合，再用当时可知的完整输入决策。"""
        if self.datetime is not None and at <= self.datetime:
            raise ValueError("历史输入时钟必须严格递增")
        self.datetime = at
        self.port.quotes = quotes
        symbols = {s.rsplit(".", 1)[0] for s in self.vt_symbols}
        self.working.expire(self.port, self.port.tickets)
        while True:
            results = self.working.advance(self.port, self.port.tickets, symbols)
            result = next(results, None)
            results.close()
            if result is None:
                break
            if result.order_id.startswith(("local:", "expired:")):
                self.port.requests[result.order_id] = result.request
                order = OrderData(
                    symbol=result.request.symbol,
                    exchange=Exchange.SMART,
                    orderid=result.order_id.removeprefix("BACKTESTING."),
                    gateway_name="BACKTESTING",
                    direction=Direction.LONG
                    if result.request.side == "buy"
                    else Direction.SHORT,
                    volume=float(result.request.quantity),
                    status=Status.CANCELLED,
                    datetime=at,
                )
                order.vt_orderid = result.order_id
                self.strategy.update_order(order)
        self.new_bars(at, bars)
        snapshot = self.account_snapshot()
        if snapshot["cash"] < -1e-7:
            raise ValueError("历史现金账户透支")
        quantities = {
            s.rsplit(".", 1)[0]: q for s, q in snapshot["positions"].items() if q
        }
        values = {
            s: Decimal(str(self.bars[s + ".SMART"].close_price)) * q
            for s, q in quantities.items()
        }
        portfolio = PortfolioView(
            equity=snapshot["equity"],
            cash=snapshot["cash"],
            cash_by_currency={"USD": snapshot["cash"]},
            available_funds=snapshot["cash"],
            currency="USD",
            quantities=quantities,
            position_values=values,
            open_orders=tuple(
                r
                for r in self.port.tickets.values()
                if r.state in {"open", "partially_filled"}
            ),
        )
        if decision:
            context = StrategyContext(
                decision_at=at,
                available_at=decision["available_at"],
                input_version=decision["input_version"],
                portfolio=portfolio,
                quotes=quotes,
                features=decision["features"],
            )
            self.strategy.on_market_input(context)
        return portfolio

    def result(self):
        """由原生逐日盈亏、成交和持仓生成标准工件，并验算最后一日现金。"""
        from qrs.experiment.backtest.contracts import BacktestResult
        from qrs.strategy.decisions import decision_frame

        from .adapter import (
            empty_daily_result,
            enrich_daily_ledger,
            order_frame,
            position_frame,
            trade_frame,
        )

        daily = self.calculate_result() if self.trades else empty_daily_result(self)
        metrics = self.calculate_statistics(daily, output=False)
        positions = position_frame(self)
        equity = enrich_daily_ledger(daily, positions)
        if abs(float(equity.iloc[-1]["cash"]) - self.account_snapshot()["cash"]) > 1e-6:
            raise ValueError("历史逐日账本与整账户现金不符")
        metrics["engine"] = "vnpy"
        return BacktestResult(
            metrics=metrics,
            equity=equity,
            trades=trade_frame(self),
            orders=order_frame(self),
            positions=positions,
            signals=pd.DataFrame(self.decisions),
            weights=pd.DataFrame(),
            optimizer_diagnostics=pd.DataFrame(),
            strategy_targets=pd.DataFrame(),
            logs=self.system_logs,
            extra_artifacts={
                "decisions.parquet": decision_frame(self.strategy.decision_records),
                "intraday_equity.parquet": pd.DataFrame(
                    self.intraday_observations,
                    columns=["at", "equity", "cash", "market_value", "net_position"],
                ),
            },
        )
