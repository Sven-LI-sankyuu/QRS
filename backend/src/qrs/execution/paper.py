"""独立本地模拟券商。只按当次双边和可用量撮合，原票、逐笔、费用与现金一起持久化。"""

from collections import Counter
from datetime import datetime
from decimal import Decimal

from pydantic_core import to_json

from .account import Refused
from .contracts import Command, Fee, Fill, Quote, Report, Scope, Snapshot
from .journal import Journal

CAPABILITIES = frozenset(
    {"per_fill", "gtc_stop", "same_ticket", "lookup", "limit", "cancel", "fills"}
)


class PaperSim:
    """自有账本是模拟撮合的唯一来源，重连回读不再撮合。"""

    capabilities = CAPABILITIES

    def __init__(
        self,
        store: Journal,
        account: str,
        opening: Decimal,
        fee: Decimal,
        inventory=None,
    ):
        """显式开账，恢复时验证初始模型不变。"""
        self.store = store
        self.identity = ("paper_sim", "paper", account)
        self.opening = opening
        self.inventory = inventory or {}
        self.fee = fee
        self.cash = opening
        self.sales = Counter()
        self.positions = Counter()
        self.reports = {}
        self.working = {}
        self.at = None
        self.actions = {}
        self.executions = []
        self.updates = []
        self.quotes = {}
        self.triggered = set()
        if not store.loaded:
            for batch in store.read():
                self.at = datetime.fromisoformat(batch["at"])
                for kind, data in batch["events"]:
                    self._apply(kind, data)
            self.updates.clear()

    def _apply(self, kind, d):
        """只消费本券商已提交结果。"""
        if kind == "open":
            if (d["account"], Decimal(d["opening"]), Decimal(d["fee"])) != (
                self.identity[2],
                self.opening,
                self.fee,
            ):
                raise ValueError("模拟券商的开户身份或费用模型改变")
            if {
                k: (n, Decimal(bid)) for k, (n, bid) in d.get("inventory", {}).items()
            } != self.inventory:
                raise ValueError("模拟券商的开户持仓或估值改变")
            self.positions.update({k: n for k, (n, _) in self.inventory.items()})
        elif kind == "action":
            c = Command.model_validate(d)
            self.actions[c.action] = c
        elif kind == "quote":
            q = Quote.model_validate(d)
            self.quotes[q.symbol] = q
        elif kind == "trigger":
            self.triggered.add(d)
        elif kind == "report":
            r = Report.model_validate(d)
            self.reports[r.ref] = r
            if r.state == "working":
                self.working[r.ref] = r
            else:
                self.working.pop(r.ref, None)
            self.updates.append(r)
        elif kind == "fill":
            f = Fill.model_validate(d)
            self.cash -= f.price * f.quantity
            if f.quantity < 0:
                self.sales[Scope.trade_day(f.at)] -= f.price * f.quantity
            self.positions[f.symbol] += f.quantity
            self.executions.append(f)
            self.updates.append(f)
        elif kind == "fee":
            fee = Fee.model_validate(d)
            self.cash -= fee.amount
            self.executions.append(fee)
            self.updates.append(fee)
        else:
            raise ValueError("模拟券商账本无法识别")

    def save(self, events, at):
        """完整记账以后才发布回报。"""
        if not self.store.sequence:
            events = [
                (
                    "open",
                    dict(
                        account=self.identity[2],
                        opening=self.opening,
                        fee=self.fee,
                        inventory=self.inventory,
                    ),
                ),
                *events,
            ]
        self.store.commit(events, at)
        self.at = at
        for kind, d in events:
            self._apply(kind, d)

    def collect(self):
        """按原次序交付，可用完整流水另行复核。"""
        rows, self.updates = self.updates, []
        return rows

    def snapshot(self, at):
        """按买一计权益。模拟可用结算款即时扣买入和费用，卖出款在下一交易日释放。"""
        positions = {k: v for k, v in self.positions.items() if v}
        values = {
            k: v * (self.quotes[k].bid if k in self.quotes else self.inventory[k][1])
            for k, v in positions.items()
        }
        return Snapshot(
            account=self.identity[2],
            cash=self.cash,
            settled=self.cash - self.sales[Scope.trade_day(at)],
            equity=self.cash + sum(values.values()),
            position_values=values,
            currency="USD",
            positions=positions,
            at=at,
            open_tickets=[r.ticket for r in self.working.values()],
        )

    def submit(self, c, at):
        """去重先于任何修改。同票改量核验已成数量，不重开终态。"""
        if prior := self.actions.get(c.action):
            if c != prior:
                raise Refused("动作引用冲突")
            self.updates.append(self.reports[c.ref])
            return
        old = self.reports.get(c.ref)
        if c.op == "submit":
            if old:
                raise Refused("重复原票")
            ticket = f"sim-{len(self.reports) + 1}"
            filled = 0
        else:
            if (
                not old
                or old.state != "working"
                or c.ticket != old.ticket
                or (old.symbol, old.kind, old.side) != (c.symbol, c.kind, c.side)
                or c.quantity <= old.filled
            ):
                raise Refused("同票改撤依据无效")
            ticket = old.ticket
            filled = old.filled
        state = "canceled" if c.op == "cancel" else "working"
        report = Report(
            ref=c.ref,
            ticket=ticket,
            side=c.side,
            symbol=c.symbol,
            kind=c.kind,
            tif=c.tif,
            quantity=c.quantity,
            price=c.price,
            filled=filled,
            state=state,
            at=at,
        )
        self.save([("action", c), ("report", report)], at)

    def match(self, quotes, at):
        """同一包中的不同证券独立撮合，整包只发布一次已同步快照。"""
        if not quotes or len(quotes) != len({q.symbol for q in quotes}):
            raise ValueError("同包行情必须具有不同证券身份")
        events = [event for q in quotes for event in self._cross(q, at)]
        if events:
            self.save(events, at)

    def _cross(self, q: Quote, at):
        """每次报价先撮合在场原单，分方向按限价优先、同价按票序消耗本次深度。"""
        if q.bid_size is None or q.ask_size is None or not q.fresh(at, 10):
            raise ValueError("撮合要求两侧同批有效报价和真实数量")
        old = self.quotes.get(q.symbol)
        if old and (q.observed_at <= old.observed_at):
            if old == q:
                return []
            raise ValueError("报价事件重复或倒序")
        events = [("quote", q)]
        supply = {"buy": q.ask_size, "sell": q.bid_size}
        for r in sorted(
            self.working.values(),
            key=lambda r: -r.price if r.side == "buy" else r.price,
        ):
            if r.symbol != q.symbol or r.state != "working":
                continue
            buy = r.side == "buy"
            price = q.ask if buy else q.bid
            if r.kind == "stop":
                if r.ref not in self.triggered:
                    if price > r.price:
                        continue
                    events.append(("trigger", r.ref))
            elif price > r.price if buy else price < r.price:
                continue
            n = min(r.quantity - r.filled, supply[r.side])
            if not n:
                continue
            supply[r.side] -= n
            total = r.filled + n
            f = Fill(
                ref=r.ref,
                ticket=r.ticket,
                symbol=q.symbol,
                price=price,
                quantity=n if buy else -n,
                at=at,
                entry_id=f"{r.ticket}-{total}",
            )
            status = r.model_copy(
                update=dict(
                    filled=total,
                    state="filled" if total == r.quantity else "working",
                    at=at,
                )
            )
            events.extend(
                [
                    ("report", status),
                    ("fill", f),
                    (
                        "fee",
                        Fee(
                            entry_id=f.entry_id,
                            amount=self.fee * n,
                            currency="USD",
                            at=at,
                        ),
                    ),
                ]
            )
        return events


def serve(sock, path, account, opening, fee, create, inventory):
    """本机独立撮合进程使用有边界的数据包，连接关闭时结束。"""

    from .channel import receive, send

    with sock:
        db = Journal(path, create=create)
        try:
            venue = PaperSim(db, account, opening, fee, inventory)
            send(sock, {"identity": venue.identity, "at": venue.at})
            while True:
                try:
                    req = receive(sock)
                except EOFError:
                    return
                at = datetime.fromisoformat(req["at"])
                try:
                    proof = None
                    if "command" in req:
                        venue.submit(Command.model_validate(req["command"]), at)
                    elif "quotes" in req:
                        venue.match(
                            [Quote.model_validate(q) for q in req["quotes"]], at
                        )
                    elif "recover" in req:
                        query = req["recover"]
                        refs = set(query["refs"])
                        rows = [
                            venue.reports[ref]
                            for ref in sorted(refs)
                            if ref in venue.reports
                        ]
                        ids = {
                            f.entry_id
                            for f in venue.executions
                            if isinstance(f, Fill) and f.ref in refs
                        }
                        venue.updates.extend(rows)
                        venue.updates.extend(
                            f for f in venue.executions if f.entry_id in ids
                        )
                        absent = []
                        for item in query["pending"]:
                            c = Command.model_validate(item)
                            if c.action not in venue.actions:
                                absent.append(c.action)
                            elif c != venue.actions[c.action]:
                                raise ValueError("模拟撮合原件与待核委托不同")
                        proof = dict(
                            sequence=db.sequence,
                            digest=db.digest.hex(),
                            recovered_batches=db.recovered,
                            absent=absent,
                            quotes=list(venue.quotes.values()),
                        )
                    elif "open" in req and create and not db.sequence:
                        venue.save([], at)
                    elif "read" not in req:
                        raise ValueError("未知模拟券商指令")
                    send(
                        sock,
                        dict(
                            quotes=req.get("quotes", []),
                            proof=proof,
                            facts=venue.collect(),
                            snapshot=venue.snapshot(at),
                        ),
                    )
                except Refused as ex:
                    send(sock, dict(refused=str(ex)))
        finally:
            db.close()


class PaperLink:
    """账户只经此连接与独立本地撮合进程通信。"""

    capabilities = CAPABILITIES

    def __init__(self, sock, identity, clock):
        """先确认对端账本所属，再接受回报。"""
        from .channel import receive

        self.sock = sock
        hello = receive(sock)
        self.identity = tuple(hello["identity"])
        self.last_at = datetime.fromisoformat(hello["at"]) if hello["at"] else None
        if self.identity != identity:
            raise PermissionError("本地撮合账户错配")
        self.clock = clock
        self.batch = []

    def refresh(self, a):
        """只核未结原票。仅撮合方完整日志能证明本地动作未生效。"""
        refs = a.unsettled | {f.ref for k, f in a.fills.items() if k not in a.fees}
        pending = [o.pending for o in a.working() if o.pending]
        ns, facts, snap = self.read(recover=dict(refs=sorted(refs), pending=pending))
        a.mark(ns)
        a.record("observation", venue=self.proof)
        for action in self.proof["absent"]:
            a.record("unwritten", action=action, reason="venue_absent")
        for row in self.proof["quotes"]:
            a.receive(Quote.model_validate(row))
        return ns, facts, snap

    def read(self, **request):
        """接收单次命令的完整已提交结果。"""
        from .channel import incoming, send

        if request:
            send(self.sock, dict(at=self.clock(), **request))
        ns, msg = incoming(self.sock)
        if "refused" in msg:
            raise Refused(msg["refused"])
        self.proof = msg["proof"]
        facts = [Quote.model_validate(q) for q in msg["quotes"]]
        for row in msg["facts"]:
            cls = Report if "state" in row else Fill if "quantity" in row else Fee
            facts.append(cls.model_validate(row))
        return ns, facts, Snapshot.model_validate(msg["snapshot"])

    def write(self, c, gate, wire):
        """发出后记录真实套接字写出，收到回报后由账户独立处理。"""
        data = to_json(dict(at=self.clock(), command=c))
        gate()
        if self.sock.send(data) != len(data):
            raise OSError("模拟指令写出不完整")
        wire()
        self.batch.append(self.read())
