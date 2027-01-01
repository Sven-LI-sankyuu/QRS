"""将日志归约成资金、原票责任和可投递回报。回放没有网络、撮合或重新决策副作用。"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from .contracts import Command, Fee, Fill, Portfolio, Report, Scope, Snapshot
from .facts import Adoption, Exposure, Feedback, Original
from .journal import Journal


class Ledger:
    """账户事实唯一写入方。只读投影也用此归约，无法授予发送权。"""

    def __init__(self, store: Journal):
        """冷启动不假定账户空仓、已授权或可交易。"""
        self.store = store
        self.scope: Scope | None = None
        self.release = None
        self.mode = "HALTED"
        self.all_stopped = False
        self.paused = True
        self.epoch = 0
        self.reason = "未授权"
        self.snapshot: Snapshot | None = None
        self.session_bars = None
        self.session_sources = []
        self.trusted = False
        self.cash = None
        self.settled: Decimal | None = None
        self.account_fees = None
        self.opening_fees = frozenset()
        self.opening_evidence = None
        self.cash_unit = None
        self.cash_span = (Decimal(0), Decimal(0))
        self.positions: dict[tuple[str, str], Exposure] = {}
        self.orders: dict[str, Original] = {}
        self.tickets = {}
        self.unsettled: set[str] = set()
        self.proposals: dict[str, Command] = {}
        self.command_ids = set()
        self.seen = set()
        self.fills: dict[str, Fill] = {}
        self.original_fills = {}
        self.fees: dict[str, Fee] = {}
        self.unassigned_fees: dict[str, Fee] = {}
        self.first_day = None
        self.prior_fees: dict[str, Fee] = {}
        # 未归属的在场卖单可由后续完整核账排除。逐笔争议须保留到人工核账。
        self.quantity_review: dict[str, str] = {}
        self.missing_fees = Counter()
        self.unbilled = Counter()
        self.bought = Counter()
        self.feedback = defaultdict(Feedback)
        self.gaps = []
        self.waiting = {}
        self.last_commands = {}
        self.writes = {}
        self.inputs = set()
        self.staged = []
        self.at = None
        self.ns = None
        self.boot = None
        self.last_at = None
        if not store.loaded:
            for batch in store.read():
                self.restore(batch)

    def restore(self, batch):
        """已核实的一个提交批次只按原有顺序推进一次。"""
        self.at = datetime.fromisoformat(batch["at"])
        self.last_at = self.at
        for kind, data in batch["events"]:
            self.apply(kind, data)

    def record(self, kind, **data):
        """先按相同归约更新热视图，持久写入成功后才允许外发。"""
        if self.store.readonly or self.store.failed:
            raise RuntimeError("账户库当前不可改写")
        try:
            self.apply(kind, data)
        except Exception as exc:
            self.store.failed = True
            raise RuntimeError(f"账户归约中断 {kind}，须从持久事实复核") from exc
        self.staged.append((kind, data))

    def commit(self):
        """一个事务中的所有事实一起生效。"""
        self.store.commit(self.staged, self.at)
        self.staged.clear()

    def _delivery(self, owner, fact, ns=None):
        """按原仓归属交付。策略恢复前回报保持可消费。"""
        flow = self.feedback[owner]
        flow.items.append(fact)
        flow.received.append((self.boot, ns))

    def cash_check(self, snap):
        """核对整段原币精度与有原件的新增账户扣费。已核实的费用不能消失或改变。"""
        if snap.cash_unit != self.cash_unit:
            return None
        delta = snap.cash - self.cash
        debit = 0
        if self.account_fees is not None or snap.account_fees is not None:
            old, new = self.account_fees, snap.account_fees
            if (
                old is None
                or new is None
                or any(new.get(k) != v for k, v in old.items())
            ):
                return None
            debit = sum(new[k].amount for k in new.keys() - old.keys())
            delta += debit
        low, high = self.cash_span
        span = min(low, delta), max(high, delta)
        if delta == 0 or self.cash_unit and span[1] - span[0] < self.cash_unit:
            return span, debit
        return None

    def _apply_fill(self, f, ns):
        """逐笔先于费用，资金和数量按实际价格一次更新。"""
        o = self.orders[f.ref]
        o.bind(f.ticket, f.broker_ref)
        self.tickets[f.ticket] = f.ref
        o.filled += abs(f.quantity)
        self.fills[f.entry_id] = f
        lot = self.positions[o.owner, o.symbol]
        lot.qty += f.quantity
        if lot.qty < 0:
            raise ValueError("券商逐笔导致负仓，须立即核账")
        cost = f.quantity * f.price
        self.cash -= cost
        self.settled = None
        if f.quantity > 0:
            day = self.scope.trade_day(f.at)
            self.bought[day] += cost
            self.bought[day, o.owner] += cost
        # 逐笔可能先于全部委托回报。只按已核实的原指令向策略说明成交原因。
        self._delivery(
            o.owner, f.model_copy(update={"order_source": o.initial.source}), ns
        )
        if f.entry_id in self.fees:
            self._delivery(o.owner, self.fees[f.entry_id])
        else:
            if f.ref not in self.missing_fees:
                self.unbilled[o.fee_reserve] += 1
            self.missing_fees[f.ref] += 1
        if o.settled:
            self.unsettled.discard(f.ref)
        else:
            self.unsettled.add(f.ref)

    def _send_basis(self, c):
        """挂账后即按结果未知处理，直到券商确认或确定未写出。"""
        self.proposals.pop(c.ref, None)
        self.command_ids.add(c.action)
        self.last_commands[c.action] = c
        if c.op == "submit":
            prior = self.orders.get(c.ref)
            if prior or (c.ticket and c.ticket in self.tickets):
                if not (
                    prior
                    and c.source == "protection"
                    and prior.aborted
                    and not (prior.filled or prior.report or prior.pending)
                    and prior.initial.action not in self.writes
                    and prior.initial == self.positions[c.owner, c.symbol].recheck(c)
                    and prior.ticket == c.ticket
                    and self.tickets.get(c.ticket) == c.ref
                ):
                    raise ValueError("原票已占用或缺少同一保护首挂确定未发的依据")
            if c.source == "protection":
                self.positions[c.owner, c.symbol].unwritten = None
            self.seen.add(c.ref)
            self.orders[c.ref] = Original(c, fee_reserve=self.scope.fee_reserve)
            if c.ticket:
                self.tickets[c.ticket] = c.ref
            if c.side == "buy":
                key = (c.owner, c.symbol)
                if key not in self.positions or not self.positions[key].qty:
                    role = (
                        "manual"
                        if c.source == "manual"
                        else (
                            "base"
                            if c.symbol in self.scope.base_symbols
                            else "strategy"
                        )
                    )
                    self.positions[key] = Exposure(
                        c.owner,
                        c.symbol,
                        role,
                        basis=c.ref,
                        stop=c.protect_at,
                        age=self.scope.max_age,
                        seconds=self.scope.protect_seconds,
                        send_seconds=self.scope.send_seconds,
                        max_order=self.scope.max_order,
                        allow_stop_raise=self.scope.allow_stop_raise,
                    )
        else:
            o = self.orders[c.ref]
            o.pending = c
            o.terms.append(c)
        self.unsettled.add(c.ref)

    def _failed(self, c, refused):
        """只处理明确拒绝或明确未写出的动作，未知保留占用。"""
        o = self.orders[c.ref]
        if o.pending != c:
            raise ValueError("拒绝与当前在途动作不符")
        o.pending = None
        if c.op == "submit":
            o.aborted = True
            self.unsettled.discard(c.ref)
            if c.source == "protection" and c.ticket and not refused:
                self.positions[c.owner, c.symbol].unwritten = c
            if c.kind == "limit":
                self._delivery(c.owner, self.rejected(c))
        if c.op == "replace" and c.source == "strategy":
            self._delivery(c.owner, self.rejected(c))
        elif c.kind == "stop" and refused:
            self._retry(self.positions[c.owner, c.symbol])
        if c.source == "expiry":
            o.expiry_failures += 1
            o.retry_cancel_at = (
                self.at + timedelta(seconds=2**o.expiry_failures)
                if not refused and o.expiry_failures < 3
                else None
            )
        if c.op != "submit" and not refused:
            o.terms.remove(c)

    def _retry(self, lot):
        """最多自动重试两次，使用同一缺口期限。"""
        lot.failures += 1
        lot.retry_at = self.at + timedelta(seconds=min(lot.failures, 2))

    def rejected(self, c):
        """本地拒绝明确标为本地，便于释放策略预留。"""
        return Report(
            ref=c.action,
            ticket="local-" + c.action,
            symbol=c.symbol,
            side=c.side,
            quantity=c.quantity,
            price=c.price,
            kind=c.kind,
            tif=c.tif,
            filled=0,
            state="rejected",
            at=self.at,
        )

    def apply(self, kind, d):
        """只处理已定义的事实；遇到未知日志格式拒绝接管。"""
        match kind:
            case "scope":
                self.scope = Scope.model_validate(d["scope"])
                if self.first_day is None:
                    self.first_day = self.scope.trade_day(self.scope.start)
                self.release = d["release"]
                self.epoch += 1
                self.paused = True
                self.mode = "HALTED"
            case "baseline":
                self.snapshot = Snapshot.model_validate(d["snapshot"])
                self.cash = self.snapshot.cash
                self.settled = self.snapshot.settled
                self.account_fees = self.snapshot.account_fees
                self.opening_fees = frozenset(self.account_fees or ())
                self.cash_unit = self.snapshot.cash_unit
                self.trusted = True
                for raw in d["adopted"]:
                    a = Adoption.model_validate(raw)
                    self.positions[a.owner, a.symbol] = Exposure(
                        a.owner,
                        a.symbol,
                        a.role,
                        a.quantity,
                        a.protect_at,
                        age=self.scope.max_age,
                        seconds=self.scope.protect_seconds,
                        send_seconds=self.scope.send_seconds,
                        max_order=self.scope.max_order,
                        allow_stop_raise=self.scope.allow_stop_raise,
                    )
            case "restored":
                self.boot = d["boot"]
                self.trusted = False
                self.epoch += 1
            case "evidence":
                if "boot" in d:
                    self.boot = d["boot"]
                if d.get("operation") in {"claim", "restore"}:
                    # 保留开账原件，由相应券商解释。重连回读不能覆盖开账时点。
                    self.opening_evidence = d.get("original")
            case "control":
                self.epoch += 1
                self.mode = d["mode"]
                self.paused = d["paused"]
                self.all_stopped = d["all_stopped"]
                self.reason = d["reason"]
            case "revoke":
                lot = self.positions[d["owner"], d["symbol"]]
                if d["basis"] != lot.basis:
                    raise ValueError("撤权对应的原仓已经改变")
                lot.revoked = True
                self.epoch += 1
            case "snapshot":
                self.snapshot = Snapshot.model_validate(d["snapshot"])
                self.trusted = d["matched"]
                self.settled = self.snapshot.settled if self.trusted else None
                if self.trusted:
                    if "fill" in self.quantity_review.values():
                        raise ValueError("净额相同无法证明争议逐笔的归属与实际数量")
                    self.quantity_review.clear()
                    check = self.cash_check(self.snapshot)
                    if check is None:
                        raise ValueError("已确认快照超出可核验的原币精度")
                    self.cash_span, debit = check
                    if debit:
                        self.cash -= debit
                        self.account_fees = self.snapshot.account_fees
            case "session_bars":
                # 仅保留同场同合约的分钟原件。报价、未完成的五秒片段和触发信号不跨连接。
                if not self.session_bars or any(
                    self.session_bars[key] != d[key] for key in ("start", "contracts")
                ):
                    self.session_sources.clear()
                self.session_bars = d
            case "observation" if self.session_bars and d.get("stage") == "market":
                self.session_sources.extend(
                    row
                    for row in d["events"]
                    if row["kind"]
                    in {"minute", "history_request", "history_bar", "history_end"}
                )
            case "mismatch":
                self.trusted = False
                # 同一回报的合约与已登记身份冲突时，两侧须在同一提交中隔离。
                if symbol := d.get("order_symbol"):
                    for name in (symbol, *d.get("related", ())):
                        self.quantity_review.setdefault(name, "order")
                if symbol := d.get("fill_symbol"):
                    for name in (symbol, *d.get("related", ())):
                        self.quantity_review[name] = "fill"
            case "proposal":
                c = Command.model_validate(d["command"])
                self.seen.add(c.ref)
                self.proposals[c.ref] = c
            case "withdraw":
                c = Command.model_validate(d["command"])
                self.proposals.pop(c.action, None)
                self.seen.add(c.action)
                self._delivery(c.owner, self.rejected(c))
            case "intent" | "adopt":
                if snap := d.get("snapshot"):
                    self.snapshot = Snapshot.model_validate(snap)
                self._send_basis(Command.model_validate(d["command"]))
            case "unwritten" | "refused":
                self._failed(self.last_commands[d["action"]], kind == "refused")
            case "wire":
                # 用此次提交的账户时刻计算在途时长，重复回报不能重置起点。
                self.writes[d["action"]] = dict(d, basis_at=self.at)
            case "confirming":
                o = self.orders[d["ref"]]
                o.verification = d.get("required", "filled")
                at = d["arrived"]
                if isinstance(at, str):
                    at = datetime.fromisoformat(at)
                o.uncertain_at = max(at, o.uncertain_at or at)
                self.unsettled.add(d["ref"])
            case "report":
                r = Report.model_validate(d["fact"])
                o = self.orders[r.ref]
                restored = o.verification == "terms" and o.same_report(r)
                o.acknowledge(r)
                self.tickets[r.ticket] = r.ref
                if o.settled:
                    self.unsettled.discard(r.ref)
                else:
                    self.unsettled.add(r.ref)
                if r.kind == "stop":
                    lot = self.positions[o.owner, o.symbol]
                    if r.state == "rejected":
                        self._retry(lot)
                    elif o.coverage:
                        # 以授权原值补量，保留十进制精度。
                        if lot.stop != r.price:
                            lot.stop = next(
                                term.price
                                for term in reversed(o.terms)
                                if term.price == r.price and term.quantity == r.quantity
                            )
                        lot.failures = 0
                        lot.retry_at = None
                if not restored:
                    self._delivery(o.owner, r, d.get("ns"))
            case "fill":
                fill = Fill.model_validate(d["fact"])
                self._apply_fill(fill, d.get("ns"))
                if d.get("raw") is not None:
                    self.original_fills[fill.entry_id] = d["raw"]
            case "prior_fee":
                fee = Fee.model_validate(d["fact"])
                if fee.entry_id in self.fills or fee.entry_id in self.prior_fees:
                    raise ValueError("开账前费用与既有记录冲突")
                pending = self.unassigned_fees.pop(fee.entry_id, None)
                if pending and pending != fee:
                    raise ValueError("待核费用与开账前原件不符")
                self.prior_fees[fee.entry_id] = fee
            case "unassigned_fee":
                fee = Fee.model_validate(d["fact"])
                self.unassigned_fees[fee.entry_id] = fee
            case "fee":
                fee = Fee.model_validate(d["fact"])
                self.unassigned_fees.pop(fee.entry_id, None)
                self.fees[fee.entry_id] = fee
                self.cash -= fee.amount
                if fee.amount:
                    self.settled = None
                if f := self.fills.get(fee.entry_id):
                    self.missing_fees[f.ref] -= 1
                    if not self.missing_fees[f.ref]:
                        del self.missing_fees[f.ref]
                        reserve = self.orders[f.ref].fee_reserve
                        self.unbilled[reserve] -= 1
                        if not self.unbilled[reserve]:
                            del self.unbilled[reserve]
                    self._delivery(self.orders[f.ref].owner, fee, d.get("ns"))
            case "checkpoint":
                ack = self.feedback[d["owner"]]
                ack.cursor = d["cursor"]
                ack.state = d["state"]
                ack.release = d["release"]
                if key := d["input"]:
                    ack.last_input = key
                    self.inputs.add((d["owner"], key))
            case "gap":
                lot = self.positions[d["owner"], d["symbol"]]
                if d["qty"] and lot.gap_at is None:
                    start = d["since"]
                    lot.gap_at = (
                        start
                        if isinstance(start, datetime)
                        else datetime.fromisoformat(start)
                    )
                    lot.gap_ns = d["ns"]
                    lot.gap_boot = self.boot
                    lot.gap_deadline = lot.gap_at + timedelta(seconds=lot.seconds)
                elif not d["qty"]:
                    lot.gap_at = lot.gap_ns = lot.gap_deadline = lot.gap_boot = None
                    lot.unwritten = None
                    self.waiting.pop((lot.owner, lot.symbol), None)
                lot.gap_qty = d["qty"]
                self.gaps.append(dict(d, at=self.at))
            case "wait":
                self.waiting[d["owner"], d["symbol"]] = d["reason"]
            case (
                "modeled"
                | "unknown"
                | "observation"
                | "diagnostic"
                | "sample"
                | "loaded"
            ):
                pass
            case _:
                raise ValueError(f"未知账户事实 {kind}")

    def can_handover(self, symbols):
        """交接只保留已确认的保护原票和可继续托管的持仓。"""
        return (
            self.mode == "HALTED"
            and self.paused
            and self.trusted
            and not self.proposals
            and all(
                not o.pending and o.initial.kind == "stop" and o.coverage
                for o in self.working()
            )
            and all(
                not lot.gap_qty
                and (not lot.qty or not lot.stop or lot.symbol in symbols)
                for lot in self.positions.values()
            )
        )

    def linked_refs(self, ref, ticket, entry=None):
        """分别追溯客户引用、原票和已入账逐笔。冲突时保留所有涉及的归属。"""
        refs = {ref, self.tickets.get(ticket)}
        if entry and (fill := self.fills.get(entry)):
            refs.add(fill.ref)
        return refs & self.orders.keys()

    def net(self):
        """按账户汇总各归属，保留独立仓位的扣减依据。"""
        qty = {}
        for lot in self.positions.values():
            if lot.qty:
                qty[lot.symbol] = qty.get(lot.symbol, 0) + lot.qty
        return qty

    def strategy_state(self, owner):
        """预检和真实进程读取同一份决策检查点，原仓和已消费进度都不能从头开始。"""
        flow = self.feedback[owner]
        if not flow.state and (
            flow.cursor
            or any(lot.owner == owner and lot.qty for lot in self.positions.values())
        ):
            raise ValueError("原仓缺少相应策略状态")
        return flow.state

    def working(self, owner=None, symbol=None):
        """仅遍历未核清原单，避免账龄增加拖慢保护。"""
        for ref in (
            sorted(self.unsettled) if len(self.unsettled) > 1 else self.unsettled
        ):
            order = self.orders[ref]
            if (owner is None or owner == order.owner) and (
                symbol is None or order.symbol == symbol
            ):
                yield order

    def amounts(self, owner, symbol):
        """保守估计可能卖出的数量，另算确认受保量。"""
        sell = covered = 0
        for o in self.working(owner, symbol):
            if o.initial.side == "sell":
                sell += o.reserved
                covered += o.coverage
        return sell, covered

    def protection_resolution(self, lot):
        """超时后只提示下一项必要核验。清仓、恢复写入和修订授权均须另行裁决。"""
        if not lot.protection_timeout(self.at):
            return None
        if lot.symbol in self.quantity_review:
            return "verify_quantity"
        if any(o.initial.side == "sell" for o in self.working(lot.owner, lot.symbol)):
            return "verify_original"
        if self.all_stopped or lot.revoked:
            return "review_permission"
        return "review_reduction"

    def budget(self, day=None):
        """在途按限价与未结费用预留，当日已买按实际成交且卖出不冲回。"""
        reserved = Decimal(0)
        # 费用按原票的冻结上限分组。未结买单的预留已含这笔费用。
        counts = dict(self.unbilled)
        for o in self.working():
            if o.initial.side == "buy":
                reserved += o.reserved * o.initial.price + o.fee_reserve
                if o.initial.ref in self.missing_fees:
                    counts[o.fee_reserve] -= 1
        fee_hold = sum((amount * n for amount, n in counts.items() if n), Decimal(0))
        spent = self.bought[day or self.scope.trade_day(self.at)]
        return dict(
            spent=spent,
            reserved=reserved,
            fee_hold=fee_hold,
            remaining=self.scope.daily_buy - spent - reserved,
            free=min(self.cash, self.snapshot.cash) - reserved - fee_hold,
        )

    def portfolio(self):
        """按策略归属提供权威余额和持仓，不泄露券商对象。"""
        owner = self.scope.strategy
        day = self.scope.trade_day(self.at)
        quantities = self.net()
        managed = {
            k.symbol: k.qty
            for k in self.positions.values()
            if k.owner == owner and k.qty
        }
        return Portfolio(
            equity=self.snapshot.equity,
            cash=self.cash,
            snapshot_at=self.snapshot.at,
            position_values=self.snapshot.position_values
            if self.trusted and self.snapshot.positions == quantities
            else None,
            settled=self.settled if self.trusted else None,
            quantities=quantities,
            managed=managed,
            protected={k: self.amounts(owner, k)[1] for k in managed},
            stops={o.symbol: o.report for o in self.working(owner) if o.coverage},
            open_orders=tuple(o.initial.ref for o in self.working(owner)),
            bought=self.bought[day, owner],
            **self.budget(day),
        )
