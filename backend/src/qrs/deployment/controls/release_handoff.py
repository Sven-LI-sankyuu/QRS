"""显式交接已经结清的策略发布，保留原日志及整账户财务历史。

适用于旧规则不再运行且没有策略仓位、挂单或未知动作的账户。操作者逐项声明
保留资产及数量；在账户发送锁内核对原票和日志后，只变更发布及新日志归属。
"""

import sqlite3
from contextlib import closing
from decimal import Decimal

from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
from qrs.deployment.controls.account_owner import settled, writer_lock
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal


def handoff_settled_release(
    session, *, from_release, retained_positions, abort_inputs=()
):
    """账户保持暂停和停单，只在精确财务与事件证据齐备后交接空策略状态。"""
    if session.armed or session.kill_switch.status().state != "halted":
        raise PermissionError("发布交接要求账户停单且当前会话未启用")
    deployment = session.manifest.deployment_id
    if session.registry.control(deployment)["state"] != "paused":
        raise PermissionError("发布交接要求部署暂停")
    expected = {k: Decimal(str(v)) for k, v in retained_positions.items()}
    if any(not v.is_finite() or v <= 0 for v in expected.values()):
        raise ValueError("保留资产数量须为有限正数，空策略可填写空对象")
    target = session.manifest.release_id
    if from_release == target:
        raise ValueError("交出和接收发布不能相同")
    root = session.registry.directory(deployment) / "journals"
    with writer_lock(session), closing(sqlite3.connect(session.database)) as db, db:
        active = db.execute(
            "SELECT deployment,release,journal,ledger FROM active_sender WHERE id=1"
        ).fetchone()
        if active is None or active[0] != deployment or active[1] != from_release:
            raise ValueError("原活动发布与显式交出身份不符")
        settled(session, db)
        positions = {
            p.symbol: p.quantity for p in session.broker.positions() if p.quantity
        }
        if positions != expected:
            raise ValueError("账户仓位与逐项声明的保留资产不一致")
        original = root / active[2]
        identity = JournalIdentity.model_validate(read_json(original / "run.json"))
        source = EventJournal(identity, original, readonly=True)
        inputs, completed = set(), set()
        source_tip, has_strategy_input = None, False
        for event in source.iter_events():
            source_tip = event.digest
            if event.kind == "deployment_input":
                inputs.add(event.event_id.removeprefix("input:"))
            elif event.kind == "deployment_complete":
                completed.add(event.event_id.removeprefix("complete:"))
            elif event.kind == "strategy_input":
                has_strategy_input = True
        pending = inputs - completed
        abort_inputs = set(abort_inputs)
        if abort_inputs - pending:
            raise ValueError("显式终止的输入必须仍处于未完成状态")
        shutdown = source.latest_payload("vnpy_shutdown")
        if shutdown and shutdown.get("state") != "verified":
            raise ValueError("原生发布必须完成原策略停机核对")
        unconsumed = {}
        checkpoint = source.latest_payload("vnpy_checkpoint") or {}
        for key in sorted(pending):
            event = source.event("input:" + key)
            context = source.event("context:" + key)
            if key in abort_inputs:
                stop = source.latest_event("vnpy_shutdown")
                saved = source.latest_event("vnpy_checkpoint")
                if (
                    stop is None
                    or stop.payload.get("state") != "verified"
                    or saved is None
                    or saved.sequence <= event.sequence
                    or saved.payload.get("variables", {}).get("rule_state") is None
                    or "pos_data" not in saved.payload.get("variables", {})
                    or any(
                        saved.payload.get("variables", {}).get("pos_data", {}).values()
                    )
                ):
                    raise ValueError("显式终止输入要求随后已核对停机及空策略仓位检查点")
                unconsumed[key] = {
                    "input_digest": event.digest,
                    "context_digest": context.digest if context else None,
                    "checkpoint_digest": saved.digest,
                    "shutdown_digest": stop.digest,
                    "disposition": "aborted_after_verified_shutdown",
                }
                continue
            if (
                not shutdown
                or shutdown.get("state") != "verified"
                or event.payload.get("decision") is None
                or context is not None
                or checkpoint.get("variables", {}).get("rule_state") is None
                or not has_strategy_input
            ):
                raise ValueError("原发布有未完成输入，禁止交接或舍弃")
            unconsumed[key] = {
                "input_digest": event.digest,
                "disposition": "archived_before_rule_decision",
            }
        current = {}
        for (row,) in db.execute(
            "SELECT result FROM broker_submissions ORDER BY rowid"
        ):
            if row is None:
                raise ValueError("原账户存在未知提交")
            receipt = BrokerOrderStatus.model_validate_json(row)
            current[receipt.order_id] = receipt
        verified = {}
        statements = [
            BrokerStatementEntry.model_validate_json(body)
            for (body,) in db.execute("SELECT body FROM broker_statement_entries")
        ]
        for ticket, receipt in current.items():
            status = session.order_status(ticket, receipt.request)
            if status.state not in {"filled", "canceled", "rejected"}:
                raise ValueError("原账户订单尚未取得权威终态")
            fills = [
                row
                for row in statements
                if row.kind == "fill" and row.order_id == ticket
            ]
            if any(
                row.symbol != receipt.request.symbol
                or not row.quantity
                or (row.quantity > 0) != (receipt.request.side == "buy")
                for row in fills
            ):
                raise ValueError("原票与逐笔成交的标的、方向或数量不符")
            if (
                sum((abs(row.quantity) for row in fills), Decimal(0))
                != status.filled_quantity
            ):
                raise ValueError("原票累计成交与已归档逐笔数量不一致")
            for fill in fills:
                if fill.commission is None and not any(
                    row.kind == "fee" and row.linked_entry_id == fill.entry_id
                    for row in statements
                ):
                    raise ValueError("原票成交费用尚未确认")
            verified[ticket] = status.model_dump(mode="json")
        if (
            session.broker.open_orders()
            or {p.symbol: p.quantity for p in session.broker.positions() if p.quantity}
            != expected
        ):
            raise ValueError("交接核对期间账户仓位或开放委托发生变化")
        target_identity = identity.model_copy(update={"release_id": target})
        destination = root / target
        if (destination / "events.sqlite3").exists():
            journal = EventJournal(target_identity, destination, readonly=True)
            receipt = journal.latest_payload("settled_release_handoff")
            if (
                receipt is None
                or receipt["from_release"] != from_release
                or receipt["retained_positions"]
                != {k: str(v) for k, v in expected.items()}
            ):
                raise ValueError("目标发布已经存在不同的运行状态")
            if any(e.kind != "settled_release_handoff" for e in journal.iter_events()):
                raise ValueError("目标发布已经消费策略事件")
        else:
            receipt = dict(
                from_release=from_release,
                from_journal=active[2],
                to_release=target,
                source_tip=source_tip,
                retained_positions={k: str(v) for k, v in expected.items()},
                terminal_orders=verified,
                verified_at=session.clock.now().isoformat(),
                strategy_state="settled",
                baseline="preserved",
                authorization="halted",
                unconsumed_inputs=unconsumed,
            )
        journal = EventJournal(target_identity, destination)
        journal.append("settled_release_handoff", receipt, "settled-handoff:" + target)
        source = EventJournal(identity, original)
        source.append("settled_release_handoff", receipt, "settled-handoff:" + target)
        db.execute(
            "UPDATE active_sender SET release=?,journal=? WHERE id=1", (target, target)
        )
    return {"status": "handed_off_halted", "release": target, "receipt": receipt}
