"""从账户原件归集未结责任。策略仓位、在途上限与已确认保护量均可通过重放重建。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from .contracts import Command, Contract, Fee, Fill, Key, Money, Report, Shares, Symbol


class Adoption(Contract):
    """首次接管须逐仓指定归属，带保护时另核实原票和可控范围。"""

    owner: Key
    symbol: Symbol
    quantity: Shares
    role: Literal["base", "strategy", "manual"]
    protect_at: Money | None = None
    stop: Report | None = None
    control_verified: bool = False


@dataclass
class Exposure:
    """同一策略和证券托管相同的止损约定。撤权、缺口和真实余量分开保存。"""

    owner: str
    symbol: str
    role: str
    qty: int = 0
    stop: Decimal | None = None
    revoked: bool = False
    gap_at: datetime | None = None
    gap_ns: int | None = None
    gap_boot: str | None = None
    gap_qty: int = 0
    gap_deadline: datetime | None = None
    unwritten: Command | None = None
    failures: int = 0
    retry_at: datetime | None = None
    age: float = 0
    seconds: float | None = None
    send_seconds: float | None = None
    max_order: Decimal | None = None
    allow_stop_raise: bool = False
    basis: str = "baseline"

    def recheck(self, command):
        """仅确定未发的同一首挂可沿用原票。权限修订与本次重验动作各自留痕。"""
        prior = self.unwritten
        if (
            prior
            and prior.model_copy(
                update=dict(
                    action=command.action,
                    epoch=command.epoch,
                    ref=command.ref,
                    ticket=command.ticket,
                )
            )
            == command
        ):
            return prior

    def send_before(self, since):
        """按原仓授权约束首挂、补量与缩量。换版和重新核账均不改变起点。"""
        return since + timedelta(seconds=self.send_seconds or self.seconds)

    def protection_timeout(self, now):
        """写出预算耗尽时仍无足额确认，限制账户继续开仓，保留原仓处置权限。"""
        return bool(self.gap_qty and now >= self.send_before(self.gap_at))


@dataclass
class Original:
    """一张券商原票的证据引用。保留每次修改依据，用最大可能余量防止重复出售。"""

    initial: Command
    pending: Command | None = None
    report: Report | None = None
    filled: int = 0
    ticket: str | None = None
    broker_ref: str | None = None
    terms: list[Command] = field(default_factory=list)
    aborted: bool = False
    fee_reserve: Decimal = Decimal(0)
    expiry_failures: int = 0
    retry_cancel_at: datetime | None = None
    verification: Literal["filled", "terminal", "terms"] | None = None
    uncertain_at: datetime | None = None

    def __post_init__(self):
        """第一条写前记录起即占用，直到收到能唯一核对的结果。"""
        self.pending = self.initial
        self.ticket = self.initial.ticket
        self.terms.append(self.initial)

    @property
    def owner(self):
        """所有改撤与逐笔继承原归属。"""
        return self.initial.owner

    @property
    def symbol(self):
        """原票无法换合约。"""
        return self.initial.symbol

    @property
    def terminal(self):
        """单独识别券商终态。"""
        return self.report is not None and self.report.state in {
            "filled",
            "canceled",
            "rejected",
        }

    @property
    def confirming(self):
        """等待核实期间保留最坏占用，停止计算有效保护。"""
        return self.verification is not None

    @property
    def settled(self):
        """零成交撤拒能释放占用，终态先到须等最后一笔。"""
        return self.aborted or (
            self.terminal
            and not self.confirming
            and self.filled == self.report.filled
            and self.pending is None
        )

    @property
    def reserved(self):
        """改撤未决时，新旧数量按较坏值占用。"""
        if self.settled:
            return 0
        if self.confirming:
            # 回报不完整或相互矛盾，保留这张票曾经获准的最大剩余量。
            return max(0, max(c.quantity for c in self.terms) - self.filled)
        if self.terminal:
            return max(0, self.report.filled - self.filled)
        total = self.report.quantity if self.report else self.initial.quantity
        if self.pending is not None:
            total = max(total, self.pending.quantity)
        return max(0, total - self.filled)

    def confirmed_stop(self, checking=None):
        """覆盖和同票改撤共用一份核实条件。写前只豁免本次尚未发送的修改。"""
        r = self.report
        return (
            self.initial.kind == "stop"
            and (self.pending is None or self.pending is checking)
            and not self.confirming
            and r is not None
            and not r.trigger_mismatch
            and r.state == "working"
            and r.filled == self.filled
        )

    @property
    def coverage(self):
        """未决改撤始终占用可能卖量，独立确认后再计保护。"""
        return self.reserved if self.confirmed_stop() else 0

    def bind(self, ticket, broker_ref=None):
        """同票查单、修改、迟到成交始终核实同一个券商编号。"""
        if self.ticket is not None and self.ticket != ticket:
            raise ValueError("客户引用指向不同原票")
        if self.broker_ref and self.broker_ref != broker_ref:
            raise ValueError("原票的券商永久编号改变")
        self.broker_ref = broker_ref
        self.ticket = ticket

    def same_report(self, r: Report):
        """已核实原票身份后，比较影响策略的实际条款与进度。"""
        old = self.report
        return old is not None and (
            r.filled,
            r.state,
            r.price,
            r.quantity,
            r.trigger_mismatch,
        ) == (old.filled, old.state, old.price, old.quantity, old.trigger_mismatch)

    def validate_terms(self, r: Report):
        """先核对原票身份和授权条款，拒绝后的附加回报也须满足。"""
        c = self.initial
        if r.ref != c.ref:
            raise ValueError("原票引用不符")
        if (r.symbol, r.side, r.kind, r.tif) != (c.symbol, c.side, c.kind, c.tif):
            raise ValueError("原票合约、方向、类型或有效期错误")
        if self.ticket is not None and r.ticket != self.ticket:
            raise ValueError("原票编号冲突")
        if self.broker_ref and self.broker_ref != r.broker_ref:
            raise ValueError("原票的券商永久编号改变")
        if not any(r.price == x.price and r.quantity == x.quantity for x in self.terms):
            raise ValueError("未授权的订单条款")

    def accepts(self, r: Report):
        """当前修订未获证实时，旧票回放不能证明改量成功。"""
        self.validate_terms(r)
        if self.aborted:
            raise ValueError("已确认未生效的写入出现了券商原票")
        if self.uncertain_at and r.at < self.uncertain_at and r.state != "filled":
            return False
        if self.verification == "terminal" and r.state not in {
            "filled",
            "canceled",
            "rejected",
        }:
            return False
        if self.verification == "filled" and r.state != "filled":
            if r.state in {"canceled", "rejected"}:
                raise ValueError("待核成交与撤拒终态冲突")
            return False
        if self.report:
            old = self.report
            if r.filled < old.filled or (
                self.terminal and r.state not in {"filled", "canceled"}
            ):
                return False
            if (
                r.at < old.at
                and r.filled == old.filled
                and r.state not in {"filled", "canceled", "rejected"}
            ):
                return False
            if self.same_report(r):
                return self.verification == "terms" and r.at >= old.at
            if old.state in {"working", "canceling"} and r.state == "pending":
                return False
            if (
                old.state == "canceling"
                and r.state == "working"
                and r.filled == old.filled
            ):
                return False
            if (
                (r.quantity, r.price) != (old.quantity, old.price)
                and not (
                    self.pending
                    and (r.quantity, r.price)
                    == (self.pending.quantity, self.pending.price)
                )
                and r.state not in {"filled", "canceled"}
            ):
                return False
        return True

    def acknowledge(self, r: Report):
        """受理、逐笔和撤单分开核对，待激活的止损仍有缺口。"""
        self.bind(r.ticket, r.broker_ref)
        self.report = r
        self.verification = None
        self.uncertain_at = None
        p = self.pending
        if p and (
            self.terminal
            or (
                p.op != "cancel"
                and r.state == "working"
                and r.quantity == p.quantity
                and r.price == p.price
            )
        ):
            self.pending = None

    def check_fill(self, f: Fill):
        """验证新逐笔。不使用订单终态反推成交。"""
        order = self.initial
        if (
            f.symbol != self.symbol
            or (f.order_source is not None and f.order_source != order.source)
            or not f.quantity
            or (f.quantity > 0) != (order.side == "buy")
            or (self.ticket and f.ticket != self.ticket)
            or (self.broker_ref and self.broker_ref != f.broker_ref)
            or self.filled + abs(f.quantity) > max(c.quantity for c in self.terms)
            or self.aborted
        ):
            raise ValueError("逐笔与原票冲突")
        if order.kind == "limit" and ((f.price - order.price) * f.quantity) > 0:
            raise ValueError("成交价越过限价")


@dataclass
class Feedback:
    """每个归属有独立的持久回报序列和消费水位。"""

    items: list[Fill | Report | Fee] = field(default_factory=list)
    received: list[tuple[str | None, int | None]] = field(default_factory=list)
    cursor: int = 0
    state: dict | None = None
    last_input: str | None = None
    release: str | None = None
