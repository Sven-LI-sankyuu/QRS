"""从组合原票和已知成交推导保护缺口。仅随现有检查点记账，不持有连接和发送权限。"""

from datetime import datetime, timedelta
from decimal import Decimal

from qrs.brokers.contracts import AccountSnapshotChanged, QuoteUnavailable


def defer_unwritten(session, request, error, state):
    """只重查原身份尚未登记的补保护。每个缺口至多十二次重查，换请求也不重算时间。"""
    if not (
        isinstance(error, QuoteUnavailable)
        and error.symbol == request.symbol
        or type(error) is ValueError
        and str(error) == "stale_quote"
        or isinstance(error, AccountSnapshotChanged)
    ):
        return False
    policy = session.manifest.execution_policy
    seconds = policy.protection_recheck_seconds
    key = request.client_order_id
    gap = (state or {}).get("active", {}).get(request.symbol)
    if (
        not seconds
        or request is not getattr(session, "_protecting_request", None)
        or request.side != "sell"
        or not request.persistent_protection
        or not gap
        or key not in gap["pending"]
        or Decimal(gap["missing"]) <= 0
        or gap["possible_sales"] is None
        or Decimal(gap["possible_sales"]) != Decimal(gap["covered"])
        or gap.get("attempts", 0) >= 12
        or session.submission_phase(key) != "not_submitted"
    ):
        return False
    terms = session.session_grant["terms"]
    deadline = min(
        datetime.fromisoformat(gap["since"]) + timedelta(seconds=seconds),
        policy.protection_expires_at,
        datetime.fromisoformat(terms["closed"]),
    )
    now = session.clock.now()
    if (
        not datetime.fromisoformat(terms["opened"])
        <= now
        < min(request.submit_before, deadline)
    ):
        return False
    attempts = gap.get("attempts", 0)
    retry = now + timedelta(milliseconds=min(250 * 2**attempts, 4000))
    gap.update(
        attempts=attempts + 1,
        retry_at=min(retry, request.submit_before, deadline).isoformat(),
        retry_client=key,
        last_error=str(error),
    )
    if isinstance(error, AccountSnapshotChanged):
        gap.pop("quote_wait_since", None)
    else:
        gap["quote_wait_since"] = now.isoformat()
    return True


def remaining_sales(symbol, tickets, outstanding):
    """同票新旧版本取上界，独立卖单相加。未决改单与原票共享累计成交。"""
    remaining = {}
    for key, ticket in tickets.items():
        req = ticket.request
        if (
            req.symbol == symbol
            and req.side == "sell"
            and ticket.state in {"open", "partially_filled"}
        ):
            remaining[key] = req.quantity - ticket.filled_quantity
    for request in outstanding:
        if request.symbol != symbol or request.side != "sell":
            continue
        key = request.replaces_order_id
        if key is None:
            remaining[("pending", request.client_order_id)] = request.quantity
        elif key in remaining:
            remaining[key] = max(
                remaining[key], request.quantity - tickets[key].filled_quantity
            )
        else:
            return None
    return str(sum(remaining.values(), Decimal(0)))


def progress(previous, coverage, tickets, working, now, outstanding=()):
    """按相邻观测间的已知缺口累计股秒。更新请求不能重置起点，结束只记录一次。"""
    previous = previous or {}
    prior = previous.get("active", {})
    active, closed = {}, {}
    for row in coverage:
        if row["confirmed"]:
            continue
        symbol = row["symbol"]
        owned, covered = Decimal(row["owned"]), Decimal(row["covered"])
        gap = (
            max(Decimal(0), abs(owned) - abs(covered))
            if owned * covered >= 0
            else abs(owned)
        )
        pending = [
            obj
            for key, obj in working.intents.items()
            if obj.symbol == symbol
            and obj.persistent_protection
            and obj.action != "cancel"
            and key not in working.retired
            and key not in working.done
        ]
        active[symbol] = dict(
            **row,
            missing=str(gap),
            possible_sales=remaining_sales(symbol, tickets, outstanding),
            pending=[obj.client_order_id for obj in pending],
            submit_before=min(
                (p.expires_at.isoformat() for p in pending), default=None
            ),
        )
    if not active and not prior:
        return None
    for symbol in prior.keys() | active.keys():
        old = prior.get(symbol)
        elapsed = (
            (now - datetime.fromisoformat(old["as_of"])).total_seconds() if old else 0
        )
        if elapsed < 0:
            raise ValueError("保护观察时钟倒退")
        accumulated = (
            (
                Decimal(old["share_seconds"])
                + Decimal(old["missing"]) * Decimal(str(elapsed))
            )
            if old
            else Decimal(0)
        )
        record = dict(
            since=old["since"] if old else now.isoformat(),
            as_of=now.isoformat(),
            share_seconds=str(accumulated),
        )
        if old and old.get("attempts"):
            record.update(attempts=old["attempts"], last_error=old["last_error"])
            if old.get("retry_client") in active.get(symbol, {}).get("pending", ()):
                record.update(
                    retry_at=old["retry_at"], retry_client=old["retry_client"]
                )
                if old.get("quote_wait_since"):
                    record["quote_wait_since"] = old["quote_wait_since"]
        if symbol not in active:
            closed[symbol] = dict(
                **record,
                reason="covered"
                if any(v["symbol"] == symbol for v in coverage)
                else "flat",
            )
        else:
            active[symbol].update(record)
    return dict(active=active, closed=closed, coverage=coverage)


def current_exposure(item, now):
    """暴露延续至当前采样时刻，未完成时按已观察的持仓缺口报告。"""
    age = (now - datetime.fromisoformat(item["since"])).total_seconds()
    elapsed = (now - datetime.fromisoformat(item["as_of"])).total_seconds()
    if age < 0 or elapsed < 0:
        raise ValueError("保护持续时间倒退")
    return dict(
        item,
        age_seconds=age,
        share_seconds=str(
            Decimal(item["share_seconds"])
            + Decimal(item["missing"]) * Decimal(str(elapsed))
        ),
    )
