"""装配一个冻结的原生组合模板。引擎管理回调和活动委托，账户会话管理发送与核对。"""

import time
from collections import defaultdict
from concurrent.futures import Future
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from threading import current_thread

from vnpy.event import Event, EventEngine
from vnpy.trader.constant import Interval
from vnpy.trader.engine import MainEngine
from vnpy.trader.object import BarData, OrderData, TradeData
from vnpy.trader.utility import TRADER_DIR
from vnpy_portfoliostrategy.engine import StrategyEngine

from qrs.brokers.accounts.portfolio import account_portfolio
from qrs.brokers.accounts.read_timing import measure_read
from qrs.brokers.contracts import (
    AccountSnapshotChanged,
    BrokerOrderStatus,
    QuoteUnavailable,
)
from qrs.brokers.orders.working import WorkingInstructions, account_read_pending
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
            result = func() if params is None else func(params)
            if isinstance(params, (TradeData, OrderData)) and params.extra is not None:
                params.extra["consumed"] = True
            return result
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
        if (
            getattr(self, "settling", False)
            or getattr(self, "delivering_fills", False)
            or getattr(self, "committing_input", False)
        ):
            self.staged.append(
                (
                    "decision_record",
                    record.model_dump(mode="json"),
                    "decision:" + record.decision_id,
                )
            )
            return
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
        if getattr(self, "settling", False) and actions:
            raise ValueError("结算回调禁止生成指令")
        if (
            actions
            and not gateway.session.manifest.execution_policy.allow_order_submission
        ):
            strategy.rule.on_preview(actions)
            self.staged.append(
                (
                    "signal_preview",
                    dict(
                        decision_id=strategy.current_decision_id,
                        actions=[a.model_dump(mode="json") for a in actions],
                    ),
                    None,
                )
            )
            return
        for intent in self.working.add(actions):
            record = dict(
                client_id=intent.client_order_id,
                decision_id=getattr(strategy, "current_decision_id", None),
                at=gateway.session.clock.now().isoformat(),
                action=intent.model_dump(mode="json"),
            )
            event = ("vnpy_action", record, "action:" + intent.client_order_id)
            if getattr(gateway.session, "uses_account_service", False):
                # 账户端须在撤保护前查到本次动作及其后续退出。
                self.decision_store.append(*event)
            else:
                self.staged.append(event)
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
        execution_method = caps.require_portfolio(cls)
        if not callable(getattr(session.broker, "order_status", None)):
            raise ValueError("原生部署要求权威委托终态和逐笔成交查询")
        self.market_inputs = None
        self.restriction = None
        self.session, self.store = session, store
        self.protection_state = store.latest_payload("protection_state")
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
            self.engine.contract_specs = self.gateway.specs
            self.engine.execution_method = execution_method
            self.engine.decision_store = store
            self.engine.staged = []
            self.engine.decision_calendar = self.instance.calendar
            self.engine.decision_timezone = self.instance.timezone
            # 先恢复订单管理器缓存，随后才注册策略回调，避免再次投递旧终态。
            checkpoint = store.latest_event("vnpy_checkpoint")
            old = checkpoint.payload if checkpoint else {}
            if ref := old.get("input_reference"):
                original = store.event(ref["event_id"])
                if (
                    not original
                    or original.kind
                    not in {"strategy_input", "inherited_strategy_input"}
                    or original.digest != ref["digest"]
                    or original.sequence >= checkpoint.sequence
                    or original.payload["input_version"] != ref["version"]
                ):
                    raise ValueError("检查点引用的冻结输入不一致")
                self.input_reference = ref
                self.frozen_input = original.payload["features"]["inputs"]
                old["variables"]["rule_state"]["inputs"] = self.frozen_input
            self.gateway.restore(
                old.get("tickets", {}),
                progress=old.get("fill_progress"),
                seen=old.get("fills", ()),
                unreported=old.get("unreported", ()),
            )
            if (
                checkpoint
                and self.stopping
                and getattr(session, "shutdown_only", False)
                and "unreported" not in old
                and session.manifest.environment == "paper"
                and session.manifest.broker.kind == "ibkr"
            ):
                self.gateway.reconcile_unreported_cancel(checkpoint)
            self.engine.working = WorkingInstructions(old.get("instructions", {}))
            known = self.engine.working.done.keys() | {
                r.request.client_order_id for r in self.gateway.tickets.values()
            }
            for event in store.iter_kind_events({"vnpy_submission"}):
                client = event.payload["client_id"]
                if client in known or client in self.engine.working.retired:
                    continue
                receipt = session.recorded_submission(client)
                if receipt:
                    if receipt.request.replaces_order_id and receipt.state in {
                        "rejected",
                        "canceled",
                    }:
                        self.engine.working.retired.add(client)
                        continue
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
            if self.gateway.spot and (
                self.instance.currency,
                self.instance.calendar,
                self.instance.timezone,
            ) != ("USDT", "24/7", "UTC"):
                raise ValueError("现货部署必须冻结 USDT、24/7 与 UTC")
            contracts = getattr(session, "contract_symbols", session.manifest.symbols)
            self.symbols = [s + self.suffix for s in contracts]
            extended = (
                old
                and hasattr(session, "contract_symbols")
                and callable(getattr(implementation, "session_instruments", None))
                and old["symbols"] == self.symbols[: len(old["symbols"])]
            )
            if old and (
                (old["symbols"] != self.symbols and not extended)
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
            self.fees = set(old.get("fees", ()))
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
                        {"strategy_input", "inherited_strategy_input"},
                        through_sequence=checkpoint.sequence,
                    )
                )
            store.append(
                "vnpy_shutdown", {"state": "pending" if self.stopping else "running"}
            )
            self.last_bar = old.get("last_bar")
            self.refresh()
            if not self.stopping:
                self.events.call(self.engine.start_strategy, self.name)
        except BaseException:
            self.main.close()
            raise

    def drain_protection(self):
        """在完整观察之前投递已核实成交。只有声明保护能力且原策略产生的止损能先行。"""
        read = getattr(type(self.session.broker), "confirmed_executions", None)
        if not read or "stop" not in getattr(self.strategy, "required_order_types", ()):
            return
        begin = time.monotonic_ns()
        entries = read(self.session.broker, self.gateway.tickets, self.seen)
        if not entries:
            working = self.engine.working
            if any(
                key not in working.done
                and key not in working.retired
                and item.persistent_protection
                and item.action != "cancel"
                and item.effective_at <= self.session.clock.now()
                for key, item in working.intents.items()
            ):
                self.advance(stopping=self.stopping, protection_only=True)
            return
        persisted = time.monotonic_ns()
        self.engine.delivering_fills = isinstance(
            self.strategy, SignalPortfolio
        ) and not getattr(self.session, "uses_account_service", False)
        try:
            delivered = self.gateway.deliver(
                entries, self.seen, self.session.clock.now(), complete=False
            )
            self.events.call(lambda: None)
        finally:
            self.engine.delivering_fills = False
        if delivered:
            self._stage_execution(
                delivered, begin, persisted, time.monotonic_ns(), source="confirmed"
            )
        self.checkpoint()
        self.advance(stopping=self.stopping, protection_only=True, just_committed=True)

    def _stage_execution(self, entries, begin, persisted, consumed, *, source):
        """仅登记本轮首次交付的逐笔。普通刷新和保护优先路径共用同一份证据。"""
        if "stop" not in getattr(self.strategy, "required_order_types", ()):
            return
        self.engine.staged.append(
            (
                "execution_protection",
                dict(
                    source=source,
                    fills=[i.entry_id for i in entries],
                    execution_times=(
                        self.session.broker.execution_times(entries)
                        if callable(
                            getattr(type(self.session.broker), "execution_times", None)
                        )
                        else {}
                    ),
                    started_ns=begin,
                    persisted_ns=persisted,
                    consumed_ns=consumed,
                    coverage=self.protection_coverage(),
                ),
                None,
            )
        )

    def _read_current(self, read):
        """只重试明确失效的读取。重读间处理逐笔保护和行情，绝不重放策略决策。"""
        from qrs.brokers.adapters.ibkr.execution_history import ExecutionCoverageGap

        deadline = time.monotonic() + 8
        for attempt in range(4):
            started = self.session.clock.now()
            try:
                return read()
            except (AccountSnapshotChanged, ExecutionCoverageGap) as error:
                if isinstance(error, ExecutionCoverageGap):
                    manifest = self.session.manifest
                    if (
                        manifest.broker.kind != "ibkr"
                        or manifest.environment != "paper"
                        or not manifest.execution_policy.cycle_sessions
                        or self.session.broker.native.day_start(started)
                        >= self.session.broker.native.day_start(
                            self.session.clock.now()
                        )
                    ):
                        raise
                self.store.append(
                    "account_snapshot_invalidated",
                    dict(
                        attempt=attempt + 1,
                        reason=str(error),
                        at=self.session.clock.now().isoformat(),
                        coverage=self.protection_coverage(),
                    ),
                )
                if not self.stopping and (
                    self.session.kill_switch.status().state == "halted"
                    or not self.session.registry.permits_submission(
                        self.session.manifest.deployment_id, self.session.clock.now()
                    )
                ):
                    raise PermissionError("核验期间出现新的停单") from error
                self.drain_protection()
                if self.market_inputs is not None:
                    self.market_inputs.receive_pending(self.session.clock.now())
                if attempt == 3 or time.monotonic() >= deadline:
                    raise

    def refresh(self, *, decision_batch=None):
        """等待券商实际状态进入原生缓存后再接受下一根行情。"""
        self.drain_protection()
        if decision_batch is None:
            return self._read_current(lambda: self._refresh_batch(None))
        return self._refresh_batch(decision_batch)

    def _execution_start(self):
        """原生窗口换日先核对前场账户回执。单笔消费进度、费用和日内预算各自保留。"""
        from zoneinfo import ZoneInfo

        session = self.session
        manifest = session.manifest
        start = manifest.observation.statement_start or self.store.config.created_at
        days = manifest.execution_policy.cycle_sessions
        if (
            not days
            or manifest.broker.kind != "ibkr"
            or manifest.environment != "paper"
        ):
            return start
        local = session.clock.now().astimezone(ZoneInfo("America/New_York"))
        boundary = local.replace(hour=0, minute=0, second=0, microsecond=0)
        if local.date().isoformat() <= days[0] or start >= boundary:
            return start
        if getattr(self, "_verified_window", None) == boundary:
            return boundary
        if (
            start != datetime.fromisoformat(days[0]).replace(tzinfo=local.tzinfo)
            or session.broker.native.day_start(local) != boundary
        ):
            raise PermissionError("跨日原生成交账本起点与授权日历不符")
        previous = max(d for d in days if d < local.date().isoformat())
        source, cycle = self.store, session.session_grant["cycle"]
        if cycle.get("repair", {}).get("closed_session") == previous:
            from qrs.deployment.controls.cycle_repair import settled_source

            source, cycle = settled_source(
                self.store, session.session_grant, self.strategy.rule
            )
        auth = source.event("session:" + previous)
        proof = source.event("ledger:" + previous)
        if (
            not auth
            or not proof
            or proof.kind != "session_reconciled"
            or auth.kind != "session_authorization"
            or auth.payload["terms"]["session"] != previous
            or auth.payload["cycle"] != cycle
            or proof.payload["authorization"] != auth.digest
            or proof.payload["session"] != previous
            or not auth.sequence < proof.sequence
            or not datetime.fromisoformat(auth.payload["terms"]["closed"])
            <= datetime.fromisoformat(proof.payload["at"])
            < boundary
            or not set(proof.payload["fills"]) <= self.seen
            or self.gateway.progress.keys() != self.seen
        ):
            raise PermissionError("原生成交跨日缺少前场核账、授权或逐笔消费进度")
        closed = source.event("settled:" + previous)
        if closed:
            receipt = source.event("settlement-input:" + previous)
            if (
                not receipt
                or closed.payload["receipt"] != receipt.digest
                or closed.payload["authorization"] != auth.digest
                or not receipt.sequence < closed.sequence
                or proof.sequence >= closed.sequence
            ):
                raise PermissionError("前场结算与原始收盘或核账凭证不符")
        # 未结算时仍允许核实当前成交。接续入口另据 settled 限制无法证明的决策。
        self.verify_carry()
        self._verified_window = boundary
        return boundary

    def _refresh_batch(self, decision_batch):
        """一次已核对的组合及订单更新，成功投递后才提交消费水位。"""
        with measure_read("native_portfolio"):
            self.gateway.refresh_portfolio(decision_batch=decision_batch)
        with measure_read("execution_reconcile"):
            since = self._execution_start()
            fees = self.gateway.refresh(
                since,
                self.seen,
                decision_batch=decision_batch,
                on_fills=self._stage_execution,
            )
            if getattr(self, "_verified_window", None) is not None:
                fees.extend(self.session.broker.prior_fees(self.seen, self.fees, since))
        self.events.call(lambda: None)
        for fee in fees:
            if fee.entry_id not in self.fees and callable(
                getattr(self.strategy.rule, "on_fee", None)
            ):
                self.events.call(self._record_fee, fee)

    def _record_fee(self, fee):
        """独立费用只跟随完整回读，增量保护路径照常优先处理。"""
        self.strategy.rule.on_fee(fee, at=self.session.clock.now())
        self.fees.add(fee.entry_id)
        self.engine.staged.append(
            ("strategy_fee", fee.model_dump(mode="json"), "fee:" + fee.entry_id)
        )

    def _idle_batch(self):
        """空仓或已确认保护的组合，可共享同代全量证据，普通挂单和待发动作仍独立核对。"""
        protected = callable(
            getattr(type(self.session.broker), "confirmed_order_batch", None)
        ) and all(
            v.request.order_type == "stop"
            and v.request.reduce_only
            and v.broker_status in {"PreSubmitted", "Submitted"}
            for v in self.gateway.tickets.values()
            if v.state in {"open", "partially_filled"}
        )
        if not protected and any(
            v.state in {"open", "partially_filled"}
            for v in self.gateway.tickets.values()
        ):
            return None
        work = self.engine.working
        if any(k not in work.done and k not in work.retired for k in work.intents) or (
            not protected and any(self.strategy.pos_data.values())
        ):
            return None
        return self.session.idle_decision_batch(self._execution_start())

    def observe_carry(self):
        """盘后保留唯一发送者。无动作时复用同代账户、原票和逐笔，失效后仅重读事实。"""
        if not self.stopping or self.market_inputs is not None:
            raise PermissionError("交易循环未交回控制，不能启动隔夜核对")

        def observe():
            """保护动作会改变账户，发生后必须用新回执独立核对。"""
            self.drain_protection()
            shared = self._idle_batch()
            self.refresh(decision_batch=shared)
            prior = self.engine.working.snapshot()
            self.advance(stopping=True)
            if shared and prior == self.engine.working.snapshot():
                self.verify_carry(batch=shared[0])
                if self.session.record_ordinary(shared[0]) is None:
                    raise AccountSnapshotChanged("隔夜核对完成前整户证据已变化")
            else:
                self.verify_carry()
                self.session.observe()

        self._read_current(observe)
        self.checkpoint(only_changes=True)

    def _renew_unsent(self):
        """首次止损未越过发送边界才可按同一缺口重核。原请求和新请求随检查点同时提交。"""
        from datetime import timedelta

        session = self.session
        policy = session.manifest.execution_policy
        work = self.engine.working
        if not policy.protection_recheck_seconds:
            return False
        for key, intent in list(work.intents.items()):
            now = session.clock.now()
            if (
                key in work.retired
                or key in work.done
                or not intent.persistent_protection
                or now < intent.expires_at
                or intent.action != "submit"
                or intent.side != "sell"
                or intent.after_client_order_ids
                or intent.condition
                or intent.arca_session
            ):
                continue
            state = (self.protection_state or {}).get("active", {}).get(intent.symbol)
            if (
                not state
                or Decimal(state["missing"]) != intent.quantity
                or state["pending"] != [key]
            ):
                raise PermissionError("未发止损与持久缺口不匹配")
            terms = session.session_grant["terms"]
            deadline = min(
                datetime.fromisoformat(state["since"])
                + timedelta(seconds=policy.protection_recheck_seconds),
                datetime.fromisoformat(terms["closed"]),
                policy.protection_expires_at,
            )
            if (
                self.store.event("renewal:" + key)
                or now >= deadline
                or session.submission_phase(key) != "not_submitted"
                or not datetime.fromisoformat(terms["opened"]) <= now
                or Decimal(state["possible_sales"] or "NaN") != 0
            ):
                raise PermissionError("保护期限或唯一无在途证据不足")
            if session.broker.account_snapshot_pending():
                return True
            session.require_known_outcomes()
            new = self.events.call(
                self.strategy.rule.renew_unsent_stop, intent, now, deadline
            )
            if (
                new.client_order_id in work.intents
                or new.expires_at > deadline
                or new.effective_at < now
                or new.model_copy(
                    update=dict(
                        client_order_id=key,
                        expires_at=intent.expires_at,
                        effective_at=intent.effective_at,
                    )
                )
                != intent
            ):
                raise ValueError("过期重核改变了原保护条款")
            work.retired.add(key)
            self.engine.stage_actions(self.strategy, [new])
            self.engine.staged.append(
                (
                    "vnpy_protection_renewal",
                    dict(
                        original=key,
                        client_id=new.client_order_id,
                        since=state["since"],
                        deadline=deadline.isoformat(),
                    ),
                    "renewal:" + new.client_order_id,
                )
            )
            self.checkpoint()
        return False

    def _protection_retry_at(self, gap):
        """同一未发动作收到更新双边可提前复核，账户冲突仍按原退避时间等待。"""
        retry = datetime.fromisoformat(gap["retry_at"])
        if not gap.get("quote_wait_since") or gap["retry_client"] not in gap["pending"]:
            return retry
        ready = getattr(self.session.broker, "protection_quote_ready", None)
        if callable(ready):
            now = self.session.clock.now()
            since = datetime.fromisoformat(gap["quote_wait_since"])
            if now < retry and ready(
                gap["symbol"], since, now, self.session.limits.max_quote_age_seconds
            ):
                return since
        return retry

    def next_protection_check(self):
        """缺口的复核沿用原事件循环，等待行情时也能按期醒来。"""
        gaps = (self.protection_state or {}).get("active", {})
        return min(
            (self._protection_retry_at(g) for g in gaps.values() if g.get("retry_at")),
            default=None,
        )

    def _submission_error(self, request, error):
        """只对已证未发且仍有时限的保护安排复核，其他失败原样上报。"""
        from .protection import defer_unwritten

        if not defer_unwritten(self.session, request, error, self.protection_state):
            self.gateway.record_failure(request, error)
            return False
        self.checkpoint()
        if not isinstance(error, AccountSnapshotChanged):
            refresh = getattr(self.session.broker, "prioritize_protection_quote", None)
            if callable(refresh):
                refresh(request.symbol, self.session.limits.max_quote_age_seconds)
        return True

    def advance(self, *, stopping=False, protection_only=False, just_committed=False):
        """给已生效动作绑定原生回报路由，并以权威流水驱动后继保护。"""
        if (
            not stopping
            and not protection_only
            and self.engine.working.expire(self.session, self.gateway.tickets)
        ):
            self.refresh()
        while True:
            if stopping:
                self._retire_pending()
            if not (
                just_committed
                and protection_only
                and not stopping
                and not self.engine.staged
            ) and any(
                k not in self.engine.working.done
                and k not in self.engine.working.retired
                for k in self.engine.working.intents
            ):
                self.checkpoint()
            just_committed = False
            if self._renew_unsent():
                return
            waiting = set()
            restricted = protection_only
            block_increases = False
            seconds = self.session.manifest.execution_policy.protection_recheck_seconds
            if seconds:
                gaps = (self.protection_state or {}).get("active", {})
                self.session.protection_rechecks = set()
                for symbol, gap in gaps.items():
                    if Decimal(gap["missing"]) > 0:
                        block_increases = True
                    if not gap.get("attempts") or not gap["pending"]:
                        continue
                    now = self.session.clock.now()
                    age = (now - datetime.fromisoformat(gap["since"])).total_seconds()
                    if not 0 <= age < seconds:
                        raise PermissionError("保护复核超出原缺口时限")
                    restricted = True
                    self.session.protection_rechecks.update(gap["pending"])
                    if gap.get("retry_at") and now < self._protection_retry_at(gap):
                        waiting.add(symbol)
                self.session.protection_renewals = {
                    key
                    for key in self.engine.working.intents
                    if key not in self.engine.working.done
                    and key not in self.engine.working.retired
                    and self.store.event("renewal:" + key)
                }
            completed = set(self.engine.working.done)
            results = self.engine.working.advance(
                self.session,
                self.gateway.tickets,
                self.gateway.symbols,
                stopping=stopping,
                protection_only=restricted,
                waiting_symbols=waiting,
                block_increases=block_increases,
                consumed=self.gateway.filled,
                before_submit=self.gateway.record_submission,
                on_error=self._submission_error,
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
            if protection_only:
                self.checkpoint()
            else:
                self.refresh()

    def _retire_pending(self):
        """把未发送动作的本地结束反馈给规则，释放预留并保留真实保护需求。"""
        working = self.engine.working
        previous = working.retired.copy()
        for key in working.intents.keys() - working.done.keys() - previous:
            if self.store.event("vnpy-send:" + key) and self.session.submission_phase(
                key
            ) not in {"not_submitted", "retired_before_send"}:
                raise PermissionError("提交已登记且结果未交付，禁止按未发送退休")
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
            working.retired.discard(key)
            order = self.gateway.order_data(receipt)
            self.engine.orderid_strategy_map[order.vt_orderid] = self.strategy
            self.gateway.on_order(order)
            self.gateway.reported[receipt.order_id] = receipt
        self.events.call(lambda: None)
        return protection

    def process(self, event, *, source=None):
        """将同一时点的已知完整行情交给模板，关闭单根行情的发送身份后核对成交。"""
        if self.stopping or self.closed:
            raise PermissionError("原生会话已停止接收策略输入")
        self.drain_protection()
        shared = (
            self._read_current(self._idle_batch)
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

        def refresh_current():
            """已变化的整批必须全部丢弃，同轮回报映射不能跨代沿用。"""
            nonlocal shared
            try:
                self.refresh(decision_batch=shared)
            except AccountSnapshotChanged:
                shared = None
                raise

        self._read_current(refresh_current)
        prior = self.engine.working.snapshot()
        self.advance()
        if shared and prior != self.engine.working.snapshot():
            shared = None
        self.strategy.current_decision_id = None
        decision = event.decision
        if decision and hasattr(self.strategy, "on_market_input"):
            rule = self.strategy.rule
            features = decision.features
            with measure_read("decision_portfolio"):

                def read_portfolio():
                    """组合变动后单独核实，不复用旧快照。"""
                    nonlocal shared
                    try:
                        return account_portfolio(
                            self.session, decision_batch=shared[0] if shared else None
                        )
                    except AccountSnapshotChanged:
                        shared = None
                        raise

                portfolio = self._read_current(read_portfolio)
            waiting = []
            if self.market_inputs is not None:
                at, quotes, features = self.market_inputs.decision_snapshot(
                    features, self.session.clock
                )
                if set(rule.quote_symbols(features)) != set(quotes):
                    raise ValueError("决策报价身份与规则不符")
            else:
                symbols = tuple(rule.quote_symbols(features))
                if not set(symbols) <= self.gateway.symbols:
                    raise ValueError("规则选取了发布范围外的标的")
                quotes = {}
                batch = getattr(type(self.session.broker), "decision_quotes", None)
                if callable(batch):
                    quotes = batch(self.session.broker, symbols)
                    if not set(quotes) <= set(symbols) or any(
                        q.symbol != key for key, q in quotes.items()
                    ):
                        raise ValueError("批量报价与请求身份不符")
                for symbol in symbols:
                    if callable(batch):
                        if symbol not in quotes:
                            waiting.append(dict(symbol=symbol, reason="双边报价缺失"))
                        continue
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
            self.engine.committing_input = source is not None
            try:
                with measure_read("strategy_callback"):
                    self.events.call(self.strategy.on_market_input, context)
            finally:
                self.engine.committing_input = False
            if source is not None:
                # 决策、动作和消费位置一同提交，后续更新水位不再调用策略。
                self._consumed_input = dict(
                    event_id=event.event_id,
                    source=source.digest,
                    context=original.digest,
                    session=self.session.session_grant["terms"]["session"],
                    state=self.market_inputs.dump_state(),
                )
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
            if self.gateway.spot:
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
                interval = Interval(
                    getattr(self.strategy, "bar_interval", Interval.DAILY.value)
                )
                if self.gateway.spot:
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

                def read_portfolio():
                    """组合变动后单独核实，不复用旧快照。"""
                    nonlocal shared
                    try:
                        return account_portfolio(
                            self.session, decision_batch=shared[0] if shared else None
                        )
                    except AccountSnapshotChanged:
                        shared = None
                        raise

                portfolio = self._read_current(read_portfolio)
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
        self.checkpoint(
            only_changes=not decision and self.market_inputs is not None,
            account_source=source if not decision else None,
        )
        if shared is not None and event.event_id.startswith("account-ordinary-"):
            return shared[0]
        if (
            shared is not None
            and source is not None
            and not decision
            and not event.quotes
            and event.event_id.startswith("poll-")
            and not self.observation_due
            and not self.protection_coverage()
            and not any(
                ticket.state in {"open", "partially_filled"}
                for ticket in self.gateway.tickets.values()
            )
        ):
            return shared[0]
        return None

    def checkpoint(self, *, only_changes=False, account_source=None):
        """原子保存已消费成交、原票及策略状态。无变更巡查仍独立保存账户核对结果。"""
        started = time.monotonic_ns()
        variables = self.strategy.get_variables()
        for key in ("inited", "trading"):
            variables.pop(key)
        if self.input_reference:
            state = variables["rule_state"].copy()
            if state.pop("inputs") is not self.frozen_input:
                raise ValueError("冻结日包已被替换，禁止沿用旧引用")
            variables["rule_state"] = state
        payload = (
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
                "unreported": self.gateway.unreported(),
                "fills": sorted(self.seen),
                "fill_progress": self.gateway.progress.copy(),
                "fees": sorted(self.fees),
            },
            None,
        )
        from .protection import progress

        coverage = self.protection_coverage()
        unknown = getattr(self.session, "unknown_submissions", None)
        pending = (
            unknown()
            if callable(unknown) and any(not p["confirmed"] for p in coverage)
            else ()
        )
        update = progress(
            self.protection_state,
            coverage,
            self.gateway.tickets,
            self.engine.working,
            self.session.clock.now(),
            pending,
        )
        records = [*self.engine.staged]
        for kind, body, _ in records:
            if kind == "execution_protection":
                body["checkpoint_started_ns"] = started
        progress_row = getattr(self, "_consumed_input", None)
        fingerprint = None
        if only_changes:
            import hashlib
            import json

            fingerprint = hashlib.sha256(
                json.dumps(payload[1], ensure_ascii=False, allow_nan=False).encode()
            ).digest()
            if not (records or update or progress_row) and fingerprint == getattr(
                self, "_last_idle", None
            ):
                return
        if account_source:
            progress_row = dict(
                event_id=account_source.payload["event_id"],
                source=account_source.digest,
                context=None,
                session=self.session.session_grant["terms"]["session"],
                state=self.market_inputs.dump_state(),
            )
        if progress_row:
            key = progress_row["event_id"]
            records.append(("market_input_state", progress_row, "consumed:" + key))
            payload = (payload[0], payload[1], "committed:" + key)
        records.append(payload)
        if update:
            records.append(("protection_state", update, None))
        self.store.append_many(records)
        self._consumed_input = None
        self._last_idle = fingerprint
        if update:
            self.protection_state = update
        self.engine.staged.clear()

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
                or receipt.broker_status
                in {"submitted", "PendingSubmit", "PendingCancel", "ApiPending"}
                or (
                    self.session.broker.adapter_id == "ibkr"
                    and receipt.broker_status not in {"Submitted", "PreSubmitted"}
                )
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

    def _protection_gap(self, positions=None):
        """正式停机还须独立核实账户持仓，并确认所有普通订单终结。"""
        for receipt in self.gateway.tickets.values():
            request = receipt.request
            if receipt.state in {"open", "partially_filled"} and not (
                request.reduce_only and request.order_type == "stop"
            ):
                return "普通挂单尚未取得终态"
        if positions is None:
            positions = {p.symbol: p.quantity for p in self.session.broker.positions()}
        for row in self.protection_coverage():
            owned = Decimal(row["owned"])
            account = positions.get(row["symbol"], Decimal(0))
            if not row["confirmed"] or (
                owned and (account * owned <= 0 or abs(account) < abs(owned))
            ):
                return "成交、减仓保护数量与归属仓位或账户仓位不符"
        return None

    def verify_carry(self, *, batch=None):
        """隔离账户按原票核实全部长期保护。外部订单、额外底仓或已失效保护均须独立核对。"""
        self.session.require_known_outcomes()
        broker = self.session.broker
        positions = [
            v for v in (batch[1] if batch else broker.positions()) if v.quantity
        ]
        observed = {p.symbol: p.quantity for p in positions}
        if len(observed) != len(positions):
            raise PermissionError("隔夜持仓标的重复，无法核实归属")
        gap = self._protection_gap(observed)
        if gap:
            raise PermissionError(gap)
        owned = {
            symbol.removesuffix(self.suffix): Decimal(str(quantity))
            for symbol, quantity in self.strategy.pos_data.items()
            if quantity
        }
        tickets = {
            k: v
            for k, v in self.gateway.tickets.items()
            if v.state in {"open", "partially_filled"}
        }
        raw = list(batch[2] if batch else broker.open_orders())
        actual = {r.order_id: r for r in raw}
        if len(actual) != len(raw) or actual.keys() != tickets.keys():
            raise PermissionError("账户存在重复、未知或缺失的原票")
        if self.session.broker.adapter_id == "ibkr":
            if self.gateway.progress.keys() != self.seen or any(
                self.gateway.filled.get(key, 0) != ticket.filled_quantity
                for key, ticket in self.gateway.tickets.items()
            ):
                raise PermissionError("隔夜原票累计与实际消费的逐笔数量不符")
            for key, row in tickets.items():
                expected = row.request
                current = actual[key]
                if (
                    current.request.client_order_id
                    != (expected.original_client_id or expected.client_order_id)
                    or current.filled_quantity != row.filled_quantity
                    or current.state != row.state
                    or current.broker_status not in {"PreSubmitted", "Submitted"}
                    or any(
                        getattr(expected, f) != getattr(current.request, f)
                        for f in (
                            "symbol",
                            "side",
                            "order_type",
                            "time_in_force",
                            "quantity",
                            "stop_price",
                            "limit_price",
                        )
                    )
                ):
                    raise PermissionError("隔夜原票条款、归属或剩余数量不符")
                confirmed = (
                    broker.confirmed_order_batch(batch, key, expected)
                    if batch
                    else None
                )
                actual[key] = confirmed or self.session.order_status(key, expected)
        if (
            owned != observed
            or tickets != actual
            or any(not r.request.persistent_protection for r in tickets.values())
        ):
            raise PermissionError("隔夜持仓或原保护与独立账户回读不符")

    def receive_settlement(self, event, inputs, received):
        """先保存实际到达的原始事件。收盘后不再把附带的旧报价送去撮合。"""
        terms = self.session.session_grant["terms"]
        day = terms["session"]
        key = "settlement-input:" + day
        payload = event.model_dump(mode="json")
        prior = self.store.event(key)
        if prior:
            if prior.payload["event"]["decision"] != payload["decision"]:
                raise ValueError("同一交易日结算事实冲突")
            return
        self.store.append(
            "session_receipt",
            dict(
                session=day,
                event=payload,
                inputs=inputs,
                received_at=received.isoformat(),
            ),
            key,
        )

    def _settle(self):
        """核实实际持仓后，只读计算。结算、回调及规则状态在同一个事务提交。"""
        terms = self.session.session_grant["terms"]
        day = terms["session"]
        status = dict(
            session=day,
            protection=self.protection_coverage(),
            at=self.session.clock.now().isoformat(),
        )
        if (
            self.session.manifest.execution_policy.cycle_sessions
            and self.session.manifest.broker.kind == "ibkr"
        ):
            authorization = self.store.event("session:" + day)
            if not authorization or authorization.payload != self.session.session_grant:
                raise PermissionError("当日授权与核账身份不符")
            status.update(authorization=authorization.digest, fills=sorted(self.seen))
            if not self.store.event("ledger:" + day):
                self.store.append("session_reconciled", status, "ledger:" + day)
        else:
            self.store.append("session_reconciled", status)
        callback = getattr(self.strategy.rule, "session_settlement", None)
        if not callable(callback):
            return
        receipt = self.store.event("settlement-input:" + day)
        proof = self.store.event("settled:" + day)
        if self.restriction:
            self.store.append(
                "session_pending",
                dict(
                    **status, reason="缺少前序结算", missing=self.restriction["missing"]
                ),
            )
            return
        if not receipt:
            self.store.append(
                "session_pending", dict(**status, reason="缺少截止时刻的结算事实")
            )
            return
        if proof:
            if callback(day) != proof.payload["result"]:
                raise ValueError("收盘凭证与恢复状态不符")
            return
        data = receipt.payload
        payload = data["event"]
        key = payload["event_id"]
        decision = payload["decision"]
        if decision["input_version"] != terms["revision"]["digest"]:
            raise ValueError("结算日包与授权不符")
        self.store.append("vnpy_shutdown", {"state": "settling", "session": day})
        context = StrategyContext(
            decision_at=datetime.fromisoformat(data["received_at"]),
            available_at=decision["available_at"],
            input_version=decision["input_version"],
            portfolio=account_portfolio(self.session),
            quotes={},
            features=dict(decision["features"], session_inputs=data["inputs"]),
            model_digests=decision["model_digests"],
        )
        self.engine.settling = True
        self.engine.staged.extend(
            [
                ("deployment_input", payload, "input:" + key),
                ("strategy_input", context.model_dump(mode="json"), "context:" + key),
            ]
        )
        self.events.call(self.strategy.on_market_input, context)
        result = callback(day)
        if not result:
            raise ValueError("策略未确认当日结算")
        self.engine.staged.extend(
            [
                (
                    "deployment_complete",
                    dict(event_id=key, settlement=day),
                    "complete:" + key,
                ),
                (
                    "session_closed",
                    dict(
                        **status,
                        result=result,
                        receipt=receipt.digest,
                        received_at=data["received_at"],
                        source_at=decision["signal_at"],
                    ),
                    "settled:" + day,
                ),
            ]
        )
        self.checkpoint()

    def end_session(self, *, retain=False):
        """正常收盘只结束当日委托。周期内保留原连接、账本及成交回调，直到下一日接续。"""
        cycle = self.session.manifest.execution_policy.cycle_sessions
        if (
            not self.session.session_grant
            or (
                self.session.broker.adapter_id != "paper_sim"
                and not (
                    cycle
                    and self.session.broker.adapter_id == "ibkr"
                    and self.session.manifest.environment == "paper"
                )
            )
            or retain
            and not cycle
        ):
            raise PermissionError("缺少模拟时段授权")
        self._finish(timeout=10, wait=time.sleep, carry=True, retain=retain)

    def close(self, *, timeout=10, wait=time.sleep):
        """持久停单并核实普通挂单和保护。"""
        self._finish(timeout=timeout, wait=wait, carry=False)

    def _finish(self, *, timeout, wait, carry, retain=False):
        """两种收尾都禁止普通委托，撤单期间产生的成交继续触发保护。"""
        if self.closed:
            return
        self.stopping = True
        self.strategy.trading = False
        gap = None
        try:
            self.store.append("vnpy_shutdown", {"state": "pending"})
            if not carry:
                self._halt()
            if account_read_pending(self.session):
                raise PermissionError("收尾时原整户查询仍在途，保留未结责任")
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
            if carry:
                self.verify_carry()
                self.session.observe()
                self._settle()
            if retain:
                self.engine.settling = False
                self.market_inputs = None
                self.store.append(
                    "vnpy_shutdown", {"state": "running", "phase": "overnight"}
                )
            else:
                self.store.append("vnpy_shutdown", {"state": "verified"})
        except BaseException as exc:
            retain = False
            if carry:
                self._halt()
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
            if not retain:
                self.release_resources()

    def _halt(self):
        """正式停机或收尾不能核实时保持停单并暂停部署。"""
        self.session.kill_switch.halt("strategy_session_stopping")
        deployment = self.session.manifest.deployment_id
        if self.session.registry.control(deployment)["state"] == "active":
            self.session.registry.transition(
                deployment, "paused", "原生会话停止，核对挂单与保护"
            )
