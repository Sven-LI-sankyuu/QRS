"""盈透原生订单、逐笔与费用回调。条款、累计成交和永久编号分别核实，按客户引用恢复。"""

from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from ibapi.common import UNSET_DECIMAL

from .contracts import Fee, Fill, Report

# 此路径核实盈透默认触发设置。交易所实际如何触发须另取成交证据。
DEFAULT_STOP_TRIGGER = 0

STATES = {
    "PendingSubmit": "pending",
    "ApiPending": "pending",
    "Submitted": "working",
    "PreSubmitted": "working",
    "PendingCancel": "canceling",
    "PreCancelled": "canceling",
    "ApiCancelled": "canceled",
    "Cancelled": "canceled",
    "Inactive": "inactive",
    # 警告本身无法证明订单有效，也无法释放余量。保留原始警告并由账户停单核实。
    "WarnState": "inactive",
    "Filled": "filled",
}


def stamp(value):
    """只使用协议明示的时区。带短横线的紧凑格式是盈透的 UTC 表示。"""
    if len(value) == 17 and value[8] == "-":
        return datetime.strptime(value, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
    day, clock, zone = value.split()
    return (
        datetime.strptime(day + " " + clock, "%Y%m%d %H:%M:%S")
        .replace(tzinfo=ZoneInfo(zone))
        .astimezone(UTC)
    )


def number(n):
    """仅交易整数股，协议空值不能记作零股。"""
    if n in (None, UNSET_DECIMAL) or n < 0 or n != int(n):
        raise ValueError("盈透股数缺失、负数或非整数")
    return int(n)


def instrument(c):
    """保存与报价或成交绑定的实际证券。"""
    return dict(
        symbol=c.symbol,
        sec_type=c.secType,
        con_id=c.conId,
        exchange=c.exchange,
        currency=c.currency,
    )


def original(event, account):
    """保留回报原始条款。账户仅保留已核实身份，不复制明文号码。"""
    completed = event.name == "completedOrder"
    contract, order, state = event.args[-3:]
    if order.account != account:
        raise PermissionError("盈透原票账户不符")
    order_id = order.orderId if completed else event.args[0]
    return dict(
        ticket=f"{order.clientId}:{order_id}",
        client=order.clientId,
        order=order_id,
        perm=order.permId,
        ref=order.orderRef,
        contract=instrument(contract),
        action=order.action,
        kind=order.orderType,
        tif=order.tif,
        good_till=order.goodTillDate,
        quantity=order.totalQuantity,
        filled=order.filledQuantity,
        status=state.status,
        outside=order.outsideRth,
        parent=order.parentId,
        limit=order.lmtPrice,
        trigger=order.auxPrice,
        trigger_method=order.triggerMethod,
        completed=completed,
        ns=event.ns,
        at=event.at,
    )


def progress(event):
    """无账户名的状态回报只有在永久编号与条款配对后才能使用。"""
    oid, status, filled, remaining, avg, perm, parent, last, client, held, cap = (
        event.args
    )
    return dict(
        ticket=f"{client}:{oid}",
        status=status,
        filled=filled,
        remaining=remaining,
        average=avg,
        perm=perm,
        parent=parent,
        last=last,
        client=client,
        why_held=held,
        cap=cap,
        ns=event.ns,
        at=event.at,
    )


def trade(event, account):
    """正负方向由实际执行的方向决定，逐笔身份独立于回读请求编号。"""
    req, c, x = event.args
    if x.acctNumber != account:
        raise PermissionError("盈透成交账户不符")
    return dict(
        request=req,
        entry=x.execId,
        ref=x.orderRef,
        order=x.orderId,
        ticket=f"{x.clientId}:{x.orderId}",
        perm=x.permId,
        client=x.clientId,
        contract=instrument(c),
        time=x.time,
        venue=x.exchange,
        side=x.side,
        quantity=x.shares,
        price=x.price,
        average=x.avgPrice,
        cumulative=x.cumQty,
        ns=event.ns,
        at=event.at,
    )


def commission(event):
    """保留逐笔对应、币种和券商报告的费用原值。"""
    (r,) = event.args
    return dict(
        entry=r.execId,
        amount=r.commissionAndFees,
        currency=r.currency,
        ns=event.ns,
        at=event.at,
        realized=r.realizedPNL,
    )


class Terms:
    """仅保存网关核验需要的条款与状态。不计算账户仓位、资金、保护或授权。"""

    def __init__(self, gateway):
        """身份取自单次握手前已冻结的合约表和客户号。"""
        self.g = gateway
        self.terms = {}
        self.status = {}
        self.bindings = {}
        self.executions = {}

    def correction(self, entry, *, record=True):
        """末段数字变化标识单腿股票更正。写前查看只读取已登记的原编号。"""
        base, _, revision = entry.rpartition(".")
        if base and revision.isascii() and revision.isdigit():
            prior = self.executions.get(base)
            if prior is None and record:
                self.executions[base] = entry
            elif prior != entry:
                return prior
        return None

    def bind(self, row, prior=None):
        """已入账逐笔用当时核实的合约。新逐笔或原票仍须匹配当前合约表。"""
        c = row["contract"]
        if prior is not None and any(
            row[k] != prior[k]
            for k in ("entry", "ref", "ticket", "client", "order", "perm")
        ):
            raise ValueError("同一逐笔对应不同原票")
        expected = (
            prior["contract"]["con_id"]
            if prior is not None
            else self.g.contracts.get(c["symbol"])
        )
        if (
            c["sec_type"] != "STK"
            or c["currency"] != "USD"
            or expected != c["con_id"]
            or prior is not None
            and prior["contract"]["symbol"] != c["symbol"]
        ):
            raise ValueError("盈透合约身份、币种或单位不符")
        if (
            row["client"] != self.g.client_id
            or row["order"] < 0
            or not row["ref"]
            or row["perm"] <= 0
        ):
            raise PermissionError("盈透客户号、永久编号或原始引用未核实")
        binding = (row["ticket"], row["perm"], c["con_id"])
        if self.bindings.setdefault(row["ref"], binding) != binding:
            raise ValueError("相同引用对应不同原票")

    def completed_basis(self, row, order, receipts=()):
        """缺客户号或单号时，只认已核实的永久编号。引用相同本身不能证明原票身份。"""
        if row["client"] and row["order"]:
            return None
        if not order or not order.ticket or order.initial.ref != row["ref"]:
            return None
        client, number = map(int, order.ticket.split(":"))
        perm = row["perm"]
        if (
            perm <= 0
            or client != self.g.client_id
            or row["client"] not in (0, client)
            or row["order"] not in (0, number)
            or order.broker_ref
            and order.broker_ref != str(perm)
        ):
            raise ValueError("已结束单与已知原票身份冲突")
        if order.broker_ref:
            return "ledger", row
        if not receipts and (status := self.status.get(order.ticket)):
            receipts = (status,)
        for evidence in receipts:
            if evidence["ticket"] != order.ticket or evidence["perm"] != perm:
                continue
            if "entry" in evidence:
                if (
                    evidence["ref"] == row["ref"]
                    and evidence["contract"]["con_id"] == row["contract"]["con_id"]
                ):
                    return "execDetails", evidence
            elif (
                evidence["client"] == client
                and not evidence["parent"]
                and evidence["status"] in STATES
                and evidence["status"] != "WarnState"
            ):
                return "orderStatus", evidence
        return None

    @staticmethod
    def _same_total(total, filled, remaining, state):
        """撤单过渡状态可报零余量。潜在成交仍按原总量减去已核累计量计算。"""
        return remaining == total - filled or (
            state == "canceling" and remaining == 0 and filled <= total
        )

    def matches_previous(self, row, order):
        """条款尚未重现时，只核对同一原票、同一累计量的在场与撤单过渡状态。"""
        prior = order.report
        state = STATES[row["status"]]
        return (
            prior is not None
            and prior.state in {"working", "canceling"}
            and order.verification in (None, "terms")
            and (order.pending is None or order.pending.op == "cancel")
            and state in {"working", "canceling"}
            and row["client"] == self.g.client_id
            and row["ticket"] == prior.ticket
            and str(row["perm"]) == prior.broker_ref
            and not row["parent"]
            and row["filled"] == prior.filled == order.filled
            and prior.quantity - prior.filled == order.reserved
            and self._same_total(prior.quantity, prior.filled, row["remaining"], state)
        )

    def update(self, row, order=None, basis=None):
        """已结束单的余量可为零。须用原始委托或同票累计成交核对原总量。"""
        ticket = row["ticket"]
        if "contract" in row:
            if row["perm"] <= 0 and not row["completed"]:
                return None
            if row["completed"] and not (row["client"] and row["order"]):
                basis = basis or self.completed_basis(row, order)
                if not basis:
                    return None
                if basis[0] == "execDetails":
                    self.bind(basis[1])
                ticket = order.ticket
                client, number = map(int, ticket.split(":"))
                self.bind(dict(row, client=client, order=number, ticket=ticket))
            else:
                self.bind(row)
            if row["parent"] or row["outside"] or row["good_till"]:
                raise ValueError("附属委托、时段或有效期不在授权内")
            self.terms[ticket] = row
        else:
            if row["client"] != self.g.client_id or row["perm"] <= 0:
                return None
            prior = self.status.get(ticket)
            if prior and row["perm"] != prior["perm"]:
                raise ValueError("同票状态的永久编号改变")
            # 条款到达前保留有累计量的撤单中回报。条款齐备后由账户核对状态顺序。
            if (
                ticket not in self.terms
                and prior
                and not (order and order.report and order.report.state == "canceling")
                and STATES[prior["status"]] == "canceling"
                and STATES[row["status"]] in {"working", "pending"}
                and prior["filled"] not in (None, UNSET_DECIMAL)
                and prior["remaining"] not in (None, UNSET_DECIMAL)
                and prior["filled"] == row["filled"]
            ):
                return None
            self.status[ticket] = row
        pair = self.match(row, order.initial if order else None, ticket=ticket)
        if basis and pair:
            source, original = basis
            pair[1]["identity_source"] = source
            if source == "execDetails":
                pair[1]["identity_execution"] = original
            elif source == "orderStatus" and original is not pair[1]["status"]:
                pair[1]["identity_status"] = original
        return pair

    def match(self, row, initial, *, ticket=None):
        """用待核回报和另半份已知条款试算原票。写前复核时保留队列与已确认状态。"""
        ticket = ticket or row["ticket"]
        r = row if "contract" in row else self.terms.get(ticket)
        if not r:
            return None
        status = self.status.get(ticket) if "contract" in row else row
        if status and (r["perm"] != status["perm"] or status["parent"]):
            raise ValueError("状态与原票绑定不同")
        state = STATES[r["status"]]
        total = number(r["quantity"])
        missing = (None, UNSET_DECIMAL)
        complete_status = (
            status
            and status["filled"] not in missing
            and status["remaining"] not in missing
        )
        if r["completed"]:
            if "contract" not in row and STATES[row["status"]] in {
                "filled",
                "canceled",
            }:
                # 当前输入是新的同票终态。旧的已结束单只证明条款，不能遮住更新的累计量。
                if not complete_status:
                    return None
                state = STATES[row["status"]]
                filled = number(row["filled"])
                if state == "filled" and number(row["remaining"]):
                    return None
            elif r["filled"] not in missing:
                filled = number(r["filled"])
            elif (
                complete_status
                and STATES[status["status"]] == state
                and state in {"filled", "canceled"}
            ):
                filled = number(status["filled"])
            else:
                return None
            if not total:
                if state == "filled" and filled:
                    total = filled
                elif initial and initial.ref == r["ref"] and initial.ticket == ticket:
                    total = initial.quantity
                else:
                    raise ValueError("已结束原票缺少可核对的初始数量")
        elif (
            status
            and state == "canceled"
            and STATES[status["status"]] not in {"canceled", "filled"}
        ):
            # 在场时的零累计不能证明撤单时仍然零成交。
            if r["filled"] in missing:
                return None
            filled = number(r["filled"])
        elif complete_status:
            filled = number(status["filled"])
            remaining = number(status["remaining"])
            progress = STATES[status["status"]]
            if progress != "canceled" and not self._same_total(
                total, filled, remaining, progress
            ):
                return None
            # 刚改量时旧回报不能证明新条款。终态永远不能被旧的在场状态覆盖。
            latest = (status["at"], status["ns"]) >= (r["at"], r["ns"])
            if progress == "canceling" and state in {"working", "pending"}:
                state = "canceling"
            elif (latest and state != "filled") or progress in {"canceled", "filled"}:
                state = progress
        elif not status and r["filled"] not in missing:
            filled = number(r["filled"])
        else:
            return None
        # 在场和已结束回报都可能先报全成，累计量仍停在上一笔。保留原票等足额累计。
        # 累计超过原总量属于矛盾，由原票合同明确拒绝。
        if state == "filled" and (not total or filled < total):
            return None
        kind = {"LMT": "limit", "STP": "stop"}[r["kind"]]
        report = Report(
            ref=r["ref"],
            ticket=ticket,
            broker_ref=str(r["perm"]),
            symbol=r["contract"]["symbol"],
            side={"BUY": "buy", "SELL": "sell"}[r["action"]],
            kind=kind,
            tif=r["tif"].lower(),
            quantity=total,
            filled=filled,
            trigger_mismatch=kind == "stop"
            and r["trigger_method"] != DEFAULT_STOP_TRIGGER,
            state=state,
            price=Decimal(str(r["limit" if kind == "limit" else "trigger"])),
            at=row["at"],
        )
        return report, dict(terms=r, status=status)

    def execution(self, row, prior=None):
        """逐笔可以先于完整的原单回读，按发出前已保存的客户号与票号验收。"""
        self.bind(row, prior)
        return Fill(
            ref=row["ref"],
            ticket=row["ticket"],
            entry_id=row["entry"],
            broker_ref=str(row["perm"]),
            symbol=row["contract"]["symbol"],
            price=Decimal(str(row["price"])),
            at=stamp(row["time"]),
            quantity=number(row["quantity"]) * {"BOT": 1, "SLD": -1}[row["side"]],
        )

    @staticmethod
    def fee(row):
        """费用回报没有账户，记账时须按同一逐笔核实归属。"""
        if abs(row["amount"]) >= 1e100:
            raise ValueError("盈透没有返回实际费用")
        return Fee(
            entry_id=row["entry"],
            amount=Decimal(str(row["amount"])),
            at=row["at"],
            currency=row["currency"],
        )
