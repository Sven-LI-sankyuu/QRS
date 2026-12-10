"""纯策略的通用部署驱动；决策、激活、成交回调和检查点共用既有交易事件日志。"""

from datetime import timedelta
from decimal import Decimal

from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.definition.core import (
    PortfolioView,
    StrategyContext,
    TargetDecision,
    TargetWeightCore,
    core_state,
    restore_core,
)
from qrs.strategy.runtime.intent_translator import translate_targets_to_intents


class GenericStrategyRuntimeAdapter:
    """使用 BrokerDeploymentSession 唯一发送路径，重启恢复输入和未完成决策。"""

    def __init__(
        self, core, session, store, *, symbols, clock=None, execution_identity=None
    ):
        """恢复检查点，时钟必须和模拟账户共用。"""
        self._execution_identity = execution_identity
        self.core, self.session, self.store = core, session, store
        self.clock = clock or session.clock
        self.symbols = tuple(symbols)
        checkpoint = store.latest_payload("generic_checkpoint") or {}
        self.pending = checkpoint.get("pending")
        self.seen_fills = set(checkpoint.get("seen_fills", []))
        manifest = getattr(session, "manifest", None)
        declared = (
            manifest.observation.statement_start if manifest is not None else None
        )
        if declared is not None and declared < store.config.created_at:
            raise ValueError("流水读取起点不能早于账户期初")
        self.since = declared or store.config.created_at
        restore_core(core, checkpoint.get("state", {}))

    @property
    def execution_identity(self):
        """记录当前部署发布或冻结回放的身份。"""
        return (
            self._execution_identity
            if self._execution_identity is not None
            else self.session.execution_identity
        )

    def _checkpoint(self):
        """冻结核心状态及在途计划；订单身份由会话库独立保护。"""
        self.store.append(
            "generic_checkpoint",
            dict(
                state=core_state(self.core),
                pending=self.pending,
                seen_fills=sorted(self.seen_fills),
                at=self.clock.now().isoformat(),
            ),
        )

    def portfolio(self):
        """每次从券商事实重建真实组合，禁止按提交单估算现金。"""
        snapshot = self.session.broker.account_snapshot()
        positions = self.session.broker.positions()
        quantities, values = {}, {}
        for position in positions:
            symbol = position.symbol
            quote = self.session.broker.latest_quote(symbol)
            contract = self.session.broker.symbol_spec(symbol)
            rate = Decimal(1)
            if contract.currency != snapshot.currency:
                from qrs.brokers.contracts import BrokerCurrencyQuote

                conversion = BrokerCurrencyQuote.model_validate(
                    self.session.broker.currency_quote(
                        contract.currency, snapshot.currency
                    )
                )
                if (conversion.base, conversion.counter) != (
                    contract.currency,
                    snapshot.currency,
                ) or not 0 <= (
                    self.clock.now() - conversion.observed_at
                ).total_seconds() <= self.session.limits.max_quote_age_seconds:
                    raise ValueError("unverified_currency_conversion")
                rate = conversion.bid if position.quantity >= 0 else conversion.ask
            price = quote.bid if position.quantity >= 0 else quote.ask
            quantities[symbol] = quantities.get(symbol, Decimal(0)) + position.quantity
            values[symbol] = (
                values.get(symbol, Decimal(0))
                + position.quantity * price * contract.contract_size * rate
            )
        return PortfolioView(
            equity=snapshot.equity,
            cash=snapshot.cash,
            available_funds=snapshot.available_funds,
            currency=snapshot.currency,
            positions=tuple(positions),
            quantities=quantities,
            position_values=values,
        )

    def _fills(self):
        """成交回调由不可变流水去重，回调后的核心状态与水位一起冻结。"""
        entries = self.session.broker.fetch_statement_entries(
            self.since, self.clock.now() + timedelta(microseconds=1)
        )
        for entry in entries:
            if entry.entry_id in self.seen_fills:
                continue
            if entry.kind != "fill":
                self.seen_fills.add(entry.entry_id)
                self.store.append(
                    "generic_cash",
                    entry.model_dump(mode="json"),
                    f"cash:{entry.entry_id}",
                )
                self._checkpoint()
                continue
            if hasattr(self.core, "on_fill"):
                self.core.on_fill(entry)
            self.seen_fills.add(entry.entry_id)
            self.store.append(
                "generic_fill", entry.model_dump(mode="json"), f"fill:{entry.entry_id}"
            )
            self._checkpoint()

    def decide(
        self,
        *,
        features,
        input_version,
        available_at,
        decision_id,
        model_digests=(),
        decision_at=None,
    ):
        """先冻结全部输入和决策前状态，再计算目标；相同决策身份不会重复计算。"""
        if decision_at is not None and (
            decision_at.utcoffset() is None or decision_at > self.clock.now()
        ):
            raise ValueError("决策信号时间无效或尚未到达")
        existing = self.store.event(f"decision:{decision_id}")
        if existing:
            previous = StrategyContext.model_validate(existing.payload["context"])
            if (
                (decision_at is not None and previous.decision_at != decision_at)
                or previous.model_digests != tuple(model_digests)
                or previous.input_version != input_version
                or previous.features != features
                or previous.available_at != available_at
            ):
                raise ValueError("同一决策身份对应不同输入")
            return existing.payload
        if self.pending is not None:
            raise ValueError("前一决策尚未完成")
        quotes = {s: self.session.broker.latest_quote(s) for s in self.symbols}
        portfolio = self.portfolio()
        context = StrategyContext(
            decision_at=decision_at or self.clock.now(),
            available_at=available_at,
            input_version=input_version,
            portfolio=portfolio,
            quotes=quotes,
            features=features,
            model_digests=model_digests,
        )
        before = core_state(self.core)
        if hasattr(self.core, "on_preopen") and features.get("event_kind") == "preopen":
            self.core.on_preopen(context)
        target = (
            self.core.decide(context)
            if isinstance(self.core, TargetWeightCore)
            else self.core.on_bar(context)
        )
        if isinstance(target, TargetDecision):
            if target.timing.signal_at != context.decision_at or any(
                q.observed_at > target.timing.quote_visible_until
                for q in quotes.values()
            ):
                raise ValueError("目标与决策时间合同不符")
            pending = dict(
                decision_id=decision_id,
                target=target.model_dump(mode="json"),
                quantities=None,
                intents=None,
            )
        else:
            intents = [OrderIntent.model_validate(i) for i in target]
            if any(i.effective_at <= context.decision_at for i in intents):
                raise ValueError("Bar 信号不得同刻成交")
            pending = dict(
                decision_id=decision_id,
                target=None,
                quantities=None,
                intents=[i.model_dump(mode="json") for i in intents],
            )
        import hashlib
        import inspect

        module = inspect.getmodule(type(self.core))
        recipe = None
        if (
            module is not None
            and getattr(module, "__file__", None)
            and hasattr(self.core, "dump_config")
        ):
            from pathlib import Path

            recipe = dict(
                module=type(self.core).__module__,
                factory=type(self.core).__name__,
                source_sha256=hashlib.sha256(
                    Path(module.__file__).read_bytes()
                ).hexdigest(),
                parameters=self.core.dump_config(),
            )
        evidence = dict(
            core_recipe=recipe,
            context=context.model_dump(mode="json"),
            state_before=before,
            state_after=core_state(self.core),
            decision=pending,
            **self.execution_identity,
            at=self.clock.now().isoformat(),
        )
        self.pending = pending
        self.store.append_many(
            [
                ("generic_decision", evidence, f"decision:{decision_id}"),
                (
                    "generic_checkpoint",
                    dict(
                        state=core_state(self.core),
                        pending=pending,
                        seen_fills=sorted(self.seen_fills),
                        at=self.clock.now().isoformat(),
                    ),
                    None,
                ),
            ]
        )
        return evidence

    def cancel_pending(self, reason):
        """显式取消当前决策的剩余委托，保留原目标和全部已成交事实。"""
        if self.pending is None:
            return
        identities = set(self.pending.get("submitted", []))
        for order in self.session.broker.open_orders():
            if order.request.client_order_id in identities:
                self.session.cancel_order(order.order_id)
        self.store.append(
            "generic_cancel_decision",
            dict(
                decision_id=self.pending["decision_id"],
                reason=reason,
                at=self.clock.now().isoformat(),
            ),
        )
        self.pending = None
        self._checkpoint()

    def mark_untradable(self, symbol, reason):
        """新公司行动可知后冻结交易约束，原始决策证据保持不变。"""
        if self.pending is None:
            return
        if self.pending["target"]:
            target = TargetDecision.model_validate(self.pending["target"])
            target = target.model_copy(
                update={"untradable": tuple(sorted(set(target.untradable) | {symbol}))}
            )
            self.pending["target"] = target.model_dump(mode="json")
            if self.pending["quantities"] is not None:
                self.pending["quantities"][symbol] = str(
                    self.portfolio().quantities.get(symbol, Decimal(0))
                )
        else:
            self.pending["intents"] = [
                i for i in self.pending["intents"] if i["symbol"] != symbol
            ]
        self.store.append(
            "generic_constraint_update",
            dict(symbol=symbol, reason=reason, at=self.clock.now().isoformat()),
        )
        self._checkpoint()

    def expire_pending(self):
        """新行情撮合前撤销已过期本地意图，防止回放边界多成交一次。"""
        if self.pending is None:
            return
        target = (
            TargetDecision.model_validate(self.pending["target"])
            if self.pending["target"]
            else None
        )
        intents = [
            OrderIntent.model_validate(i) for i in (self.pending["intents"] or [])
        ]
        if target:
            if self.clock.now() >= target.timing.expires_at:
                self.cancel_pending("expired")
            return
        expired = {
            i.client_order_id for i in intents if self.clock.now() >= i.expires_at
        }
        if not expired:
            return
        for order in self.session.broker.open_orders():
            if order.request.client_order_id in expired:
                self.session.cancel_order(order.order_id)
        self.pending["intents"] = [
            i.model_dump(mode="json")
            for i in intents
            if i.client_order_id not in expired
        ]
        if not self.pending["intents"]:
            self.pending = None
        self._checkpoint()

    def record_execution(self):
        """保存真实可见行情及账户水位，供区间归因按同一价格路径重放。"""
        self._fills()
        self.store.append(
            "generic_execution",
            dict(
                at=self.clock.now().isoformat(),
                portfolio=self.portfolio().model_dump(mode="json"),
                quotes={
                    s: self.session.broker.latest_quote(s).model_dump(mode="json")
                    for s in self.symbols
                },
                specs={
                    s: self.session.broker.symbol_spec(s).model_dump(mode="json")
                    for s in self.symbols
                },
                **self.execution_identity,
            ),
        )

    def activate(self):
        """记录激活后的真实执行水位，任何失败继续向外抛出。"""
        result = self._activate()
        self.record_execution()
        return result

    def _activate(self):
        """激活到期目标；减仓部分成交时继续等待，资金释放后才推进开仓。"""
        self._fills()
        if self.pending is None:
            return []
        broker = self.session.broker
        target = (
            TargetDecision.model_validate(self.pending["target"])
            if self.pending["target"]
            else None
        )
        intents = [
            OrderIntent.model_validate(i) for i in (self.pending["intents"] or [])
        ]
        expiry = (
            target.timing.expires_at
            if target
            else max((i.expires_at for i in intents), default=self.clock.now())
        )
        if self.clock.now() >= expiry:
            for order in broker.open_orders():
                if order.request.client_order_id in self.pending.get("submitted", []):
                    self.session.cancel_order(order.order_id)
            self.pending = None
            self._checkpoint()
            return []
        effective = (
            target.timing.effective_at
            if target
            else min(i.effective_at for i in intents)
        )
        if self.clock.now() < effective:
            return []
        submitted = set(self.pending.get("submitted", []))
        if any(o.request.client_order_id in submitted for o in broker.open_orders()):
            return []
        if target:
            quotes = {s: broker.latest_quote(s) for s in self.symbols}
            specs = {s: broker.symbol_spec(s) for s in self.symbols}
            rates = {
                s: spec.initial_margin_rate or Decimal(1) for s, spec in specs.items()
            }
            plan = translate_targets_to_intents(
                target,
                self.portfolio(),
                quotes,
                specs,
                decision_id=self.pending["decision_id"],
                target_quantities=None
                if self.pending["quantities"] is None
                else {s: Decimal(q) for s, q in self.pending["quantities"].items()},
                margin_rates=rates,
                fee_bps=broker.current_commission_bps()
                if hasattr(broker, "current_commission_bps")
                else Decimal(0),
            )
            self.pending["quantities"] = {
                s: str(q) for s, q in plan.target_quantities.items()
            }
            intents = list(plan.intents)
            self.store.append(
                "generic_translation",
                dict(
                    decision_id=self.pending["decision_id"],
                    plan=plan.model_dump(mode="json"),
                    at=self.clock.now().isoformat(),
                ),
            )
        results = []
        if target is None:
            confirmed = set(self.pending.get("confirmed", []))
            intents = [
                i
                for i in intents
                if i.client_order_id not in confirmed
                and i.effective_at <= self.clock.now() < i.expires_at
            ]
        for intent in intents:
            # 提交身份先入检查点；会话库遇未知发送结果会锁定并要求权威对账。
            self.pending.setdefault("submitted", []).append(intent.client_order_id)
            self._checkpoint()
            try:
                result = self.session.submit_order(
                    intent.to_broker_request(self.clock.now())
                )
            except (ValueError, PermissionError) as error:
                self.store.append(
                    "generic_risk",
                    dict(
                        intent=intent.model_dump(mode="json"),
                        accepted=False,
                        reason=str(error),
                        at=self.clock.now().isoformat(),
                    ),
                )
                raise
            self.store.append(
                "generic_risk",
                dict(
                    intent=intent.model_dump(mode="json"),
                    accepted=True,
                    result=result.model_dump(mode="json"),
                    at=self.clock.now().isoformat(),
                ),
            )
            if result.state == "rejected":
                raise ValueError(f"broker_order_rejected:{result.broker_status}")
            self.pending.setdefault("confirmed", []).append(intent.client_order_id)
            results.append(result)
        self._fills()
        if target and not intents:
            self.pending = None
        elif target is None:
            remaining = [OrderIntent.model_validate(i) for i in self.pending["intents"]]
            confirmed = set(self.pending.get("confirmed", []))
            if all(i.client_order_id in confirmed for i in remaining) and not any(
                o.request.client_order_id in set(self.pending.get("submitted", []))
                for o in broker.open_orders()
            ):
                self.pending = None
        self._checkpoint()
        return results

    def observe(self, *, publish=True):
        """直接进入已有账户对账与网页投影，不建立第二份展示账本。"""
        return self.session.observe(
            statement_start=self.since,
            statement_end=self.clock.now() + timedelta(microseconds=1),
            publish=publish,
        )
