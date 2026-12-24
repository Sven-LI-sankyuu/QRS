"""装配一个冻结的原生组合模板。引擎管理回调和活动委托，账户会话管理发送与核对。"""

import time
from collections import defaultdict
from concurrent.futures import Future
from decimal import Decimal
from pathlib import Path
from threading import current_thread

from vnpy.event import Event, EventEngine
from vnpy.trader.constant import Exchange, Interval
from vnpy.trader.engine import MainEngine
from vnpy.trader.object import BarData
from vnpy.trader.utility import TRADER_DIR
from vnpy_portfoliostrategy.engine import StrategyEngine

from qrs.brokers.accounts.portfolio import account_portfolio
from qrs.brokers.accounts.read_timing import measure_read
from qrs.brokers.contracts import BrokerOrderStatus, QuoteUnavailable
from qrs.brokers.orders.working import WorkingInstructions
from qrs.deployment.runtime.vnpy.gateway import AccountGateway
from qrs.strategy.adapters.vnpy.signals import SignalPortfolio
from qrs.strategy.adapters.vnpy.targets import portfolio_template
from qrs.strategy.definition.core import StrategyContext


class PortfolioEvents(EventEngine):
    """等待原生事件队列中的回调完成，再持久化对应输入的结果。"""

    def __init__(self):
        """由原生分发线程执行回调，同步将原始异常传给部署进程。"""
        super().__init__()
        self.error = None
        self.register("qrs.callback", self._invoke)

    def _invoke(self, event):
        """向等待方返回回调结果及此前异步回报异常。"""
        future, function, args = event.data
        try:
            if self.error:
                raise self.error
            future.set_result(function(*args))
        except BaseException as exc:
            self.error = exc
            future.set_exception(exc)

    def _process(self, event):
        """保留原生路由并使订单或成交回调失败可见。"""
        try:
            super()._process(event)
        except BaseException as exc:
            self.error = exc

    def call(self, function, *args):
        """按引擎队列顺序执行，在回调未结束时不推进下一笔输入。"""
        if current_thread() is self._thread:
            raise RuntimeError("禁止在原生事件回调内同步等待自身")
        future = Future()
        self.put(Event("qrs.callback", (future, function, args)))
        return future.result()


class FrozenPortfolioEngine(StrategyEngine):
    """只装配发布选中的模板，持久状态由部署事件日志原子记录。"""

    def call_strategy_func(self, strategy, func, params=None):
        """异常向部署传播，以便触发持久停单。"""
        strategy.current_decision_id = None
        strategy.decision_context = {}
        try:
            return func() if params is None else func(params)
        finally:
            strategy.current_decision_id = None
            strategy.decision_context = {}

    def save_strategy_setting(self):
        """发布清单已经冻结类名和参数。"""

    def sync_strategy_data(self, strategy):
        """部署在权威回报入队后保存策略变量和委托归属。"""

    def record_decision(self, strategy, record):
        """在任何委托发送之前提交决策原件，写入失败沿用审计失败合同。"""
        if strategy not in self.strategies.values():
            raise ValueError("决策缺少当前策略归属")
        manifest = self.main_engine.get_gateway("QRS").session.manifest
        record = record.model_copy(
            update={
                "deployment_id": manifest.deployment_id,
                "release_id": manifest.release_id,
                "instrument_id": record.instrument_id.removesuffix(
                    ".SMART"
                ).removesuffix(".LOCAL")
                if record.instrument_id
                else None,
            }
        )
        self.decision_store.append(
            "decision_record",
            record.model_dump(mode="json"),
            "decision:" + record.decision_id,
        )

    def validate_target_timing(self, timing):
        """权重路径仅执行已生效目标，无法等待的合同在任何发单前明确拒绝。"""
        now = self.main_engine.get_gateway("QRS").session.clock.now()
        if now < timing.effective_at:
            raise ValueError("原生权重驱动不支持等待未来目标：effective_at 尚未到达")
        if now >= timing.expires_at:
            raise ValueError("目标已过期，禁止新增委托")

    def send_order(self, strategy, *args, **kwargs):
        """只在本次原生发送期间携带明确的决策身份。"""
        gateway = self.main_engine.get_gateway("QRS")
        timing = getattr(strategy, "_target_timing", None)
        if timing is not None:
            self.validate_target_timing(timing)
        gateway.target_timing = timing
        gateway.decision_id = getattr(strategy, "current_decision_id", None)
        try:
            return super().send_order(strategy, *args, **kwargs)
        finally:
            gateway.decision_id = None
            gateway.target_timing = None

    def record_diagnostics(self, strategy, row):
        """同次打分与约束证据在发送前进入现有诊断事件。"""
        context = strategy.decision_context
        self.decision_store.append(
            "strategy_decision",
            dict(
                event_id=context.get("input_event_id"),
                input_version=context.get("input_version"),
                **{
                    key: value.isoformat() if hasattr(value, "isoformat") else value
                    for key, value in row.items()
                },
            ),
        )

    @staticmethod
    def trade_fact(trade):
        """取出券商逐笔成交及本次回调可知时间。"""
        return trade.extra["fact"], trade.extra["at"]

    @staticmethod
    def order_fact(order):
        """取出单票权威委托回报及观察时间。"""
        return order.extra["fact"], order.extra["at"]

    def stage_actions(self, strategy, actions):
        """原生回调依照归属登记后继指令，派发仍由账户会话控制。"""
        if strategy not in self.strategies.values():
            raise ValueError("金融动作缺少当前策略归属")
        gateway = self.main_engine.get_gateway("QRS")
        for intent in self.working.add(actions):
            record = dict(
                client_id=intent.client_order_id,
                decision_id=getattr(strategy, "current_decision_id", None),
                at=gateway.session.clock.now().isoformat(),
                action=intent.model_dump(mode="json"),
            )
            self.decision_store.append(
                "vnpy_action", record, "action:" + intent.client_order_id
            )
            gateway.action_decisions[intent.client_order_id] = record["decision_id"]

    def close(self):
        """保持账户保护单，释放原生初始化线程。"""
        self.init_executor.shutdown(wait=True)


class NativePortfolio:
    """以同一原生模板运行可恢复的美股组合，行情和账户事实分别接入。"""

    def __init__(self, implementation, session, store, *, runtime_identity=None):
        """从策略登记及本发布的检查点装配原生主引擎、订单管理与组合引擎。"""
        cls = portfolio_template(implementation)
        if TRADER_DIR != Path.cwd() or not (Path.cwd() / ".vntrader").is_dir():
            raise ValueError("VN.py 必须在部署专属进程和状态目录中初始化")
        caps = session.broker.capabilities()
        caps.require_portfolio(cls)
        if not callable(getattr(session.broker, "order_status", None)):
            raise ValueError("原生部署要求权威委托终态和逐笔成交查询")
        self.market_inputs = None
        self.session, self.store = session, store
        self.instance = session.registry.get(session.manifest.deployment_id)
        self.runtime_identity = runtime_identity
        self.closed = False
        self.stopping = (store.latest_payload("vnpy_shutdown") or {}).get("state") in {
            "pending",
            "running",
        }
        self.events = PortfolioEvents()
        self.main = MainEngine(self.events)
        try:
            self.observation_due = False
            self.input_reference = None
            self.frozen_input = None
            self.gateway = self.main.add_gateway(AccountGateway)
            self.gateway.connect({"session": session, "store": store})
            self.engine = self.main.add_engine(FrozenPortfolioEngine)
            self.engine.decision_store = store
            self.engine.decision_calendar = self.instance.calendar
            self.engine.decision_timezone = self.instance.timezone
            # 先恢复订单管理器缓存，随后才注册策略回调，避免再次投递旧终态。
            checkpoint = store.latest_event("vnpy_checkpoint")
            old = checkpoint.payload if checkpoint else {}
            if ref := old.get("input_reference"):
                original = store.event(ref["event_id"])
                if (
                    not original
                    or original.kind != "strategy_input"
                    or original.digest != ref["digest"]
                    or original.sequence >= checkpoint.sequence
                    or original.payload["input_version"] != ref["version"]
                ):
                    raise ValueError("检查点引用的冻结输入不一致")
                self.input_reference = ref
                self.frozen_input = original.payload["features"]["inputs"]
                old["variables"]["rule_state"]["inputs"] = self.frozen_input
            self.gateway.restore(old.get("tickets", {}))
            self.engine.working = WorkingInstructions(old.get("instructions", {}))
            known = self.engine.working.done.keys() | {
                r.request.client_order_id for r in self.gateway.tickets.values()
            }
            for event in store.iter_kind_events({"vnpy_submission"}):
                client = event.payload["client_id"]
                if client in known:
                    continue
                receipt = session.recorded_submission(client)
                if receipt:
                    self.gateway.tickets[receipt.order_id] = receipt
                    if client in self.engine.working.intents:
                        self.engine.working.done[client] = receipt.order_id
                        self.engine.working.current[receipt.order_id] = client
            for receipt in self.gateway.tickets.values():
                self.gateway.on_order(self.gateway.order_data(receipt))
            self.events.call(lambda: None)
            self.engine.register_event()
            self.engine.classes[cls.__name__] = cls
            self.name = session.manifest.strategy_id
            self.suffix = "." + self.gateway.exchange.value
            if self.gateway.exchange == Exchange.LOCAL and (
                self.instance.currency,
                self.instance.calendar,
                self.instance.timezone,
            ) != ("USDT", "24/7", "UTC"):
                raise ValueError("现货部署必须冻结 USDT、24/7 与 UTC")
            self.symbols = [s + self.suffix for s in session.manifest.symbols]
            if old and (
                old["symbols"] != self.symbols
                or (
                    old["release"] != session.manifest.release_id
                    and (
                        not runtime_identity
                        or old.get("runtime_identity") != runtime_identity
                    )
                )
            ):
                raise ValueError("原生检查点需要显式交接")
            self.seen = set(old.get("fills", ()))
            self.engine.strategy_data[self.name] = old.get("variables", {})
            self.events.call(
                self.engine.add_strategy,
                cls.__name__,
                self.name,
                self.symbols,
                session.manifest.strategy_parameters,
            )
            self.strategy = self.engine.strategies[self.name]
            for receipt in self.gateway.tickets.values():
                vt_id = self.gateway.order_data(receipt).vt_orderid
                self.engine.orderid_strategy_map[vt_id] = self.strategy
                if receipt.state in {"open", "partially_filled"}:
                    self.strategy.active_orderids.add(vt_id)
            self.events.call(self.engine._init_strategy, self.name)
            if old and hasattr(getattr(self.strategy, "rule", None), "restore_inputs"):
                self.strategy.rule.restore_inputs(
                    e.payload
                    for e in store.iter_kind_events(
                        {"strategy_input"}, through_sequence=checkpoint.sequence
                    )
                )
            store.append(
                "vnpy_shutdown", {"state": "pending" if self.stopping else "running"}
            )
            self.refresh()
            if not self.stopping:
                self.events.call(self.engine.start_strategy, self.name)
            self.last_bar = old.get("last_bar")
        except BaseException:
            self.main.close()
            raise

    def refresh(self, *, decision_batch=None):
        """等待券商实际状态进入原生缓存后再接受下一根行情。"""
        with measure_read("native_portfolio"):
            self.gateway.refresh_portfolio(decision_batch=decision_batch)
        with measure_read("execution_reconcile"):
            self.gateway.refresh(
                self.session.manifest.observation.statement_start
                or self.store.config.created_at,
                self.seen,
                decision_batch=decision_batch,
            )
        self.events.call(lambda: None)

    def _idle_batch(self):
        """只有没有活动委托、待发送动作及策略仓位的自适应决策，才共享本轮全量证据。"""
        if any(
            v.state in {"open", "partially_filled"}
            for v in self.gateway.tickets.values()
        ):
            return None
        work = self.engine.working
        if any(
            k not in work.done and k not in work.retired for k in work.intents
        ) or any(self.strategy.pos_data.values()):
            return None
        since = (
            self.session.manifest.observation.statement_start
            or self.store.config.created_at
        )
        return self.session.idle_decision_batch(since)

    def advance(self, *, stopping=False):
        """给已生效动作绑定原生回报路由，并以权威流水驱动后继保护。"""
        if not stopping and self.engine.working.expire(
            self.session, self.gateway.tickets
        ):
            self.refresh()
        while True:
            if stopping:
                self._retire_pending()
            if any(
                k not in self.engine.working.done
                and k not in self.engine.working.retired
                for k in self.engine.working.intents
            ):
                self.checkpoint()
            completed = set(self.engine.working.done)
            results = self.engine.working.advance(
                self.session,
                self.gateway.tickets,
                self.gateway.symbols,
                stopping=stopping,
                before_submit=self.gateway.record_submission,
                on_error=self.gateway.record_failure,
            )
            result = next(results, None)
            results.close()
            if result is None:
                break
            self.observation_due = True
            for key in self.engine.working.done.keys() - completed:
                self.gateway.record_order_result(result, client_id=key)
            vt_id = self.gateway.order_data(result).vt_orderid
            self.engine.orderid_strategy_map[vt_id] = self.strategy
            if result.state in {"open", "partially_filled"}:
                self.strategy.active_orderids.add(vt_id)
            self.refresh()

    def _retire_pending(self):
        """把未发送动作的本地结束反馈给规则，释放预留并保留真实保护需求。"""
        working = self.engine.working
        previous = working.retired.copy()
        protection = working.stop_pending()
        for key in sorted(working.retired - previous):
            intent = working.intents[key]
            if intent.action != "submit":
                continue
            receipt = BrokerOrderStatus(
                order_id="retired:" + key,
                request=intent.to_broker_request(intent.effective_at),
                state="canceled",
                broker_status="not_submitted",
            )
            self.store.append("vnpy_local_retirement", receipt.model_dump(mode="json"))
            self.gateway.tickets[receipt.order_id] = receipt
            working.done[key] = receipt.order_id
            order = self.gateway.order_data(receipt)
            self.engine.orderid_strategy_map[order.vt_orderid] = self.strategy
            self.gateway.on_order(order)
            self.gateway.reported[receipt.order_id] = receipt
        self.events.call(lambda: None)
        return protection

    def process(self, event):
        """将同一时点的已知完整行情交给模板，关闭单根行情的发送身份后核对成交。"""
        if self.stopping or self.closed:
            raise PermissionError("原生会话已停止接收策略输入")
        shared = (
            self._idle_batch()
            if (
                event.decision
                or event.event_id.startswith("account-")
                or (
                    self.market_inputs is not None
                    and event.event_id.startswith("poll-")
                )
            )
            and isinstance(self.strategy, SignalPortfolio)
            else None
        )
        self.refresh(decision_batch=shared)
        self.advance()
        self.strategy.current_decision_id = None
        decision = event.decision
        if decision and hasattr(self.strategy, "on_market_input"):
            rule = self.strategy.rule
            features = decision.features
            with measure_read("decision_portfolio"):
                portfolio = account_portfolio(
                    self.session, decision_batch=shared[0] if shared else None
                )
            waiting = []
            if self.market_inputs is not None:
                at, quotes, features = self.market_inputs.decision_snapshot(
                    features, self.session.clock
                )
                if set(rule.quote_symbols(features)) != set(quotes):
                    raise ValueError("决策报价身份与规则不符")
            else:
                symbols = rule.quote_symbols(features)
                if not set(symbols) <= self.gateway.symbols:
                    raise ValueError("规则选取了发布范围外的标的")
                quotes = {}
                for symbol in symbols:
                    try:
                        quotes[symbol] = self.session.broker.latest_quote(symbol)
                    except QuoteUnavailable as error:
                        waiting.append(dict(symbol=symbol, reason=error.reason))
                at = self.session.clock.now()
            if (
                not set(quotes) <= self.gateway.symbols
                or decision.available_at > at
                or decision.signal_at > at
            ):
                raise ValueError("决策行情越过发布范围或可知时间")
            if waiting:
                self.store.append(
                    "strategy_quote_unavailable",
                    {"event_id": event.event_id, "quotes": waiting},
                )
            verify = getattr(self.session.broker, "require_portfolio_current", None)
            if callable(verify):
                verify()
            context = StrategyContext(
                decision_at=at,
                available_at=decision.available_at,
                portfolio=portfolio,
                quotes=quotes,
                features=features,
                input_version=decision.input_version,
                model_digests=decision.model_digests,
            )
            original = self.store.append(
                "strategy_input",
                context.model_dump(mode="json"),
                "context:" + event.event_id,
            )
            if (
                getattr(rule, "immutable_session_inputs", False)
                and "inputs" in context.features
            ):
                self.input_reference = dict(
                    event_id=original.event_id,
                    digest=original.digest,
                    version=context.input_version,
                )
                self.frozen_input = context.features["inputs"]
            with measure_read("strategy_callback"):
                self.events.call(self.strategy.on_market_input, context)
            self.advance()
        elif decision:
            if (
                max(decision.available_at, decision.signal_at)
                > self.session.clock.now()
            ):
                raise ValueError("策略输入超出实际可知时间")
            at = decision.signal_at
            if self.last_bar and at.timestamp() <= self.last_bar:
                raise ValueError("原生组合行情时间重复或倒序")
            values = decision.features["bars"]
            if self.gateway.exchange == Exchange.LOCAL:
                import pandas as pd

                from qrs.data.quality.continuous_grid import STEPS
                from qrs.experiment.backtest.engines.vnpy.continuous import (
                    confirmed_bars,
                )

                frequency = self.strategy.rule.parameters.frequency
                source = pd.DataFrame(decision.features["source_bars"])
                for key in ("timestamp", "bar_start", "bar_end", "available_at"):
                    source[key] = pd.to_datetime(source[key], utc=True)
                confirmed = confirmed_bars(
                    source,
                    start=decision.available_at - STEPS[frequency],
                    end=decision.available_at,
                    frequency=frequency,
                    symbols=list(self.session.manifest.symbols),
                    as_of=decision.available_at,
                )
                fields = ["open", "high", "low", "close", "volume"]
                if confirmed.set_index("symbol")[fields].to_dict("index") != values:
                    raise ValueError("现货输入与已确认的原生行情不符")
            if set(values) != set(self.session.manifest.symbols):
                raise ValueError("原生组合行情标的不完整")
            bars = {}
            for symbol, bar in values.items():
                interval = Interval.DAILY
                if self.gateway.exchange == Exchange.LOCAL:
                    interval = {"1d": Interval.DAILY, "1h": Interval.HOUR, "4h": None}[
                        self.strategy.rule.parameters.frequency
                    ]
                value = BarData(
                    symbol=symbol,
                    exchange=self.gateway.exchange,
                    datetime=at,
                    interval=interval,
                    open_price=bar["open"],
                    high_price=bar["high"],
                    low_price=bar["low"],
                    close_price=bar["close"],
                    volume=bar["volume"],
                    gateway_name="QRS",
                )
                if (
                    not 0
                    < value.low_price
                    <= min(value.open_price, value.close_price)
                    <= max(value.open_price, value.close_price)
                    <= value.high_price
                ):
                    raise ValueError("原生组合行情价格无效")
                bars[value.vt_symbol] = value
            self.gateway.event_id, self.gateway.sequence = event.event_id, 0
            self.strategy.decision_context = dict(
                decision_at=self.session.clock.now(),
                available_at=decision.available_at,
                input_event_id=event.event_id,
                input_version=decision.input_version,
                calendar=self.instance.calendar,
                timezone=self.instance.timezone,
            )
            if hasattr(self.strategy, "set_input_context"):
                portfolio = account_portfolio(
                    self.session, decision_batch=shared[0] if shared else None
                )
                quotes = {
                    symbol: self.session.broker.latest_quote(symbol)
                    for symbol in values
                }
                verify = getattr(self.session.broker, "require_portfolio_current", None)
                if callable(verify):
                    verify()
                self.strategy.decision_context["decision_at"] = self.session.clock.now()
                self.strategy.set_input_context(
                    StrategyContext(
                        decision_at=self.strategy.decision_context["decision_at"],
                        available_at=decision.available_at,
                        input_version=decision.input_version,
                        portfolio=portfolio,
                        quotes=quotes,
                        features=decision.features,
                    )
                )
            targets_start = len(getattr(self.strategy, "weight_records", []))
            try:
                self.events.call(self.strategy.on_bars, bars)
                for row in getattr(self.strategy, "weight_records", [])[targets_start:]:
                    self.store.append(
                        "strategy_target",
                        dict(
                            event_id=event.event_id,
                            input_version=decision.input_version,
                            **{
                                k: str(v) if hasattr(v, "isoformat") else v
                                for k, v in row.items()
                            },
                        ),
                    )
            finally:
                self.gateway.event_id = None
                self.strategy.current_decision_id = None
                self.strategy.decision_context = {}
            self.last_bar = at.timestamp()
            self.refresh()
        self.checkpoint()
        if shared is not None and event.event_id.startswith("account-ordinary-"):
            return shared[0]
        return None

    def checkpoint(self):
        """一起保存已消费成交、原票、待执行动作与回调产生的策略状态。"""
        variables = self.strategy.get_variables()
        for key in ("inited", "trading"):
            variables.pop(key)
        if self.input_reference:
            state = variables["rule_state"].copy()
            if state.pop("inputs") is not self.frozen_input:
                raise ValueError("冻结日包已被替换，禁止沿用旧引用")
            variables["rule_state"] = state
        self.store.append(
            "vnpy_checkpoint",
            {
                "release": self.session.manifest.release_id,
                "runtime_identity": self.runtime_identity,
                "symbols": self.symbols,
                "variables": variables,
                "input_reference": self.input_reference,
                "last_bar": self.last_bar,
                "tickets": {
                    k: v.model_dump(mode="json")
                    for k, v in self.gateway.tickets.items()
                },
                "instructions": self.engine.working.snapshot(),
                "fills": sorted(self.seen),
            },
        )

    def release_resources(self, *, interrupted=False):
        """释放当前进程的事件线程，有限输入批次可从原检查点接续。"""
        if not self.closed:
            if interrupted:
                self.stopping = True
                self.store.append(
                    "vnpy_shutdown",
                    {"state": "pending", "error": "sender_not_acquired"},
                )
            self.closed = True
            self.main.close()
            if not self.stopping:
                self.store.append("vnpy_shutdown", {"state": "detached"})

    def _cancel_ordinary(self):
        """先按原票查询，撤销本策略的普通在途单；每次只发送一次撤单。"""
        failures = []
        for ticket, prior in list(self.gateway.tickets.items()):
            request = prior.request
            if prior.state not in {"open", "partially_filled"} or (
                request.reduce_only and request.order_type == "stop"
            ):
                continue
            try:
                current = self.session.order_status(ticket, request)
                if current.state in {"open", "partially_filled"}:
                    self.session.cancel_order(ticket, request=request)
            except Exception as exc:
                # 单票回执丢失时继续撤其他普通票；未知回执留在账户账本。
                failures.append(exc)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("普通挂单撤单未全部核实", failures)

    def protection_coverage(self):
        """按归属持仓、真实累计成交和已确认的剩余保护计算缺口，未发送意图不计入覆盖。"""
        required = set()
        if "stop" in getattr(self.strategy, "required_order_types", ()):
            exempt = set(getattr(self.strategy, "unprotected_symbols", ()))
            required.update(
                k.removesuffix(self.suffix)
                for k, v in self.strategy.pos_data.items()
                if v and k.removesuffix(self.suffix) not in exempt
            )
        required.update(
            i.symbol
            for i in self.engine.working.intents.values()
            if i.reduce_only and i.order_type == "stop" and i.action != "cancel"
        )
        covered = defaultdict(Decimal)
        positions = {
            symbol: Decimal(str(self.strategy.get_pos(symbol + self.suffix)))
            for symbol in required
        }
        unresolved = set()
        for ticket, receipt in self.gateway.tickets.items():
            request = receipt.request
            symbol = request.symbol
            if receipt.filled_quantity != self.gateway.filled.get(ticket, Decimal(0)):
                unresolved.add(symbol)
            if receipt.state not in {"open", "partially_filled"} or not (
                request.reduce_only and request.order_type == "stop"
            ):
                continue
            owned = positions.setdefault(
                symbol, Decimal(str(self.strategy.get_pos(symbol + self.suffix)))
            )
            left = request.quantity - receipt.filled_quantity
            if (
                left <= 0
                or (request.side == "sell") != (owned > 0)
                or receipt.broker_status == "submitted"
                or self.gateway.reported.get(ticket) != receipt
            ):
                unresolved.add(symbol)
                continue
            covered[symbol] += left if request.side == "sell" else -left
        return [
            dict(
                symbol=symbol,
                owned=str(positions.get(symbol, 0)),
                covered=str(covered[symbol]),
                confirmed=symbol not in unresolved
                and positions.get(symbol, 0) == covered[symbol],
            )
            for symbol in sorted(positions.keys() | unresolved)
            if positions.get(symbol) or covered[symbol] or symbol in unresolved
        ]

    def _protection_gap(self):
        """正式停机还须独立核实账户持仓，并确认所有普通订单终结。"""
        for receipt in self.gateway.tickets.values():
            request = receipt.request
            if receipt.state in {"open", "partially_filled"} and not (
                request.reduce_only and request.order_type == "stop"
            ):
                return "普通挂单尚未取得终态"
        positions = {p.symbol: p.quantity for p in self.session.broker.positions()}
        for row in self.protection_coverage():
            owned = Decimal(row["owned"])
            account = positions.get(row["symbol"], Decimal(0))
            if not row["confirmed"] or (
                owned and (account * owned <= 0 or abs(account) < abs(owned))
            ):
                return "成交、减仓保护数量与归属仓位或账户仓位不符"
        return None

    def close(self, *, timeout=10, wait=time.sleep):
        """正式停机先持久停单，核对撤单和晚到成交，只允许原策略补足减仓保护。"""
        if self.closed:
            return
        self.stopping = True
        self.strategy.trading = False
        gap = None
        try:
            self.store.append("vnpy_shutdown", {"state": "pending"})
            self.session.kill_switch.halt("strategy_session_stopping")
            if (
                self.session.registry.control(self.session.manifest.deployment_id)[
                    "state"
                ]
                == "active"
            ):
                self.session.registry.transition(
                    self.session.manifest.deployment_id,
                    "paused",
                    "原生会话停止，核对挂单与保护",
                )
            # 决策回调失败时事件队列保持失败；仍须先撤销已知普通挂单。
            self._cancel_ordinary()
            self._retire_pending()
            # 只有成功投递的回报和变量才可一起进入检查点。
            if self.events.error is None:
                self.checkpoint()
            self.events.call(self.strategy.on_stop)
            deadline = time.monotonic() + timeout
            while True:
                self.refresh()
                self._retire_pending()
                self.checkpoint()
                self.advance(stopping=True)
                pending = self._retire_pending()
                self.checkpoint()
                self.session.require_known_outcomes()
                gap = None if pending else self._protection_gap()
                if not pending and gap is None:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "停止未核实，请核对普通挂单终态、逐笔成交与减仓保护"
                    )
                wait(0.05)
            self.store.append("vnpy_shutdown", {"state": "verified"})
        except BaseException as exc:
            self.store.append(
                "vnpy_shutdown",
                {
                    "state": "pending",
                    "error": type(exc).__name__,
                    **(
                        {"unresolved": gap}
                        if isinstance(exc, TimeoutError) and gap
                        else {}
                    ),
                },
            )
            raise
        finally:
            self.release_resources()
