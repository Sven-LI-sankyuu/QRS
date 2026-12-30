"""巡检独立比对账户逐笔、原单和策略检查点。只报告尚未核清的数量，绝不推导下单许可。"""

import hashlib
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from qrs.brokers.contracts import (
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerStatementEntry,
)


def _reference(kind, identity):
    """沿用巡检的单向引用，避免向外传递原票及逐笔身份。"""
    return hashlib.sha256(f"{kind}:{identity}".encode()).hexdigest()


def _watch(checkpoint):
    """限于本次策略有明确保护条款的未核买单，及尚未消费的原票缩量。"""
    actions = checkpoint["instructions"]
    tickets = checkpoint["tickets"]
    received = defaultdict(Decimal)
    # 旧检查点只保存逐笔编号。没有累计进度时仍须按流水逐笔核验。
    for ticket, _, quantity, _ in checkpoint.get("fill_progress", {}).values():
        received[ticket] += Decimal(quantity)
    for key, item in actions["intents"].items():
        if key in actions["retired"]:
            continue
        condition = item.get("condition")
        if item["side"] == "buy" and condition and condition.get("protective_stop"):
            origin = actions["done"].get(key)
            prior = tickets.get(origin)
            if (
                prior
                and "fill_progress" in checkpoint
                and prior["state"] in {"canceled", "filled", "rejected"}
                and received[origin] == Decimal(prior["filled_quantity"])
            ):
                continue
            yield key, item, None
        elif (
            item["action"] == "replace"
            and item["side"] == "sell"
            and item["order_type"] == "stop"
            and key not in actions["done"]
        ):
            original = actions["done"].get(item["target_client_order_id"])
            previous = tickets.get(original)
            if previous and Decimal(previous["request"]["quantity"]) > Decimal(
                item["quantity"]
            ):
                yield key, item, previous


def _unread(db, key, intent, prior, consumed):
    """按原请求查索引。受理时尚未消费的缩量只列作风险，不能当成已卖出。"""
    raw = db.execute(
        "SELECT request,result FROM broker_submissions WHERE client_id=?", (key,)
    ).fetchone()
    if raw is None:
        return
    request = BrokerOrderRequest.model_validate_json(raw[0])
    answer = BrokerOrderStatus.model_validate_json(raw[1]) if raw[1] else None
    if (
        request.client_order_id != key
        or request.symbol != intent["symbol"]
        or request.side != intent["side"]
        or request.quantity != Decimal(intent["quantity"])
        or answer
        and answer.request != request
    ):
        raise ValueError("待核保护的原始条款与策略归属不符")
    if prior:
        if (
            request.replaces_order_id != prior.get("order_id")
            or request.order_type != "stop"
        ):
            raise ValueError("缩量和原保护票身份不符")
        if answer and answer.state in {"rejected", "canceled"}:
            return
        yield dict(
            symbol=request.symbol,
            reference=_reference("change", key),
            at=intent["effective_at"],
            stage="unconfirmed_stop_decrease",
            quantity=str(Decimal(prior["request"]["quantity"]) - request.quantity),
            submit_before=intent["expires_at"],
        )
        return
    if (
        request.condition is None
        or request.condition.model_dump(mode="json") != intent["condition"]
    ):
        raise ValueError("买单缺少匹配的保护条款")
    # 使用流水时间索引，券商的成交时间可能只精确到秒。
    start = request.condition.eligible_at.replace(microsecond=0)
    for identity, raw_body, recorded in db.execute(
        "SELECT id,body,recorded_at FROM broker_statement_entries "
        "WHERE julianday(json_extract(body,'$.occurred_at')) >= julianday(?) "
        "AND json_extract(body,'$.kind')='fill' "
        "AND json_extract(body,'$.client_order_id')=?",
        (start.isoformat(), key),
    ):
        if identity in consumed:
            continue
        entry = BrokerStatementEntry.model_validate_json(raw_body)
        if (
            entry.entry_id != identity
            or entry.symbol != request.symbol
            or not entry.order_id
            or answer
            and entry.order_id != answer.order_id
            or not entry.quantity
            or not 0 < entry.quantity <= request.quantity
        ):
            raise ValueError("未消费成交与保护买单的身份、方向或数量不符")
        yield dict(
            symbol=entry.symbol,
            reference=_reference("fill", identity),
            at=recorded or entry.occurred_at.isoformat(),
            executed_at=entry.occurred_at.isoformat(),
            stage="unconsumed_fill",
            quantity=str(entry.quantity),
            stop=str(request.condition.protective_stop),
        )


def pending_protection(
    database, journal, release, deployment, shutdown, halted, previous
):
    """仅在独立读事务中比对。核对过程中归属或进度有变化则下次重查，不签恢复。"""
    cp = journal.latest_event("vnpy_checkpoint")
    old = {
        row["reference"]
        for issue in previous.get("issues", [])
        for row in issue.get("evidence", {}).get("pending", [])
    }
    if not cp:
        return None if old else []
    if not {"release", "instructions", "tickets", "fills"} <= cp.payload.keys():
        raise ValueError("检查点缺少原始指令归属")
    if cp.payload["release"] != release:
        raise ValueError("待核保护检查点与活动发布身份不符")
    try:
        watch = list(_watch(cp.payload))
    except (KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise ValueError("检查点中的订单或逐笔归属无效") from exc
    consumed = set(cp.payload["fills"])
    if old:
        actions = cp.payload["instructions"]
        old.difference_update(_reference("fill", k) for k in consumed)
        old.difference_update(
            _reference("change", k) for k in (*actions["done"], *actions["retired"])
        )
    if not watch and not old:
        return []
    with closing(
        sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        db.execute("BEGIN")
        sender = db.execute(
            "SELECT deployment,journal FROM active_sender WHERE id=1"
        ).fetchone()
        if sender != (deployment.deployment_id, release):
            return None
        rows = [row for args in watch for row in _unread(db, *args, consumed)]
    if old.difference(r["reference"] for r in rows):
        raise ValueError("尚未看到原成交已消费或原缩量已核清的证据")
    if not rows:
        return []
    current = journal.latest_event("vnpy_checkpoint")
    if not current or current.sequence != cp.sequence:
        return None
    now = datetime.now(UTC)
    stopped = halted or shutdown["state"] != "running"
    seconds = 0
    if not stopped:
        from qrs.deployment.definition.manifest import load_deployment_manifest

        path = journal.run_directory.parents[1] / "release_bundles" / release
        manifest = load_deployment_manifest(path / "deployment.yaml")
        if (
            manifest.release_id != release
            or manifest.deployment_id != deployment.deployment_id
            or manifest.account_digest != deployment.account_digest
        ):
            raise ValueError("保护期限缺少同一发布的身份依据")
        seconds = manifest.execution_policy.protection_recheck_seconds
    for row in rows:
        start = datetime.fromisoformat(row["at"])
        if start.tzinfo is None:
            raise ValueError("保护凭据缺少时区")
        elapsed = (now - start).total_seconds()
        if elapsed < 0:
            raise ValueError("保护凭据可知时间晚于巡检时刻")
        due = start + timedelta(seconds=seconds)
        if not stopped and manifest.execution_policy.protection_expires_at:
            due = min(due, manifest.execution_policy.protection_expires_at)
        if row.get("submit_before"):
            due = min(due, datetime.fromisoformat(row["submit_before"]))
        row.update(
            at=start.astimezone(UTC).isoformat(),
            age_seconds=elapsed,
            review_before=due.isoformat(),
            checkpoint=cp.sequence,
        )
    return (
        rows
        if any(datetime.fromisoformat(r["review_before"]) <= now for r in rows)
        else None
    )
