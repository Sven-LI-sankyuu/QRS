"""从同一账户完整快照核对订单条款与逐笔，禁止用可重用的短票单独认领成交。"""

from decimal import Decimal

from qrs.brokers.contracts import BrokerOrderStatus


def effective_status(terms, report):
    """同一份条款的状态只受较新否决约束。无条款的消息不能提升受理级别。"""
    status = terms["status"]
    if not report or report["sequence"] <= terms["sequence"]:
        return status
    if report["status"] in {"PendingCancel", "PendingSubmit", "ApiPending"}:
        return report["status"]
    if status in {"Submitted", "PreSubmitted"}:
        if report["status"] in {
            "Cancelled",
            "ApiCancelled",
            "Inactive",
            "Rejected",
            "Filled",
        }:
            return report["status"]
        if (
            report["status"] not in {"Submitted", "PreSubmitted"}
            or report["filled_quantity"] + report["remaining_quantity"]
            != terms["quantity"]
        ):
            return "unconfirmed"
    return status


def matches(row, request, con_id, *, completed=False):
    """完结回报数量为零只能用于后续独立核销，不能视为零股成交。"""
    return (
        row["contract"]["conId"] == con_id
        and row["action"].lower() == request.side
        and row["order_type"]
        == {"limit": "LMT", "market": "MKT", "stop": "STP"}[request.order_type]
        and row["time_in_force"].lower() == request.time_in_force
        and (
            Decimal(str(row["quantity"])) == request.quantity
            or (completed and row["quantity"] == 0)
        )
        and all(
            getattr(request, k) is None or Decimal(str(row[k])) == getattr(request, k)
            for k in ("limit_price", "stop_price")
        )
    )


def confirmed_change(snapshot, request, original, client, con_id):
    """改单沿用原引用。必须唯一匹配新条款、原永久编号及完整逐笔，旧条款与缺行均不推断。"""
    ticket = original["order_id"]
    if (
        request.replaces_order_id != f"{client}:{ticket}"
        or original["client_id"] != client
        or original["contract"]["conId"] != con_id
        or original["perm_id"] <= 0
        or not request.original_client_id
        or original["order_ref"] != request.original_client_id
        or original["status"] not in {"PreSubmitted", "Submitted"}
        or matches(original, request, con_id)
    ):
        raise ValueError("IBKR 原票证据与请求不符或条款不可区分")
    rows = [
        row
        for name in ("open_orders", "completed_orders")
        for row in snapshot.get(name, ())
        if row["client_id"] == client
        and (row["order_id"] == ticket or row["order_ref"] == original["order_ref"])
    ]
    if len(rows) != 1:
        return None
    row = rows[0]
    if (
        row["perm_id"] != original["perm_id"]
        or row["order_ref"] != original["order_ref"]
        or row["order_id"] != ticket
        or row.get("outside_regular_hours") is not False
        or not matches(row, request, con_id)
    ):
        return None
    result = lookup(snapshot, request, client, con_id, ticket=ticket)
    if result is not None and result.filled_quantity < Decimal(
        str(original["quantity"])
    ) - Decimal(str(original["remaining_quantity"])):
        raise ValueError("IBKR 修改后累计成交倒退")
    return result


def lookup(snapshot, request, client, con_id, *, ticket=None):
    """只采用同引用、同永久编号和同合约的证据，未找到不代表被拒。"""
    root = request.original_client_id or request.client_order_id
    rows = [
        (row, done)
        for done, key in enumerate(("open_orders", "completed_orders"))
        for row in snapshot.get(key, ())
        if row.get("order_ref") == root and row["client_id"] == client
    ]
    facts = [
        e
        for e in snapshot.get("executions", ())
        if e.get("order_ref") == root and e["client_id"] == client
    ]
    if not rows and not facts:
        return None
    ids = {r["order_id"] for r in [*(v for v, _ in rows), *facts] if r["order_id"] > 0}
    permanent = {
        r["perm_id"] for r in [*(v for v, _ in rows), *facts] if r.get("perm_id", 0) > 0
    }
    if (
        len(ids) != 1
        or len(rows) > 1
        or len(permanent) > 1
        or ticket is not None
        and ids != {ticket}
    ):
        raise ValueError("IBKR 原票身份或永久编号冲突")
    if not permanent:
        return None
    executions = {}
    for item in facts:
        if not item.get("exec_id") or item.get("perm_id", 0) <= 0:
            return None
        if (
            item["contract"]["conId"] != con_id
            or item["side"] != {"buy": "BOT", "sell": "SLD"}[request.side]
            or executions.setdefault(item["exec_id"], item) != item
            or Decimal(str(item["quantity"])) <= 0
        ):
            raise ValueError("IBKR 原票逐笔冲突")
    filled = sum((Decimal(str(v["quantity"])) for v in executions.values()), Decimal(0))
    if filled > request.quantity:
        raise ValueError("IBKR 原票超量成交")
    if rows:
        row, done = rows[0]
        if row.get("perm_id", 0) <= 0 or not matches(
            row, request, con_id, completed=done
        ):
            raise ValueError("IBKR 原票条款或永久编号未确认")
        status = row["status"]
        if done:
            if status == "Filled" and filled == request.quantity:
                state = "filled"
            elif (
                status in {"Cancelled", "ApiCancelled"}
                and row.get("filled_quantity") is not None
                and Decimal(str(row["filled_quantity"])) == filled
            ):
                state = "canceled"
            else:
                return None
        else:
            if (
                status not in {"PreSubmitted", "Submitted"}
                or Decimal(str(row["remaining_quantity"])) != request.quantity - filled
            ):
                return None
            state = "partially_filled" if filled else "open"
    elif filled == request.quantity and not request.replaces_order_id:
        state, status = "filled", "verified_executions"
    else:
        return None
    return BrokerOrderStatus(
        order_id=f"{client}:{next(iter(ids))}",
        request=request,
        state=state,
        filled_quantity=filled,
        broker_status=status,
    )
