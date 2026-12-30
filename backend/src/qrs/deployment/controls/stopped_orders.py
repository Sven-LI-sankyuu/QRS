"""根据原批准核销已中断模拟运行的实际成交，只在核平后构造目标发布的首个状态。"""

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal

from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
from qrs.brokers.orders.identity import OrderBook
from qrs.brokers.orders.intent import OrderIntent
from qrs.brokers.orders.working import WorkingInstructions
from qrs.brokers.risk.stop import control_chain

from .protected_handoff import _local_cancellation, check_tickets, required, verify_stop
from .stopped_session import closing_history, sender
from .strategy_handoff import digest


def check_controls(db, target, approval, plan):
    """只允许原任务预告的收尾变化。多一次停止或先恢复后停止都拒绝。"""
    prep = approval["preparation"]
    prefix = approval["binding"]["sequence"]
    sender(db, target, plan.release)
    verify_stop(db, prefix + len(prep["closing_events"]))
    chain = control_chain(db)
    required(
        digest([raw for _, _, raw in chain[:prefix]]) == prep["controls"]
        and [r.reason for _, r, _ in chain[prefix:]] == prep["closing_events"]
        and all(r.operator == "system" for _, r, _ in chain[prefix:])
        and closing_history(db, plan) == prep["history"],
        "准备后控制链、申请、撤销或原始账本变化",
    )


def fresh_positions(fresh, prep, plan, account, entries, now):
    """按币种核对原仓与已结清逐笔。现金只接受账户四位小数显示的两端舍入。"""
    observed = datetime.fromisoformat(fresh["account"]["observed_at"])
    actual = {p["symbol"]: Decimal(p["quantity"]) for p in fresh["positions"]}
    expected = {s: Decimal(n) for s, n in prep["positions"].items() if s != plan.symbol}
    required(
        fresh["account"]["account_id"] == account
        and fresh["positions_complete"] is True
        and not fresh["open_orders"]
        and len(actual) == len(fresh["positions"])
        and actual == expected
        and timedelta(0) <= now - observed < timedelta(seconds=60)
        and observed >= datetime.fromisoformat(prep["terms"]["opened"])
        and Decimal(fresh["account"]["equity"]) > 0,
        "新整户观察的账户、底仓、余仓、挂单或时点不符",
    )
    cash = {k: Decimal(n) for k, n in prep["cash"].items()}
    current = {k: Decimal(n) for k, n in fresh["account"]["cash_by_currency"].items()}
    rows = [e for e in entries if e.client_order_id == plan.client]
    required(
        rows and all(e.currency == "USD" and e.occurred_at <= observed for e in rows),
        "退出流水非同币种或晚于整户观察",
    )
    cash["USD"] += sum(e.cash_amount for e in rows)
    required(cash.keys() == current.keys(), "现金币种集合不符")
    difference = {k: current[k] - cash[k] for k in cash}
    required(
        all(
            abs(delta) <= (Decimal("0.0001") if k == "USD" else 0)
            for k, delta in difference.items()
        ),
        "逐笔现金与分币种余额不符",
    )
    return {k: str(v) for k, v in difference.items()}


def retained_positions(prep, plan, target, template, symbols):
    """仅接管两端都明示为整户底仓且已逐股核对的持仓。"""
    allowed = set(target.risk_limits.allocation_excluded_symbols)
    exempt = set(getattr(template, "unprotected_symbols", ()))
    retained = {}
    for symbol, value in prep["positions"].items():
        if symbol == plan.symbol:
            continue
        quantity = Decimal(value)
        contract = symbol + ".SMART"
        required(
            symbol in allowed
            and symbol in exempt
            and contract in symbols
            and quantity > 0
            and quantity == int(quantity),
            "底仓合约、数量或策略豁免范围不符",
        )
        retained[contract] = int(quantity)
    return retained


def complete_entries(db, book, tickets):
    """完整核销每张原票、每次逐笔及独立费用，不以票面终态代替实际分笔。"""
    all_rows = [
        BrokerStatementEntry.model_validate_json(body)
        for (body,) in db.execute(
            "SELECT body FROM broker_statement_entries ORDER BY id"
        )
    ]
    fills, fees, progress = {}, {}, {}
    for ticket, status in tickets.items():
        req = status.request
        client = book.resolve(ticket, req)
        matched = list(book.fills(all_rows, client))
        required(
            status.order_id == ticket
            and (
                _local_cancellation(status)
                or (status.state == "filled" and status.filled_quantity == req.quantity)
            )
            and sum(abs(t.quantity) for t in matched) == status.filled_quantity,
            "原单未终结或逐笔成交与条款不一致",
        )
        for fill in matched:
            required(
                fill.symbol == req.symbol
                and fill.quantity == int(fill.quantity)
                and fill.entry_id not in fills
                and fill.client_order_id == client
                and fill.price
                and fill.price > 0
                and fill.commission is None
                and fill.currency == "USD"
                and fill.cash_amount == -fill.quantity * fill.price
                and ((fill.quantity > 0) if req.side == "buy" else (fill.quantity < 0)),
                "原票成交身份、股数、金额或方向不符",
            )
            fee_rows = [
                r
                for r in all_rows
                if r.kind == "fee" and r.linked_entry_id == fill.entry_id
            ]
            required(len(fee_rows) == 1, "逐笔费用尚未到齐或重复")
            (fee,) = fee_rows
            required(
                fee.order_id == ticket
                and fee.client_order_id == client
                and fee.currency == "USD"
                and fee.commission is not None
                and fee.cash_amount == -fee.commission
                and fee.entry_id not in fees,
                "手续费与原始成交冲突",
            )
            fills[fill.entry_id] = fill
            fees[fee.entry_id] = fee
            progress[fill.entry_id] = [
                ticket,
                client,
                str(fill.quantity),
                str(fill.price),
            ]
    clients = {book.resolve(k, v.request) for k, v in tickets.items()}
    required(
        {e.entry_id for e in all_rows if e.client_order_id in clients}
        == fills.keys() | fees.keys(),
        "存在未核销的同票流水",
    )
    return fills, fees, progress


def reconciled_checkpoint(
    db,
    *,
    cp,
    prep,
    plan,
    target,
    identity,
    factory,
    now,
    claimed,
    status_query,
    fresh,
    reviewed_at=None,
):
    """只从已登记的原单和唯一退出推导新状态。保留旧动作身份，绝不执行旧意图。"""
    book = OrderBook(db)
    working = WorkingInstructions(cp["instructions"])
    required(
        working.intents.keys() - working.done.keys() - working.retired == {plan.blocked}
        and plan.blocked not in book.actions
        and plan.client in book.actions
        and plan.client not in working.intents
        and not cp.get("input_reference")
        and cp["release"] == plan.release
        and cp["tickets"].keys() == working.current.keys(),
        "原始指令身份或停机未决不符",
    )
    sale = book.actions[plan.client]
    req = sale.request
    required(
        sale.order_id not in cp["tickets"]
        and req.client_order_id == plan.client
        and req.symbol == plan.symbol
        and req.order_type == "market"
        and req.reduce_only
        and req.side == "sell"
        and req.time_in_force == "day"
        and req.quantity == plan.quantity
        and req.condition is None
        and not req.replaces_order_id
        and req.submit_before
        and datetime.fromisoformat(prep["terms"]["opened"])
        <= claimed
        < req.submit_before
        <= datetime.fromisoformat(prep["terms"]["closed"]),
        "原任务请求条款、数量或领取时间不符",
    )
    tickets = {}
    original = {
        k: BrokerOrderStatus.model_validate(v) for k, v in cp["tickets"].items()
    }
    for ticket, prior in {**original, sale.order_id: sale}.items():
        current = (
            prior if _local_cancellation(prior) else status_query(ticket, prior.request)
        )
        required(
            current.request == prior.request
            and current.order_id == ticket
            and current.filled_quantity >= prior.filled_quantity
            and (
                prior.state not in {"filled", "canceled", "rejected"}
                or (
                    current.state == prior.state
                    and current.filled_quantity == prior.filled_quantity
                )
            ),
            "券商原票身份、方向或累计成交倒退",
        )
        tickets[ticket] = current
    fills, fees, progress = complete_entries(db, book, tickets)
    required(
        set(cp["fills"]) <= fills.keys()
        and set(cp["fees"]) <= fees.keys()
        and all(
            claimed.replace(microsecond=0) <= row.occurred_at <= now
            for row in fills.values()
            if row.client_order_id == plan.client
        ),
        "原消费水位或领取后的逐笔时刻冲突",
    )
    entries = [e for k, e in fills.items() if k not in cp["fills"]]
    entries.extend(e for k, e in fees.items() if k not in cp["fees"])
    delta = fresh_positions(fresh, prep, plan, target.account_digest, entries, now)
    working.retired.add(plan.blocked)
    manual = OrderIntent.model_validate(
        dict(
            req.model_dump(exclude={"submit_before"}),
            effective_at=claimed,
            expires_at=req.submit_before,
        )
    )
    working.add([manual])
    working.done[plan.client] = sale.order_id
    working.current[sale.order_id] = plan.client
    rule = factory(**target.strategy_parameters)
    converted = rule.reconcile_stopped_session(
        checkpoint=cp,
        entries=entries,
        session=prep["terms"]["session"],
        sale=tickets[sale.order_id],
        blocked=plan.blocked,
        settlement=prep["settlement"],
        now=reviewed_at or now,
    )
    rule.load_state(converted)
    variables = deepcopy(cp["variables"])
    for e in entries:
        if e.kind == "fill":
            symbol = e.symbol + ".SMART"
            required(
                symbol in cp["symbols"] and e.quantity < 0, "存在未审批新增股数或合约"
            )
            left = Decimal(str(variables["pos_data"][symbol])) + e.quantity
            required(left >= 0, "停机逐笔超过原仓")
            variables["pos_data"][symbol] = int(left)
    required(
        not any(variables["pos_data"].values()) and not rule.required(),
        "仍有未结的策略持仓或挂单",
    )
    retained = retained_positions(
        prep, plan, target, factory.vnpy_template(), cp["symbols"]
    )
    variables["pos_data"].update(retained)
    variables.update(rule_state=converted, target_data={})
    state = dict(
        release=target.release_id,
        runtime_identity=identity,
        symbols=cp["symbols"],
        variables=variables,
        input_reference=None,
        last_bar=cp["last_bar"],
        tickets={k: r.model_dump(mode="json") for k, r in tickets.items()},
        instructions=working.snapshot(),
        fills=sorted(fills),
        fees=sorted(fees),
        fill_progress=progress,
    )
    check_tickets(db, state)
    return state, dict(
        sale=sale.order_id,
        blocked=plan.blocked,
        retained=retained,
        cash_difference=delta,
        entries=[e.model_dump(mode="json") for e in entries],
        result=rule.session_settlement(prep["settlement"]["session"]),
    )
