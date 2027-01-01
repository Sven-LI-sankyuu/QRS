"""独立账户。入场约定、资金占用、用户否决与保护履责共用唯一外发边界。"""

from collections import Counter
from datetime import timedelta
from time import monotonic_ns

from pydantic import TypeAdapter

from .contracts import (
    Command,
    Context,
    Fee,
    Fill,
    Key,
    MarketInput,
    Mode,
    OrderIntent,
    Quote,
    RaiseStop,
    Report,
    Scope,
    Snapshot,
)
from .facts import Adoption
from .ledger import Ledger


class Denied(PermissionError):
    """已确认在传输前拒绝，保留本次拒绝原因。"""


class Refused(Exception):
    """券商明确拒绝本次指令。"""


class Account(Ledger):
    """账户进程独占本对象；历史引擎用同一入口、独立时钟和撮合源。"""

    def __init__(self, store, clock, transport):
        """每次启动重新读取券商，不从本地状态推断已连接。"""
        super().__init__(store)
        self.clock = clock
        self.transport = transport
        self.quotes = {}
        self.quote_ns = {}
        self.connected = False
        self.scheduled = set()
        self.started = {}
        self.outgoing = {}
        self.before_write = None
        self.mark()

    def mark(self, ns=None):
        """原始回调第一时刻由网关传入，等待补价不重置缺口。"""
        self.ns = ns if ns is not None else monotonic_ns()
        self.at = self.clock()
        if self.at.utcoffset() is None:
            raise ValueError("交易时钟缺少时区")

    def check_scope(self, scope: Scope, release: str):
        """在接管或换版前核实目标和部分成交保护能力，不变更在场状态。"""
        if not release or self.transport.identity != (
            scope.broker,
            scope.environment,
            scope.account,
        ):
            raise Denied("网关与冻结目标不符")
        required = {"lookup", "cancel", "limit", "fills"}
        if scope.protection == "required":
            required |= {"per_fill", "gtc_stop", "same_ticket"}
            if scope.max_working < 2:
                raise Denied("没有给未完开仓的保护预留活动单")
        if missing := required - self.transport.capabilities:
            raise Denied(f"必要执行能力缺失 {sorted(missing)}")
        if self.scope and (
            self.scope.account,
            self.scope.broker,
            self.scope.environment,
        ) != (scope.account, scope.broker, scope.environment):
            raise Denied("不能切换原账户身份")

    def prepare(self, scope: Scope, release: str):
        """核实通过后记录本次范围，保留原仓保护和使用额度。"""
        self.check_scope(scope, release)
        self.connected = True
        if self.scope != scope or self.release != release:
            self.record("scope", scope=scope, release=release)

    def claim(
        self, snapshot: Snapshot, adopted: tuple[Adoption, ...] = (), *, commit=True
    ):
        """首次建立账户，核实每一股归属和每张现存原票。"""
        if (
            self.snapshot
            or not self.connected
            or snapshot.account != self.scope.account
        ):
            raise Denied("首次接管条件不符")
        expected = Counter()
        stops = set()
        owners = set()
        engines = set()
        refs = set()
        for a in adopted:
            if (a.owner, a.symbol) in owners:
                raise Denied("仓位归属重复")
            owners.add((a.owner, a.symbol))
            managed = a.owner == self.scope.strategy
            if managed and (
                a.symbol not in self.scope.symbols
                or a.role
                != ("base" if a.symbol in self.scope.base_symbols else "strategy")
                or bool(a.protect_at)
                != (self.scope.protection == "required" and a.role == "strategy")
            ):
                raise Denied("策略原仓、底仓处置权或保护依据与冻结范围冲突")
            if managed or a.role == "strategy":
                if a.symbol in engines:
                    raise Denied("仓位归属重复")
                engines.add(a.symbol)
            expected[a.symbol] += a.quantity
            if a.protect_at and (
                not self.scope.protect_seconds
                or a.symbol not in self.scope.symbols
                or a.protect_at * a.quantity > self.scope.max_order
            ):
                raise Denied("原仓保护范围未确认")
            if a.protect_at:
                self.scope.validate_price(a.protect_at)
            if a.stop:
                r = a.stop
                if (
                    not a.control_verified
                    or r.kind != "stop"
                    or r.trigger_mismatch
                    or r.tif != "gtc"
                    or r.side != "sell"
                    or r.state != "working"
                    or r.filled
                    or r.quantity != a.quantity
                    or r.symbol != a.symbol
                    or a.protect_at != r.price
                    or r.ticket in stops
                    or r.ref in refs
                ):
                    raise Denied("原止损控制权或条款未核清")
                stops.add(r.ticket)
                refs.add(r.ref)
        if (
            expected != snapshot.positions
            or set(snapshot.open_tickets) != stops
            or len(stops) != len(snapshot.open_tickets)
        ):
            raise Denied("存量账户还有未明确的持仓或订单")
        self.record("baseline", snapshot=snapshot, adopted=adopted)
        for a in adopted:
            if r := a.stop:
                c = Command(
                    action=r.ref,
                    ref=r.ref,
                    ticket=r.ticket,
                    op="submit",
                    kind=r.kind,
                    symbol=a.symbol,
                    side=r.side,
                    quantity=a.quantity,
                    price=r.price,
                    owner=a.owner,
                    source="protection",
                    expires_at=self.scope.end,
                    epoch=self.epoch,
                    release=self.release,
                )
                self.record("adopt", command=c)
                self.record("report", fact=r)
        if commit:
            self.commit()

    def control(
        self,
        *,
        reason,
        operator,
        expected,
        mode: Mode | None = None,
        paused=None,
        all_stopped=None,
    ):
        """显式控制按修订号生效，旧解除指令不得覆盖后来限制。"""
        if not reason or not operator or expected != self.epoch:
            raise Denied("授权主体、原因或修订不符")
        if mode is not None:
            TypeAdapter(Mode).validate_python(mode)
            if mode == "ACTIVE" and (not self.trusted or not self.connected):
                raise Denied("先核清券商和账户再准许新增风险")
        if any(v is not None and type(v) is not bool for v in (paused, all_stopped)):
            raise Denied("停单与暂停要求明确的布尔值")
        self.record(
            "control",
            reason=reason,
            operator=operator,
            mode=self.mode if mode is None else mode,
            paused=self.paused if paused is None else paused,
            all_stopped=self.all_stopped if all_stopped is None else all_stopped,
        )
        self.commit()

    def revoke(self, owner, symbol, reason, operator, *, expected, basis):
        """撤销维护权保留原挂单、逐笔与缺口证据。"""
        lot = self.positions.get((owner, symbol))
        if (
            not reason
            or not operator
            or expected != self.epoch
            or not lot
            or not lot.stop
            or lot.basis != basis
            or lot.revoked
        ):
            raise Denied("撤权缺少目标或依据")
        self.record(
            "revoke",
            owner=owner,
            symbol=symbol,
            reason=reason,
            operator=operator,
            basis=basis,
            expected=expected,
        )
        self.commit()

    def mismatch(self, reason, raw, *, order_symbol=None, fill_symbol=None, related=()):
        """估值缺报不妨碍原仓保护。具体卖单或逐笔有争议时，单独隔离相应标的。"""
        self.record(
            "mismatch",
            reason=reason,
            raw=raw,
            order_symbol=order_symbol,
            fill_symbol=fill_symbol,
            **(dict(related=sorted(related)) if related else {}),
        )
        if self.mode != "HALTED":
            self.control(
                reason=reason, operator="account", expected=self.epoch, mode="HALTED"
            )

    def _cancel_in_progress(self, order):
        """原票仍在场，且券商已明确回应本次撤单。等待至本次写出依据过期。"""
        c = order.pending
        report = order.report
        if (
            not c
            or c.op != "cancel"
            or c.action not in self.writes
            or not report
            or order.terminal
            or report.trigger_mismatch
            or report.filled != order.filled
            or not (
                order.verification == "terminal"
                or (not order.confirming and report.state == "canceling")
            )
        ):
            return False
        age = self.at - self.writes[c.action]["basis_at"]
        return 0 <= age.total_seconds() < self.scope.max_age

    def reconcile(self, snap: Snapshot, raw=None):
        """独立核实仓位、原票与现金。核清只恢复健康度。"""
        if snap.account != self.scope.account:
            self.connected = False
            self.mismatch("identity", raw)
            raise Denied("券商账户身份变化")
        tickets = {o.ticket for o in self.working() if not o.terminal}
        aligned = (
            "fill" not in self.quantity_review.values()
            and self.net() == snap.positions
            and tickets == set(snap.open_tickets)
            and self.cash_check(snap) is not None
        )
        pending = [
            o
            for o in self.working()
            if o.pending or o.confirming or (o.report and o.report.trigger_mismatch)
        ]
        matched = aligned and not pending
        old = self.snapshot
        if (
            matched
            and self.trusted
            and raw is None
            and self.settled == snap.settled
            and (
                snap.cash,
                snap.equity,
                snap.positions,
                snap.open_tickets,
                snap.position_values,
                snap.settled,
            )
            == (
                old.cash,
                old.equity,
                old.positions,
                old.open_tickets,
                old.position_values,
                old.settled,
            )
        ):
            # 同一余额的新确认时间随下一次交易依据保存。重启始终重新查券商。
            self.snapshot = snap
            return True
        self.record(
            "snapshot",
            snapshot=snap,
            matched=matched,
            raw=raw,
            cash_delta=snap.cash - self.cash,
        )
        if not matched:
            # 资金与原票保持占用。收到终态后还须再次核账，期间不得新增风险。
            if aligned and all(self._cancel_in_progress(o) for o in pending):
                return False
            # 完整在场清单缺票时暂停计入覆盖。单独的现金或估值差异不影响原票。
            for o in self.working():
                if (
                    o.coverage
                    and o.ticket not in snap.open_tickets
                    and snap.at >= o.report.at
                ):
                    self.await_report(
                        o.initial.ref,
                        dict(missing=o.ticket, checked=snap.at),
                        snap.at,
                        required="terms",
                    )
            self.mismatch("snapshot", raw)
        return matched

    def await_report(self, ref, raw, arrived_at, *, required):
        """冻结未核原票。待核全成时，普通的在场回报不能解除冻结。"""
        o = self.orders[ref]
        if required not in {"filled", "terminal", "terms"}:
            raise ValueError("原票待核依据无效")
        if o.verification == "terminal" and required == "terms":
            required = "terminal"
        if (
            o.aborted
            or o.verification == "filled"
            or (o.report and o.report.state == "filled")
        ):
            self.record("observation", stage="await_terms", raw=raw)
            return
        self.record(
            "confirming",
            ref=ref,
            required=required,
            raw=raw,
            ns=self.ns,
            arrived=arrived_at,
        )
        if o.initial.kind == "stop":
            key = (o.owner, o.symbol)
            self.scheduled.add(key)
            # 紧接着的停单可独立提交。首次失效和原票待核须在同一批次落盘。
            self._gap(self.positions[key], arrived_at)

    def guard_recovery(self):
        """核完券商后仍有不明外发或保护缺口时，保留补保护权限，新增风险须再授权。"""
        if self.mode == "ACTIVE" and (
            not self.trusted
            or any(o.pending or o.confirming or o.terminal for o in self.working())
            or any(
                lot.stop and lot.qty > self.amounts(lot.owner, lot.symbol)[1]
                for lot in self.positions.values()
            )
        ):
            self.control(
                reason="恢复时存在未清原票或保护缺口",
                operator="account",
                expected=self.epoch,
                mode="HALTED",
            )

    def prior_fee(self, fact, execution, raw=None):
        """有独立的开账前逐笔才解除待核。基线已含旧费用，保留原件且不改现金。"""
        if fact.entry_id in self.fills:
            raise ValueError("开账前逐笔与本账成交冲突")
        if fact.entry_id in self.prior_fees:
            self.receive(fact, raw)
            return
        self.record("prior_fee", fact=fact, execution=execution, raw=raw)

    def receive(self, fact, raw=None, *, arrived_at=None):
        """先验原单再去重；不按订单终态合成成交或补费用。"""
        if isinstance(fact, Quote):
            old = self.quotes.get(fact.symbol)
            if old and (old.bid_at > fact.bid_at or old.ask_at > fact.ask_at):
                return False
            self.quotes[fact.symbol] = fact
            self.quote_ns[fact.symbol] = self.ns
            return True
        if isinstance(fact, Fee):
            old = (
                self.fees.get(fact.entry_id)
                or self.unassigned_fees.get(fact.entry_id)
                or self.prior_fees.get(fact.entry_id)
            )
            if old and (old.amount, old.currency) != (fact.amount, fact.currency):
                raise ValueError("同一逐笔费用冲突")
            if not old:
                # 费用可能只有成交编号。等原票与逐笔核实归属后才影响现金。
                kind = "fee" if fact.entry_id in self.fills else "unassigned_fee"
                self.record(kind, fact=fact, raw=raw, ns=self.ns)
            return not old
        if not isinstance(fact, (Fill, Report)):
            raise TypeError("未知券商事实")
        if (
            fact.ref not in self.orders
            or self.tickets.get(fact.ticket, fact.ref) != fact.ref
        ):
            self.mismatch("unassigned", dict(fact=fact, raw=raw))
            raise Denied("回报缺少可核实的原票归属")
        o = self.orders[fact.ref]
        if arrived_at is not None and (
            arrived_at.utcoffset() is None or arrived_at > self.at
        ):
            raise ValueError("回调接收时间未核实")
        if isinstance(fact, Report):
            if not o.accepts(fact):
                return False
            self.record("report", fact=fact, raw=raw, ns=self.ns, arrived=arrived_at)
        else:
            if fact.entry_id in self.prior_fees:
                raise ValueError("逐笔编号与开账前的费用冲突")
            old = self.fills.get(fact.entry_id)
            if old:
                if old != fact:
                    raise ValueError("同一逐笔内容冲突")
                return False
            o.check_fill(fact)
            self.record("fill", fact=fact, raw=raw, ns=self.ns, arrived=arrived_at)
            if fee := self.unassigned_fees.get(fact.entry_id):
                self.record("fee", fact=fee, ns=self.ns)
        key = (o.owner, o.symbol)
        self.scheduled.add(key)
        # 同批可能包含多次失保和恢复。每次变化随本条事实落账，外发仍等队列核完。
        if isinstance(fact, Fill) or o.initial.kind == "stop":
            lot = self.positions[key]
            if lot.stop:
                self._gap(lot, arrived_at)
        if isinstance(fact, Report) and fact.trigger_mismatch:
            self.mismatch("stop_trigger_mismatch", raw, order_symbol=fact.symbol)
        if o.terminal and o.filled > o.report.filled:
            # 逐笔与撤拒终态的顺序不定。保留已成交数量，剩余量按原授权冻结。
            conflict = dict(previous=o.report, booked=o.filled, current=raw)
            self.await_report(
                fact.ref, conflict, arrived_at or self.at, required="terminal"
            )
            self.mismatch("execution_over_terminal", conflict)
        return True

    def checkpoint(self, *, owner, cursor, state, input_id=None, evidence=None):
        """将规则状态、反馈消费进度和输入身份与后续意图一起提交。"""
        flow = self.feedback[owner]
        if (
            owner != self.scope.strategy
            or not flow.cursor <= cursor <= len(flow.items)
            or not isinstance(state, dict)
        ):
            raise Denied("回报消费进度或归属错误")
        if input_id is not None and (owner, input_id) in self.inputs:
            raise Denied("该策略输入已经消费")
        self.record(
            "checkpoint",
            owner=owner,
            cursor=cursor,
            state=state,
            input=input_id,
            release=self.release,
            evidence=evidence,
            ns=monotonic_ns(),
        )

    def context(self, value: MarketInput):
        """在交付时绑定当前版本的可知报价和实际资金，历史与实时共用。"""
        value.check(self.at)
        return Context(
            decision_at=self.at,
            available_at=value.decision.available_at,
            input_version=value.event_id,
            quotes={s: q for s, q in self.quotes.items() if s in self.scope.symbols},
            portfolio=self.portfolio(),
            features=value.decision.features,
        )

    def _ordinary(self, c, now):
        """按本次动作风险分别检查人工、策略、已授权撤单与普通委托。"""
        s = self.scope
        if (
            c.release != self.release
            or c.symbol not in s.symbols
            or not s.start <= now < s.end
            or c.expires_at > s.end
        ):
            raise Denied("版本、合约或时段不符")
        if c.source == "strategy":
            if (
                c.epoch != self.epoch
                or self.mode == "HALTED"
                or self.paused
                or c.owner != s.strategy
            ):
                raise Denied("策略已暂停、停单或换版")
        if c.op == "cancel":
            return
        if c.symbol in self.quantity_review:
            raise Denied("quantity_unverified")
        if c.effective_at is None or now < c.effective_at:
            raise Denied("委托尚未生效")
        if c.condition and (
            c.source != "strategy"
            or self.mode != "ACTIVE"
            or now >= s.stop_entry
            or c.condition.symbol not in s.symbols
            or c.condition.symbol in s.base_symbols
            or (c.side == "sell" and c.symbol not in s.base_symbols)
        ):
            raise Denied("入场或筹资超出授权")
        if c.op == "replace":
            self._raise_stop(c)
            return
        if c.quantity * c.price > s.max_order:
            raise Denied("超过单笔授权")
        try:
            s.validate_price(c.price)
            if c.protect_at:
                s.validate_price(c.protect_at)
        except ValueError as ex:
            raise Denied(str(ex)) from ex
        if c.side == "buy":
            if self.mode != "ACTIVE" or c.epoch != self.epoch:
                raise Denied("禁止新增风险")
            base = c.source == "strategy" and c.symbol in s.base_symbols
            if base and s.base_buy:
                if (
                    c.symbol != s.base_buy.symbol
                    or c.condition is not None
                    or not s.base_buy.start <= c.effective_at <= now < s.exit_only
                    or c.expires_at > s.exit_only
                ):
                    raise Denied("底仓买入超出指定合约或授权窗口")
            elif now >= s.stop_entry:
                raise Denied("禁止新增风险")
            if (
                not self.trusted
                or not 0 <= (now - self.snapshot.at).total_seconds() <= s.max_age
            ):
                raise Denied("缺少足够新的整户核对")
            role = "base" if base else "manual" if c.source == "manual" else "strategy"
            if bool(c.protect_at) != (s.protection == "required" and not base):
                raise Denied("缺少必要保护或未批准保护")
            if c.protect_at and c.quantity * c.protect_at > s.max_order:
                raise Denied("保护数量超出授权")
            shares = c.quantity if c.ref not in self.unsettled else 0
            held = shares
            for lot in self.positions.values():
                if lot.protection_timeout(now):
                    raise Denied("protection_timeout")
                held += lot.qty
                if (
                    lot.symbol == c.symbol
                    and lot.qty
                    and (
                        (
                            lot.owner != c.owner
                            and lot.role in {"base", "strategy"}
                            and c.source == "strategy"
                        )
                        or (
                            lot.owner == c.owner
                            and (
                                lot.revoked
                                or lot.stop != c.protect_at
                                or lot.gap_qty
                                or lot.role != role
                                or (
                                    lot.stop
                                    and (lot.qty + c.quantity) * lot.stop
                                    > min(lot.max_order, s.max_order)
                                )
                            )
                        )
                    )
                ):
                    raise Denied("同标的归属或原仓保护不兼容")
            for o in self.working():
                other = o.initial
                if o.confirming:
                    raise Denied("原票终态待核")
                if (
                    other.symbol == c.symbol
                    and other.kind == "limit"
                    and other.ref != c.ref
                ):
                    raise Denied("同标的原单尚未结清")
                if other.side == "buy":
                    held += o.reserved
            if held > s.max_shares:
                raise Denied("超过持股上限")
            costs = c.price * shares + s.fee_reserve if shares else 0
            b = self.budget()
            # 写前登记后本单已进入在途。结算余额必须覆盖全部预留及尚未登记的新增额。
            if s.require_settled and (
                self.settled is None
                or self.settled < b["reserved"] + b["fee_hold"] + costs
            ):
                raise Denied("已结算美元不足或有新成交、费用待核")
            if (
                min(b["remaining"], b["free"]) < costs
                or c.price * c.quantity > self.snapshot.equity * s.max_fraction
            ):
                raise Denied("当日买入额度、权益占比或原币资金不足")
        else:
            lot = self.positions.get((c.owner, c.symbol))
            if not lot or c.quantity > lot.qty:
                raise Denied("卖出量超过指定余仓")
            if c.source == "strategy" and lot.role != (
                "base" if c.symbol in s.base_symbols else "strategy"
            ):
                raise Denied("策略没有该仓位的处置权")
            if lot.stop and not lot.revoked and c.ref not in self.unsettled:
                # 到期才允许撤单，主动缩量前必须给撤回和恢复原保护留出时间。
                until = lot.send_before(lot.gap_at or now)
                if (
                    c.expires_at >= min(until, s.end)
                    and self.amounts(c.owner, c.symbol)[0] + c.quantity > lot.qty
                    and any(
                        o.initial.kind == "stop" and o.reserved
                        for o in self.working(c.owner, c.symbol)
                    )
                ):
                    raise Denied("退出到期后没有时间撤单并恢复保护")

    def _raise_stop(self, c):
        """同票提价属于本次策略决策，原托管与当前发布均须允许。"""
        lot = self.positions.get((c.owner, c.symbol))
        original = self.orders.get(c.ref)
        if (
            c.source != "strategy"
            or c.kind != "stop"
            or not self.scope.allow_stop_raise
            or not lot
            or not lot.allow_stop_raise
            or lot.revoked
            or lot.role != "strategy"
            or not lot.qty
            or not lot.stop
            or not original
            or original.owner != c.owner
            or original.symbol != c.symbol
            or not original.ticket
            or original.ticket != c.ticket
            or not original.confirmed_stop(c)
            or c.quantity != original.report.quantity
            or c.quantity - original.filled != lot.qty
            or not original.report.price == lot.stop < c.price
            or c.price % self.scope.tick
            or lot.qty * c.price > min(lot.max_order, self.scope.max_order)
            or any(o is not original for o in self.working(c.owner, c.symbol))
        ):
            raise Denied("止损提价授权、原票条款或全部余仓不符")

    def _proposal(
        self, intent: OrderIntent, *, epoch, release, manual_owner=None, operator=None
    ):
        """构造待核提案，归属与权限由独立通道提供。"""
        if (
            intent.client_order_id in self.seen
            or intent.client_order_id in self.command_ids
        ):
            raise Denied("客户引用已使用")
        manual = manual_owner is not None
        if manual and (
            not operator or (intent.side == "buy" and manual_owner != "manual")
        ):
            raise Denied("人工新增仓位须独立归属")
        owner = manual_owner if manual else self.scope.strategy
        if isinstance(intent, RaiseStop):
            original = self.orders.get(intent.stop_ref)
            return Command(
                action=intent.client_order_id,
                ref=intent.stop_ref,
                symbol=intent.symbol,
                side="sell",
                kind="stop",
                quantity=intent.quantity,
                price=intent.price,
                owner=owner,
                source="strategy",
                op="replace",
                ticket=original.ticket if original else None,
                effective_at=intent.effective_at,
                expires_at=intent.expires_at,
                epoch=epoch,
                release=release,
            )
        return Command(
            ref=intent.client_order_id,
            action=intent.client_order_id,
            symbol=intent.symbol,
            quantity=intent.quantity,
            price=intent.limit_price,
            side=intent.side,
            protect_at=intent.protect_at,
            condition=intent.condition,
            effective_at=intent.effective_at,
            owner=owner,
            source="manual" if manual else "strategy",
            expires_at=intent.expires_at,
            kind="limit",
            op="submit",
            ticket=None,
            epoch=epoch,
            release=release,
        )

    def _check_proposal(self, c, intent):
        """登记前检查本次价格、归属、时效和竞争指令。"""
        if not intent.effective_at <= self.at < c.expires_at or c.epoch != self.epoch:
            raise Denied("委托过期或权限已改变")
        if self.all_stopped or not self.connected:
            raise Denied("已禁止全部写入或连接中断")
        self._ordinary(c, self.at)
        if any(
            x.symbol == c.symbol and x.owner == c.owner for x in self.proposals.values()
        ):
            raise Denied("原指令仍待处理")
        self._quote(c, self.at)

    def _enqueue(self, c, intent, operator, origin_ns=None):
        """保存原约定，保护缩量确认后再发退出。"""
        origin = self.ns if origin_ns is None else origin_ns
        self.record("proposal", command=c, operator=operator, intent=intent, ns=origin)
        self.started[c.action] = origin

    def propose(
        self,
        intent: OrderIntent | RaiseStop,
        *,
        epoch,
        release,
        manual_owner=None,
        operator=None,
        origin_ns=None,
    ):
        """单张普通委托被拒时仍归还对应策略的资金预留。"""
        if manual_owner is not None and isinstance(intent, RaiseStop):
            raise Denied("同票提价须由已获授权的原策略发起")
        c = self._proposal(
            intent,
            epoch=epoch,
            release=release,
            manual_owner=manual_owner,
            operator=operator,
        )
        try:
            self._check_proposal(c, intent)
        except Denied as error:
            self.record(
                "withdraw",
                command=c,
                reason=str(error),
                operator=operator,
                ns=origin_ns if origin_ns is not None else self.ns,
            )
            return str(error)
        if isinstance(intent, RaiseStop):
            self._stage(c, self.ns if origin_ns is None else origin_ns)
            self._gap(self.positions[c.owner, c.symbol])
        else:
            self._enqueue(c, intent, operator, origin_ns)
        return None

    def liquidate(self, sales, *, expected, operator):
        """整户清仓先整体核准。各票依实际保护和成交分别推进，不隐含停单或撤销普通单。"""
        required = {key: lot.qty for key, lot in self.positions.items() if lot.qty}
        if (
            not operator
            or expected != self.epoch
            or self.proposals
            or any(o.initial.kind == "limit" for o in self.working())
        ):
            raise Denied("清仓前须核清普通委托和最新权限")
        if (
            not required
            or len(required) != len(sales)
            or len(required) > self.scope.max_working
        ):
            raise Denied("清仓须为每份持仓分别提供可执行的卖单")
        if len({sale.order.client_order_id for sale in sales}) != len(sales):
            raise Denied("清仓客户引用重复")
        confirmed = []
        for sale in sales:
            intent = sale.order
            key = (sale.owner, intent.symbol)
            if intent.side != "sell" or required.pop(key, None) != intent.quantity:
                raise Denied("清仓归属或数量与实际持仓不符")
            lot = self.positions[key]
            if lot.revoked and self.amounts(*key)[0]:
                raise Denied("已撤权的原保护仍在场，需独立核清该票")
            c = self._proposal(
                intent,
                epoch=expected,
                release=self.release,
                manual_owner=sale.owner,
                operator=operator,
            )
            self._check_proposal(c, intent)
            confirmed.append((c, intent))
        self.record(
            "evidence",
            operation="liquidate",
            operator=operator,
            epoch=expected,
            sales=sales,
        )
        for c, intent in confirmed:
            self._enqueue(c, intent, operator)

    def _quote(self, c, now, latest=None):
        """只使用两侧当前可知的有效报价，待减保护不能放行过期卖单。"""

        def current(symbol):
            """普通定价仍受决策报价约束。固定保护仅依赖现价有效且尚未穿价。"""
            old = self.quotes.get(symbol)
            if not latest or symbol not in latest:
                return old
            new = latest[symbol]
            if (
                new
                and c.source != "protection"
                and (not old or (old.bid, old.ask) != (new.bid, new.ask))
            ):
                raise Denied("委托定价依据已变")
            return new

        age = self.scope.max_age
        if c.source == "protection":
            age = self.positions[c.owner, c.symbol].age
        q = current(c.symbol)
        if not q or not q.fresh(now, age):
            raise Denied("quote")
        if c.condition and not c.condition.accepts(
            current(c.condition.symbol), now, age
        ):
            raise Denied("入场触价已失效")
        stop = c.protect_at if c.kind == "limit" else c.price
        if stop and q.bid <= stop:
            raise Denied("stop_crossed")
        return q

    def _gap(self, lot, arrived_at=None):
        """缺口起点由原仓保留，数量变化与恢复使用本条回报的接收时间。"""
        _, covered = self.amounts(lot.owner, lot.symbol)
        gap = max(0, lot.qty - covered)
        if lot.gap_qty != gap:
            at = arrived_at or self.at
            since = lot.gap_at or at
            deadline = lot.gap_deadline or since + timedelta(seconds=lot.seconds)
            self.record(
                "gap",
                owner=lot.owner,
                symbol=lot.symbol,
                qty=gap,
                ns=self.ns,
                previous=lot.gap_qty,
                since=since,
                deadline=deadline,
                send_before=lot.send_before(since),
                late=at >= deadline,
                arrived=at,
            )
        return gap

    def _need(self, lot, *, checking=None, now=None, latest=None):
        """止损与退出合并占用。已有保护改量先核实逐笔和原票累计量。"""
        if lot.symbol in self.quantity_review:
            raise Denied("quantity_unverified")
        expected = lot.qty
        stop = None
        for o in self.working(lot.owner, lot.symbol):
            if o.initial.kind == "stop":
                if stop:
                    raise Denied("multiple_stops")
                stop = o
                if o.initial is checking:
                    if o.confirming or o.report or o.filled:
                        raise Denied("stop_unconfirmed")
                elif not o.confirmed_stop(checking):
                    raise Denied("stop_unconfirmed")
            elif o.initial.side == "sell":
                expected -= o.reserved
        for p in self.proposals.values():
            if (p.owner, p.symbol, p.side) == (lot.owner, lot.symbol, "sell"):
                if now is not None:
                    if now >= p.expires_at:
                        raise Denied("exit_expired")
                    self._ordinary(p, now)
                    self._quote(p, now, latest)
                expected -= p.quantity
        if expected < 0:
            raise Denied("competing_exit")
        return stop, expected

    def _protect(self, lot):
        """不依赖策略、整户估值、费用、开仓期限或普通交易状态。"""
        self._gap(lot)
        if lot.revoked:
            raise Denied("revoked")
        if lot.gap_deadline and self.at >= lot.gap_deadline:
            raise Denied("overdue")
        original, qty = self._need(lot)
        if (original.reserved if original else 0) == qty:
            return
        if self.all_stopped or not self.connected:
            raise Denied("all_stopped" if self.all_stopped else "disconnected")
        if not lot.gap_at:
            # 仅为缩量保留本次处置期限。确认前原受保量仍按原约定计算。
            since = self.at
        else:
            since = lot.gap_at
        until = lot.send_before(since)
        if self.at >= until:
            raise Denied("send_deadline")
        if lot.failures >= 3 or (lot.retry_at and self.at < lot.retry_at):
            raise Denied("stop_rejected")
        action = self._next("p")
        c = Command(
            action=action,
            ref=original.initial.ref if original else action,
            ticket=original.ticket if original else None,
            op=("replace" if qty else "cancel") if original else "submit",
            kind="stop",
            symbol=lot.symbol,
            side="sell",
            quantity=(original.filled + qty if qty else original.report.quantity)
            if original
            else qty,
            price=lot.stop,
            owner=lot.owner,
            source="protection",
            expires_at=until,
            epoch=self.epoch,
            release=self.release,
        )
        if c.op != "cancel":
            self._quote(c, self.at)
            if qty * c.price > lot.max_order:
                raise Denied("protection_notional")
        self._stage(
            c,
            lot.gap_ns
            if lot.gap_ns is not None and lot.gap_boot == self.boot
            else self.ns,
        )
        self._gap(lot)

    def _next(self, prefix):
        """自动动作按已登记指令编号。停启、查询和持久化批次不改变双端的原票引用。"""
        day = self.scope.trade_day(self.at)
        seq = len(self.command_ids) + 1
        while True:
            key = f"{prefix}-{self.scope.account[:6]}-{day:%Y%m%d}-{seq}"
            if key not in self.command_ids and key not in self.seen:
                return key
            seq += 1

    def cancel(self, ref, *, operator, expires_at, action, expected):
        """只撤已核清且本人可控制的原票。"""
        TypeAdapter(Key).validate_python(action)
        if (
            action in self.command_ids
            or action in self.seen
            or not operator
            or expected != self.epoch
            or expires_at.utcoffset() is None
            or not self.at < expires_at <= self.scope.end
        ):
            raise Denied("重复、缺少授权或已过期")
        if ref not in self.unsettled:
            raise Denied("没有可撤销的原票")
        o = self.orders[ref]
        if o.pending or o.confirming or o.terminal or not o.ticket:
            raise Denied("先查原单")
        if o.initial.kind == "stop" and not self.positions[o.owner, o.symbol].revoked:
            raise Denied("先明确撤销托管约定")
        if self.all_stopped or not self.connected:
            raise Denied("禁写或未连接")
        self._stage(
            o.initial.model_copy(
                update=dict(
                    action=action,
                    op="cancel",
                    quantity=o.report.quantity,
                    price=o.report.price,
                    ticket=o.ticket,
                    source="manual",
                    expires_at=expires_at,
                    epoch=self.epoch,
                    release=self.release,
                )
            ),
            self.ns,
            operator,
        )

    def _stage(self, c, ns, operator=None):
        """同一原票一次只允许一个未决修改。写前保留行情、授权与因果起点。"""
        if c.action in self.command_ids or (c.op == "submit" and c.ref in self.orders):
            raise Denied("重复指令")
        if c.op == "submit" and (allocate := getattr(self.transport, "allocate", None)):
            prior = (
                self.positions[c.owner, c.symbol].recheck(c)
                if c.source == "protection"
                else None
            )
            ticket = allocate(c, prior) if prior else allocate(c)
            if prior and ticket == prior.ticket:
                c = c.model_copy(update={"ref": prior.ref, "ticket": ticket})
            elif not ticket or ticket in self.tickets:
                raise Denied("网关原票编号缺失或重复")
            else:
                c = c.model_copy(update={"ticket": ticket})
        self.record(
            "intent",
            command=c,
            operator=operator,
            ns=ns,
            ready_ns=self.ns,
            quote=self.quotes.get(c.symbol),
            trigger_quote=self.quotes.get(c.condition.symbol) if c.condition else None,
            snapshot=self.snapshot if c.side == "buy" else None,
            check_ns=monotonic_ns(),
        )
        self.outgoing[c.action] = (c, ns, self.ns)

    def _due(self):
        """只对已授权的当日普通单执行到期撤单，结果未明时保留占用。"""
        for o in list(self.working()):
            c = o.initial
            if (
                c.kind != "limit"
                or o.pending
                or o.confirming
                or o.terminal
                or not o.ticket
                or o.report.state not in {"working", "pending"}
                or self.all_stopped
                or not self.at < self.scope.end
                or self.at < c.expires_at
                or (
                    o.expiry_failures
                    and (o.retry_cancel_at is None or self.at < o.retry_cancel_at)
                )
            ):
                continue
            if any(t.op == "cancel" for t in o.terms):
                continue
            self._stage(
                c.model_copy(
                    update=dict(
                        action=self._next("x"),
                        op="cancel",
                        ticket=o.ticket,
                        source="expiry",
                        epoch=self.epoch,
                        release=self.release,
                        expires_at=self.scope.end,
                    )
                ),
                self.ns,
            )

    def _plan(self):
        """先过滤失效意图，处理保护依赖，最后核算普通委托。"""
        if self.connected and self.unsettled:
            self._due()
        for c in list(self.proposals.values()):
            try:
                if self.all_stopped or self.at >= c.expires_at or not self.connected:
                    raise Denied("否决、断线或到期")
                # 只有卖出会先触发保护缩量。买入在分配资金时按实际排队次序核验。
                if c.side == "sell":
                    self._ordinary(c, self.at)
                    self._quote(c, self.at)
            except Denied as ex:
                self.record("withdraw", command=c, reason=str(ex))
                self.started.pop(c.ref, None)
        for key, lot in list(self.positions.items()):
            if not lot.stop or not (lot.qty or lot.gap_at or key in self.scheduled):
                continue
            try:
                self._protect(lot)
            except Denied as exc:
                cause = str(exc)
                if cause == "stop_unconfirmed" and lot.protection_timeout(self.at):
                    cause = "confirmation_pending"
                if self.waiting.get(key) != cause:
                    self.waiting[key] = cause
                    self.record(
                        "wait",
                        reason=cause,
                        owner=lot.owner,
                        symbol=lot.symbol,
                        qty=lot.gap_qty,
                        since=lot.gap_at,
                        deadline=lot.gap_deadline,
                        resolution=self.protection_resolution(lot),
                    )
            else:
                self.waiting.pop(key, None)
        self.scheduled.clear()
        for c in sorted(self.proposals.values(), key=lambda x: x.source != "manual"):
            if c.side == "sell":
                lot = self.positions[c.owner, c.symbol]
                sell, _ = self.amounts(c.owner, c.symbol)
                if sell + c.quantity > lot.qty or any(
                    o.pending or o.confirming or o.filled != o.report.filled
                    for o in self.working(c.owner, c.symbol)
                    if o.initial.side == "sell"
                ):
                    continue
            # 所有部分成交都可能需要独立保护。已有同票止损只占一个席位。
            extra = 0
            if c.protect_at and not self.unsettled:
                extra = 1
            elif c.protect_at:
                guarded = {
                    (o.owner, o.symbol)
                    for o in self.working()
                    if o.initial.kind == "stop"
                }
                future = {
                    (o.owner, o.symbol) for o in self.working() if o.initial.protect_at
                }
                future.add((c.owner, c.symbol))
                extra = len(future - guarded)
            if len(self.unsettled) + extra >= self.scope.max_working:
                self.record("withdraw", command=c, reason="活动委托超过上限")
                self.started.pop(c.ref, None)
                continue
            start = self.started.pop(c.ref, self.ns)
            try:
                # 新提案若仍是最后一项事实，资金与占用刚核过。实际外发仍逐项重查。
                immediate = (
                    self.staged
                    and self.staged[-1][0] == "proposal"
                    and self.staged[-1][1]["command"] is c
                )
                if c.side == "buy" and not immediate:
                    self._ordinary(c, self.at)
                    self._quote(c, self.at)
                self._stage(c, start)
            except Denied as exc:
                self.record("withdraw", command=c, reason=str(exc))

    def _gate(self, c, latest, review=None):
        """在连接最终写出位置核实权限和交易事实，允许传输层在限流或握手后重入此检查。"""
        if self.before_write:
            self.before_write()
        if review:
            symbols = {c.symbol} if c.op != "cancel" else set()
            if c.condition and symbols:
                symbols.add(c.condition.symbol)
            if c.source == "protection":
                # 为退出缩量或撤销保护时，目标卖单和其筹资条件也须仍然有效。
                for p in self.proposals.values():
                    if (p.owner, p.symbol, p.side) == (c.owner, c.symbol, "sell"):
                        symbols.add(p.symbol)
                        if p.condition:
                            symbols.add(p.condition.symbol)
            if changes := review(symbols):
                latest.update(changes)
        now = self.clock()
        if (
            self.store.failed
            or not self.connected
            or self.all_stopped
            or self.transport.identity
            != (self.scope.broker, self.scope.environment, self.scope.account)
            or now >= c.expires_at
            or self.orders[c.ref].pending is not c
        ):
            raise Denied("禁写、身份、原票或期限已变化")
        if c.source == "protection":
            lot = self.positions[c.owner, c.symbol]
            if lot.revoked or c.price != lot.stop:
                raise Denied("托管责任已改变")
            original, qty = self._need(lot, checking=c, now=now, latest=latest)
            if (
                original is not self.orders[c.ref]
                or (0 if c.op == "cancel" else c.quantity - original.filled) != qty
            ):
                raise Denied("保护依据已变")
        elif c.source != "expiry":
            self._ordinary(c, now)
        if c.op != "cancel":
            self._quote(c, now, latest)
            if c.side == "sell":
                lot = self.positions[c.owner, c.symbol]
                if self.amounts(c.owner, c.symbol)[0] > lot.qty:
                    raise Denied("潜在超卖")
        return monotonic_ns()

    def _dispatch(self, c, start, ready):
        """仅记录传输实际写入的时刻；无法区分受理或拒绝时按原票查询。"""
        committed = self.store.committed_ns
        checked = None
        latest = {}
        modeled = False

        def gate(review=None):
            """有速率限制的协议也在最后边界重读。"""
            nonlocal checked
            latest.clear()
            checked = self._gate(c, latest, review)

        def wire(*, local=False):
            """传输完成调用，客户端返回不产生写出证据。"""
            nonlocal modeled
            if checked is None or c.action in self.writes or modeled:
                raise RuntimeError("传输绕过最终检查或重复发送")
            if local:
                modeled = True
                self.record("modeled", action=c.action)
                return
            sent = monotonic_ns()
            self.record(
                "wire",
                action=c.action,
                t0=start,
                ready=ready,
                committed=committed,
                checked=checked,
                t4=sent,
                **({"verified_quotes": latest} if latest else {}),
            )

        try:
            self.transport.write(c, gate, wire)
        except Denied as exc:
            if c.action in self.writes:
                raise
            self.record(
                "unwritten",
                action=c.action,
                reason=str(exc),
                **({"verified_quotes": latest} if latest else {}),
            )
            if c.source == "expiry" and not self.orders[c.ref].retry_cancel_at:
                self.mismatch("expiry_failed", dict(ref=c.ref, action=c.action))
        except Refused as exc:
            self.record("refused", action=c.action, reason=str(exc))
            if c.source == "expiry":
                self.mismatch("expiry_refused", dict(ref=c.ref, action=c.action))
        except (OSError, TimeoutError) as exc:
            self.record("unknown", action=c.action, reason=type(exc).__name__)
        except Exception as exc:
            self.record("unknown", action=c.action, reason=type(exc).__name__)
            self.commit()
            raise
        else:
            if not modeled and c.action not in self.writes:
                self.record("unknown", action=c.action, reason="wire_unverified")

    def flush(self):
        """先完整提交本轮事实与写入依据，再允许任何一个动作到达券商。"""
        self._plan()
        self.commit()
        outgoing, self.outgoing = self.outgoing, {}
        for c, start, ready in outgoing.values():
            self._dispatch(c, start, ready)
        self.commit()
