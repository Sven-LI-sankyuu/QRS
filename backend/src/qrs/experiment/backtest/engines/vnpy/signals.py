"""使带账户规则的原生组合模板消费冻结事件，由稀疏历史引擎独立撮合、计费及结算。"""

from copy import copy
from decimal import Decimal

import pandas as pd

from qrs.brokers.contracts import (
    BrokerOrderStatus,
    BrokerStatementEntry,
    QuoteUnavailable,
)
from qrs.brokers.orders.working import WorkingInstructions
from qrs.data.instruments.calendar import arca_trade_date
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
        self.consumed = {}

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
        if bool(request.arca_session) != bool(self.engine.arca_source):
            raise ValueError("arca_missing_order_scope")
        if request.arca_session:
            if (
                self.engine.currency != "USD"
                or request.arca_session.source != self.engine.arca_source
                or not request.submit_before
                or request.submit_before > request.arca_session.bounds[1]
                or self.now() >= request.submit_before
                or not request.arca_session.executable(
                    self.latest_quote(request.symbol), self.now()
                )
            ):
                raise ValueError("arca_quote_unavailable")
        if request.condition and not request.condition.satisfied(self, self.now()):
            return BrokerOrderStatus(
                order_id="expired:" + request.client_order_id,
                request=request,
                state="canceled",
                broker_status="condition_unavailable",
            )
        engine = self.engine
        symbol = engine.instrument_ids[request.symbol]
        if getattr(engine, "contract_specs", None):
            from qrs.brokers.contracts import validate_order

            validate_order(request, engine.contract_specs[request.symbol])
            volume = float(request.quantity)
            if Decimal(str(volume)) != request.quantity:
                raise ValueError("原生数量不可精确表示")
        else:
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
            if volume <= trigger.order.traded:
                raise ValueError("修改后的保护总量必须大于已成交量")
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
        if request.replaces_order_id:
            engine.strategy.update_order(trigger.order)
            return self.tickets[ticket]
        return BrokerOrderStatus(
            order_id=ticket, request=request, state="open", submitted_at=self.now()
        )

    def cancel_order(self, ticket, *, request):
        """核对同票改量后的当前请求，再由历史引擎撤单并回报终态。"""
        self.order_status(ticket, request)
        if ticket in self.engine.active_limit_orders:
            self.engine.cancel_order(self.engine.strategy, ticket)
        else:
            self.engine.cancel_custom_order(ticket)


class SignalBacktestingEngine(SparseIntradayBacktestingEngine):
    """以原生订单管理和逐日结算运行同一 SignalPortfolio 模板。"""

    def __init__(self, *, exchange, currency, arca_source=None):
        """每次运行单独建立原生订单、历史映射及待生效动作。"""
        super().__init__()
        self.exchange = Exchange(exchange)
        if not currency or len(currency) != 3 or currency != currency.upper():
            raise ValueError("实验需明确结算币种")
        if arca_source is not None and (not arca_source or currency != "USD"):
            raise ValueError("arca_history_requires_source_and_us_cash")
        self.arca_source = arca_source
        self.currency = currency
        self.instrument_ids = {}
        self.working = WorkingInstructions({})
        self.port = HistoricalOrders(self)
        self.decisions = []
        self.action_decisions = {}
        self.currency_replay = None
        self.bounded = set()
        self.price_impact = Decimal(0)
        self.depth = {}

    def update_daily_close(self, bars, dt):
        """专用延长时段实验采用场所交易日，保留原始行情和成交瞬间。"""
        label = arca_trade_date(dt) if self.arca_source else dt.date()
        super().update_daily_close(
            bars, dt.replace(year=label.year, month=label.month, day=label.day)
        )

    def calculate_result(self):
        """原生逐日结算从 datetime.date 取日键，只对该步骤提供按交易日标记的副本。"""
        if not self.arca_source:
            return super().calculate_result()
        originals = self.trades
        try:
            self.trades = {k: copy(v) for k, v in originals.items()}
            for trade in self.trades.values():
                day = arca_trade_date(trade.datetime)
                trade.datetime = trade.datetime.replace(
                    year=day.year, month=day.month, day=day.day
                )
            return super().calculate_result()
        finally:
            self.trades = originals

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
        amount = qty * price * Decimal(str(self.sizes[trade.vt_symbol]))
        fee = abs(amount) * Decimal(str(self.rates[trade.vt_symbol]))
        fact = BrokerStatementEntry(
            entry_id=trade.vt_tradeid,
            occurred_at=trade.datetime,
            kind="fill",
            currency=self.currency,
            cash_amount=-amount - fee,
            symbol=req.symbol,
            quantity=qty,
            price=price,
            commission=fee,
            source="vnpy",
            client_order_id=req.original_client_id or req.client_order_id,
            order_id=trade.vt_orderid,
        )
        # 历史撮合按顺序同步消费，回调失败会终止该次回放。
        ticket = trade.vt_orderid
        self.port.consumed[ticket] = self.port.consumed.get(ticket, 0) + abs(qty)
        return fact, self.datetime

    def _fill(self, order, price, reason, *, quantity=None):
        """同一切片内的止损和市价优先消耗深度。不能核实全量时拒绝推断。"""
        if order.symbol in self.depth:
            amount = order.volume - order.traded if quantity is None else quantity
            if amount > self.depth[order.symbol]:
                raise ValueError("历史切片不足以证明非限价委托已全部成交")
            self.depth[order.symbol] -= amount
        super()._fill(order, price, reason, quantity=quantity)

    def execution_price(self, quote, buy):
        """按明确的双边价格及每股滑点撮合，限价仍约束实际成交价。"""
        price = quote.ask + self.price_impact if buy else quote.bid - self.price_impact
        if price <= 0:
            raise ValueError("滑点超过成交价格")
        return price

    def _match_market(self, scheduled, bar):
        """有深度的市价退出按实际对手价逐次成交，不能用开盘价或补足缺少的流动性。"""
        order = scheduled.order
        if order.symbol not in self.bounded:
            return super()._match_market(scheduled, bar)
        quote = self.port.quotes[order.symbol]
        price = self.execution_price(quote, order.direction == Direction.LONG)
        amount = min(order.volume - order.traded, self.depth[order.symbol])
        if amount:
            self._fill(order, price, scheduled.reason, quantity=amount)

    def _match_protection(self, trigger, bar):
        """有逐时报价深度时只看当前买一。触发后保留余量，后续价格回升也继续执行。"""
        order = trigger.order
        if order.symbol not in self.bounded:
            return super()._match_protection(trigger, bar)
        bid = self.port.quotes[order.symbol].bid
        if not trigger.triggered and bid > Decimal(str(trigger.trigger_price)):
            return
        trigger.triggered = True
        amount = min(order.volume - order.traded, self.depth[order.symbol])
        if amount:
            self._fill(
                order,
                self.execution_price(self.port.quotes[order.symbol], False),
                trigger.reason,
                quantity=amount,
            )

    def cross_limit_order(self):
        """显式给出深度时按该时点可见的对手价逐票消耗。其余仍用原生 Bar 撮合。"""
        if not self.depth and not self.bounded:
            return super().cross_limit_order()
        deferred = {}
        for ticket, order in list(self.active_limit_orders.items()):
            if order.symbol not in self.bounded:
                continue
            self.active_limit_orders.pop(ticket)
            deferred[ticket] = order
            self._notify_pending(order)
            if order.vt_symbol not in self.actual_vt_symbols or not self.depth.get(
                order.symbol
            ):
                continue
            quote = self.port.quotes[order.symbol]
            buy = order.direction == Direction.LONG
            price = self.execution_price(quote, buy)
            if (buy and price > Decimal(str(order.price))) or (
                not buy and price < Decimal(str(order.price))
            ):
                continue
            amount = min(order.volume - order.traded, self.depth[order.symbol])
            self._fill(order, price, "quoted_limit", quantity=amount)
            if order.status == Status.ALLTRADED:
                del deferred[ticket]
        try:
            super().cross_limit_order()
        finally:
            self.active_limit_orders.update(deferred)

    def consume(self, at, bars, decision, quotes, *, currency_frame=None):
        """先执行此前已生效的指令并撮合，再用当时可知的完整输入决策。"""
        if not self.instrument_ids:
            self.instrument_ids = {v.rsplit(".", 1)[0]: v for v in self.vt_symbols}
            if len(self.instrument_ids) != len(self.vt_symbols) or any(
                v.rsplit(".", 1)[1] != self.exchange.value for v in self.vt_symbols
            ):
                raise ValueError("账户回放合约身份冲突")
        if (
            not at.tzinfo
            or any(
                key != bar.vt_symbol or key not in self.vt_symbols or bar.datetime != at
                for key, bar in bars.items()
            )
            or any(
                key != q.symbol or key not in self.instrument_ids or q.observed_at > at
                for key, q in quotes.items()
            )
        ):
            raise ValueError("回放行情超出冻结范围或当前时钟")
        if self.arca_source:
            if (
                currency_frame is not None
                or any(
                    not q.arca_session
                    or q.arca_session.source != self.arca_source
                    or not q.arca_session.contains(at)
                    or not q.arca_session.contains(q.observed_at)
                    for q in quotes.values()
                )
                or any(b.symbol not in quotes for b in bars.values())
            ):
                raise ValueError("arca_invalid_history_scope")
        elif any(q.arca_session for q in quotes.values()):
            raise ValueError("arca_missing_history_source")
        if self.datetime is not None and at <= self.datetime:
            raise ValueError("历史输入时钟必须严格递增")
        if self.datetime is None and currency_frame is not None:
            from .currency import CurrencyReplay

            if self.currency != "USD":
                raise ValueError("当前多币种回放需要美元本位")
            self.currency_replay = CurrencyReplay(self.capital)
        if (currency_frame is None) != (self.currency_replay is None):
            raise ValueError("逐币资金须覆盖全部决策与撮合时刻")
        self.datetime = at
        self.port.quotes = quotes
        self.depth = {}
        for symbol, q in quotes.items():
            if q.available_volume is None:
                if symbol in self.bounded:
                    raise ValueError("历史切片丢失已声明的可成交量")
                continue
            if q.observed_at != at or q.available_volume != int(q.available_volume):
                raise ValueError("历史成交量必须是当前时点的整股数量")
            self.depth[symbol] = int(q.available_volume)
            self.bounded.add(symbol)
        if any(
            bar.symbol in self.bounded and bar.symbol not in self.depth
            for bar in bars.values()
        ):
            raise ValueError("历史切片丢失已声明的双边报价")
        symbols = {s.rsplit(".", 1)[0] for s in self.vt_symbols}
        self.working.expire(self.port, self.port.tickets)
        while True:
            results = self.working.advance(
                self.port, self.port.tickets, symbols, consumed=self.port.consumed
            )
            result = next(results, None)
            results.close()
            if result is None:
                break
            if result.order_id.startswith(("local:", "expired:")):
                self.port.requests[result.order_id] = result.request
                order = OrderData(
                    symbol=result.request.symbol,
                    exchange=self.exchange,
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
        for ticket in self.active_limit_orders:
            request = self.port.requests[ticket]
            if (
                request.arca_session
                and self.instrument_ids[request.symbol] in bars
                and (
                    request.symbol not in quotes
                    or not request.arca_session.executable(quotes[request.symbol], at)
                )
            ):
                raise ValueError("arca_bar_without_executable_quote")
        self.new_bars(at, bars)
        snapshot = self.account_snapshot()
        if snapshot["cash"] < -1e-7:
            raise ValueError("历史现金账户透支")
        quantities = {
            s.rsplit(".", 1)[0]: q for s, q in snapshot["positions"].items() if q
        }
        values = {
            s: Decimal(str(self.bars[self.instrument_ids[s]].close_price))
            * Decimal(str(q))
            * Decimal(str(self.sizes[self.instrument_ids[s]]))
            for s, q in quantities.items()
        }
        balances = {self.currency: snapshot["cash"]}
        settled = None
        if self.currency_replay:
            balances, settled, offset = self.currency_replay.apply(
                at, currency_frame, snapshot["cash"]
            )
            for key in ("cash", "equity"):
                snapshot[key] += float(offset)
                if (
                    self.intraday_observations
                    and self.intraday_observations[-1]["at"] == at.isoformat()
                ):
                    self.intraday_observations[-1][key] = snapshot[key]
        portfolio = PortfolioView(
            equity=snapshot["equity"],
            cash=snapshot["cash"],
            cash_by_currency=balances,
            settled_by_currency=settled,
            available_funds=snapshot["cash"],
            currency=self.currency,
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
        adjustment = self.currency_replay.adjust(daily) if self.currency_replay else 0
        metrics = self.calculate_statistics(daily, output=False)
        metrics["funding_basis"] = (
            "verified_currency_ledger"
            if self.currency_replay
            else f"{self.currency.lower()}_cash_assumption"
        )
        positions = position_frame(self)
        equity = enrich_daily_ledger(daily, positions)
        if (
            abs(
                float(equity.iloc[-1]["cash"])
                - self.account_snapshot()["cash"]
                - adjustment
            )
            > 1e-6
        ):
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
                **(
                    {
                        "currency_ledger.parquet": pd.DataFrame(
                            self.currency_replay.receipts
                        )
                    }
                    if self.currency_replay
                    else {}
                ),
                "decisions.parquet": decision_frame(self.strategy.decision_records),
                "intraday_equity.parquet": pd.DataFrame(
                    self.intraday_observations,
                    columns=["at", "equity", "cash", "market_value", "net_position"],
                ),
            },
        )


def run_account_events(
    rows,
    config,
    template,
    *,
    exchange,
    currency,
    arca_source=None,
    required=(),
    prepare=None,
    verify=None,
):
    """从冻结事件表复用原生账户、成交和结算。仅消费显式报价与本时点实际行情。"""
    import json

    from qrs.brokers.contracts import BrokerQuote
    from vnpy.trader.constant import Interval
    from vnpy.trader.object import BarData

    exchange = Exchange(exchange)
    if rows.empty or rows.event_id.duplicated().any():
        raise ValueError("完整账户事件为空或身份重复")
    moments = pd.to_datetime(rows["at_time"], utc=True)
    if not moments.is_monotonic_increasing or moments.duplicated().any():
        raise ValueError("完整账户事件时钟必须严格递增")
    documents = [json.loads(payload) for payload in rows.event_json]
    symbols = sorted(
        {symbol + "." + exchange.value for item in documents for symbol in item["bars"]}
    )
    if not symbols or not set(required) <= set(symbols):
        raise ValueError("账户回放缺少必需资产行情")
    engine = SignalBacktestingEngine(
        exchange=exchange, currency=currency, arca_source=arca_source
    )
    portfolio = config.portfolio
    if (
        portfolio.allow_short
        or portfolio.allow_financing
        or (config.execution.contract_size != 1 and not config.execution.contract)
    ):
        raise ValueError("该账户回放仅支持无融资的整股买入和持仓卖出")
    if config.cost.slippage and any(
        item["quotes"].get(symbol, {}).get("available_volume") is None
        for item in documents
        for symbol in item["bars"]
    ):
        raise ValueError("按实际价格计入滑点需要明确双边深度")
    spec = getattr(config.execution, "contract", None)
    interval = Interval(getattr(template, "bar_interval", Interval.MINUTE.value))
    if spec is not None:
        if (
            symbols != [spec.symbol + "." + exchange.value]
            or currency != spec.currency
            or not hasattr(template, "execution_choices")
            or arca_source
            or any("currency_frame" in item for item in documents)
        ):
            raise ValueError("冻结合约与回放标的或账户不符")
        engine.contract_specs = {spec.symbol: spec}
        engine.execution_method = template.execution_choices[0]
    engine.price_impact = Decimal(str(config.cost.slippage))
    engine.set_parameters(
        vt_symbols=symbols,
        interval=interval,
        start=moments.iloc[0].to_pydatetime(),
        end=moments.iloc[-1].to_pydatetime(),
        capital=portfolio.capital,
        rates=dict.fromkeys(symbols, config.cost.commission_rate),
        # 已反映在成交价格中，禁止在现金账再次扣除。
        slippages=dict.fromkeys(symbols, 0),
        sizes=dict.fromkeys(symbols, config.execution.contract_size),
        priceticks=dict.fromkeys(symbols, config.execution.price_tick),
    )
    engine.add_strategy(template, config.strategy_parameters)
    engine.strategy.on_init()
    engine.strategy.inited = True
    engine.strategy.on_start()
    engine.strategy.trading = True
    audit = []
    for stamp, item in zip(moments, documents, strict=True):
        at = stamp.to_pydatetime()
        quotes = {s: BrokerQuote.model_validate(v) for s, v in item["quotes"].items()}
        bars = {
            s + "." + exchange.value: BarData(
                symbol=s,
                exchange=exchange,
                datetime=at,
                interval=interval,
                open_price=v["open"],
                low_price=v["low"],
                high_price=v["high"],
                close_price=v["close"],
                volume=v["volume"],
                gateway_name="HISTORY",
            )
            for s, v in item["bars"].items()
        }
        if prepare is not None:
            prepare(item)
        account = engine.consume(
            at,
            bars,
            item.get("decision"),
            quotes,
            currency_frame=item.get("currency_frame"),
        )
        audit.append(
            dict(
                at=at,
                cash=float(account.cash),
                equity=float(account.equity),
                positions=json.dumps(
                    {
                        s: int(q) if q == int(q) else str(q)
                        for s, q in account.quantities.items()
                    },
                    sort_keys=True,
                ),
                active=json.dumps(
                    [r.model_dump(mode="json") for r in account.open_orders],
                    sort_keys=True,
                ),
                actions=json.dumps(
                    sorted(
                        engine.working.intents.keys()
                        - engine.working.done.keys()
                        - engine.working.retired
                    )
                ),
                fills=len(engine.trades),
                state=json.dumps(
                    engine.strategy.rule.dump_state(), sort_keys=True, default=str
                ),
            )
        )
    engine.strategy.trading = False
    engine.strategy.on_stop()

    if verify is not None:
        verify(engine.strategy.rule)
    result = engine.result()
    result.extra_artifacts["account_events.parquet"] = pd.DataFrame(audit)
    return result
