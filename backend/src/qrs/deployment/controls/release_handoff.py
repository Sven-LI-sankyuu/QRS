"""显式交接已经结清的策略发布，保留原日志及整账户财务历史。

适用于旧规则不再运行且没有策略仓位、挂单或未知动作的账户。操作者逐项声明
保留资产及数量；在账户发送锁内核对原票和日志后，只变更发布及新日志归属。
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal

from qrs.brokers.accounts.evidence import handoff_version
from qrs.brokers.accounts.ownership import writer_lock
from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.orders.identity import OrderBook
from qrs.deployment.controls.account_owner import settled
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock


def interrupted_fill_evidence(registry, deployment, target, db, sequence):
    """从交接两端的原件定位唯一未交付逐笔。这份只读证据不包含恢复授权。"""
    from qrs.brokers.risk.stop import control_chain
    from qrs.deployment.releases.releases import verify_release

    root = registry.directory(deployment)
    bindings = {x["release_id"]: x for x in registry.releases(deployment)}

    def journal(name):
        """同时核实登记、冻结包及不可变的运行身份。"""
        if name not in bindings:
            raise PermissionError("故障复核缺少登记的源或目标发布")
        digest = bindings[name]["sha256"]
        data = verify_release(root / "release_bundles" / name, digest)
        directory = root / "journals" / name
        identity = JournalIdentity.model_validate(read_json(directory / "run.json"))
        if (
            identity.release_id != data["release_id"]
            or identity.release_id != name
            or identity.deployment_id != deployment
            or data["deployment_id"] != deployment
        ):
            raise PermissionError("故障复核的发布与运行身份不一致")
        return EventJournal(identity, directory, readonly=True), digest

    destination, target_hash = journal(target)
    key = "settled-handoff:" + target
    handoff = destination.event(key)
    if (
        not handoff
        or handoff.kind != "settled_release_handoff"
        or handoff.sequence != 1
        or len(destination.load_events()) != 1
    ):
        raise PermissionError("目标须仅含本次已结清交接")
    receipt = handoff.payload
    name = receipt["from_release"]
    source, source_hash = journal(name)
    event = source.event(key)
    checkpoint = source.latest_event("vnpy_checkpoint")
    stop = source.latest_event("vnpy_shutdown")
    controls = control_chain(db)
    if (
        name == target
        or name != receipt["from_journal"]
        or target != receipt["to_release"]
        or source.config.strategy_id != destination.config.strategy_id
        or not event
        or event.kind != handoff.kind
        or event.payload != receipt
        or not checkpoint
        or not stop
        or source.load_events()[-1].digest != event.digest
        or not event.previous_digest == stop.digest == receipt["source_tip"]
        or not 0 < sequence <= len(controls)
        or not checkpoint.recorded_at <= controls[sequence - 1][0] <= stop.recorded_at
        or controls[sequence - 1][1].reason != "strategy_runtime_failed:ValueError"
        or receipt["retained_positions"]
        or receipt["baseline"] != "preserved"
        or receipt["authorization"] != "halted"
        or receipt["strategy_state"] != "settled"
        or len(receipt["unconsumed_inputs"]) != 1
    ):
        raise PermissionError("故障序号、源检查点、停机或交接凭证不一致")
    ((poll, proof),) = receipt["unconsumed_inputs"].items()
    original = source.event("input:" + poll)
    if (
        not original
        or not checkpoint.sequence < original.sequence < stop.sequence
        or proof.get("input_digest") != original.digest
        or proof.get("checkpoint_digest") != checkpoint.digest
        or proof.get("shutdown_digest") != stop.digest
        or proof.get("disposition") != "aborted_empty_poll_after_account_settlement"
        or stop.payload != {"state": "pending", "error": "ValueError"}
    ):
        raise PermissionError("失败输入与已核销的空轮询不符")
    saved = checkpoint.payload
    tickets = saved["tickets"]
    settled = receipt["terminal_orders"]
    cash = receipt["account_cash_proof"]
    if not cash or any(
        settled.get(v["request"]["client_order_id"]) != v or v["order_id"] != ticket
        for ticket, v in tickets.items()
    ):
        raise PermissionError("源票与整户核销原件不符")
    rows = {
        row.entry_id: row
        for (body,) in db.execute("SELECT body FROM broker_statement_entries")
        if (row := BrokerStatementEntry.model_validate_json(body)).kind == "fill"
        and row.order_id in tickets
    }
    missing = rows.keys() - set(saved["fills"])
    if (
        not missing
        or not set(saved["fills"]) <= rows.keys() <= set(cash["fills"])
        or len({rows[k].order_id for k in missing}) != 1
    ):
        raise PermissionError("不能唯一定位中断前未交付的已结清成交")
    ticket = rows[next(iter(missing))].order_id
    order = tickets[ticket]
    request = order["request"]
    fills = [row for row in rows.values() if row.order_id == ticket]
    if (
        order["state"] != "filled"
        or sum(abs(f.quantity) for f in fills) != Decimal(order["filled_quantity"])
        or Decimal(order["filled_quantity"]) != Decimal(request["quantity"])
        or any(
            f.symbol != request["symbol"]
            or (f.quantity > 0) != (request["side"] == "buy")
            or f.client_order_id not in (None, request["client_order_id"])
            for f in fills
        )
    ):
        raise PermissionError("原票终态与延迟逐笔不符")
    return dict(
        source_release=name,
        source_sha256=source_hash,
        target_release=target,
        target_sha256=target_hash,
        failure_sequence=sequence,
        failure_at=controls[sequence - 1][0].isoformat(),
        checkpoint=checkpoint.digest,
        shutdown=stop.digest,
        source_handoff=event.digest,
        target_handoff=handoff.digest,
        ticket=ticket,
        client=request["client_order_id"],
        executions=sorted(missing),
        history_start=datetime.fromisoformat(receipt["history_start"]).isoformat(),
        history_end=datetime.fromisoformat(receipt["history_end"]).isoformat(),
    )


def _interrupted_poll(source, key, release):
    """只归档未进入决策、未再提交动作的空轮询。策略自身的停机失败原样保留。"""
    stop = source.latest_event("vnpy_shutdown")
    saved = source.latest_event("vnpy_checkpoint")
    event = source.event("input:" + key)
    if (
        not key.startswith("poll-")
        or not event
        or not saved
        or not stop
        or stop.payload != {"state": "pending", "error": "ValueError"}
        or not saved.sequence < event.sequence < stop.sequence
        or event.payload != {"event_id": key, "quotes": [], "decision": None}
        or source.event("context:" + key)
        or any(
            item.kind != "vnpy_shutdown"
            for item in source.iter_events()
            if item.sequence > event.sequence
        )
    ):
        raise ValueError("中断输入不是无交易动作的空轮询")
    state = saved.payload
    work = state["instructions"]
    if (
        state["release"] != release
        or any(state["variables"]["pos_data"].values())
        or not state["tickets"]
        or set(work["done"]) != set(work["intents"])
        or set(work["done"].values()) != set(state["tickets"])
        or any(
            order["state"] not in {"filled", "canceled", "rejected"}
            or order["request"]["order_type"] != "limit"
            or order["request"].get("persistent_protection")
            for order in state["tickets"].values()
        )
    ):
        raise ValueError("停机前检查点仍有持仓或未决动作")
    return dict(
        input_digest=event.digest,
        checkpoint_digest=saved.digest,
        shutdown_digest=stop.digest,
        disposition="aborted_empty_poll_after_account_settlement",
    )


def handoff_settled_release(
    session, *, from_release, retained_positions, abort_inputs=(), review_owner=False
):
    """账户保持暂停和停单，只在精确财务与事件证据齐备后交接空策略状态。"""
    if session.armed or session.kill_switch.status().state != "halted":
        raise PermissionError("发布交接要求账户停单且当前会话未启用")
    deployment = session.manifest.deployment_id
    control = session.registry.control(deployment)
    if control["state"] != "paused":
        raise PermissionError("发布交接要求部署暂停")
    expected = {k: Decimal(str(v)) for k, v in retained_positions.items()}
    if any(not v.is_finite() or v <= 0 for v in expected.values()):
        raise ValueError("保留资产数量须为有限正数，空策略可填写空对象")
    target = session.manifest.release_id
    if from_release == target:
        raise ValueError("交出和接收发布不能相同")
    root = session.registry.directory(deployment) / "journals"
    with (
        writer_lock(session, manage=review_owner),
        closing(sqlite3.connect(session.database)) as db,
        db,
    ):
        start = (
            session.manifest.observation.statement_start
            or session.registry.get(deployment).baseline_at
        )
        end = session.clock.now()
        db.execute("BEGIN")
        prior = handoff_version(db, start, end)
        active = db.execute(
            "SELECT deployment,release,journal,ledger FROM active_sender WHERE id=1"
        ).fetchone()
        if active is None or active[0] != deployment or active[1] != from_release:
            raise ValueError("原活动发布与显式交出身份不符")
        db.commit()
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
        interrupted = shutdown and shutdown.get("state") != "verified"
        unconsumed = {}
        checkpoint = source.latest_payload("vnpy_checkpoint") or {}
        if interrupted:
            if (
                review_owner
                or expected
                or len(pending) != 1
                or pending != abort_inputs
                or identity.release_id != active[2]
                or active[2] != from_release
                or identity.deployment_id != deployment
                or identity.strategy_id != session.manifest.strategy_id
                or session.manifest.environment != "paper"
                or session.manifest.broker.kind != "alpaca"
                or session.broker.allow_orders
                or not getattr(session.broker, "overnight", None)
            ):
                raise ValueError("原生发布必须完成原策略停机核对")
            key = next(iter(pending))
            unconsumed[key] = _interrupted_poll(source, key, from_release)
        for key in sorted(pending):
            if interrupted:
                continue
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
        book = OrderBook(db)
        verified = {}
        statements = [
            BrokerStatementEntry.model_validate_json(body)
            for (body,) in db.execute("SELECT body FROM broker_statement_entries")
        ]
        cash_proof = None
        direct = set()
        matched = set()
        broker = session.broker
        if (
            session.manifest.environment == "paper"
            and session.manifest.broker.kind == "alpaca"
            and getattr(broker, "overnight", None)
            and not expected
            and start == session.registry.get(deployment).baseline_at
            and any(row.kind == "fill" and row.commission is None for row in statements)
        ):
            rows = db.execute(
                "SELECT body FROM broker_observations WHERE at=?", (start.isoformat(),)
            ).fetchall()
            if len(rows) != 1:
                raise ValueError("交接缺少唯一整户期初")
            opening = json.loads(rows[0][0])
            if (
                not opening["positions_complete"]
                or opening["positions"]
                or opening["open_orders"]
            ):
                raise ValueError("日费核对要求期初空仓且无挂单")
            cash_proof = broker.settled_cash(opening["account"], start, end, statements)
            direct = {
                key
                for (key,) in db.execute("SELECT client_id FROM broker_manual_actions")
            }
        for client, receipt in book.current.items():
            ticket = receipt.order_id
            if cash_proof is None:
                status = session.order_status(ticket, receipt.request)
                fills = list(book.fills(statements, client))
            else:
                # 券商逐笔只带完整订单 ID，按原票同时核实客户引用、账户和经济条款。
                status = broker.settled_order(
                    ticket, receipt.request, direct=client in direct
                )
                fills = [
                    f for f in statements if f.kind == "fill" and f.order_id == ticket
                ]
                if book.tickets[ticket] != {client} or any(
                    f.client_order_id not in (None, client) for f in fills
                ):
                    raise ValueError("日费逐笔缺少唯一原票或客户身份冲突")
                matched.update(f.entry_id for f in fills)
            if status.state not in {"filled", "canceled", "rejected"}:
                raise ValueError("原账户订单尚未取得权威终态")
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
                if (
                    cash_proof is None
                    and fill.commission is None
                    and not any(
                        row.kind == "fee" and row.linked_entry_id == fill.entry_id
                        for row in statements
                    )
                ):
                    raise ValueError("原票成交费用尚未确认")
            verified[client] = status.model_dump(mode="json")
        if interrupted:
            if not cash_proof or any(
                verified.get(order["request"]["client_order_id"]) != order
                for order in checkpoint["tickets"].values()
            ):
                raise ValueError("中断场次缺少整户现金或原票终态与检查点不符")
            net = {}
            for entry in statements:
                if entry.kind == "fill":
                    net[entry.symbol] = (
                        net.get(entry.symbol, Decimal(0)) + entry.quantity
                    )
            if any(net.values()):
                raise ValueError("中断场次逐笔重算仍有余仓")
        if cash_proof is not None and (
            sorted(matched) != cash_proof["fills"]
            or broker.settled_cash(
                opening["account"], start, session.clock.now(), statements
            )
            != cash_proof
        ):
            raise ValueError("交接有未归属成交或核对期间整户现金证据变化")
        if (
            session.broker.open_orders()
            or {p.symbol: p.quantity for p in session.broker.positions() if p.quantity}
            != expected
        ):
            raise ValueError("交接核对期间账户仓位或开放委托发生变化")
        if review_owner:
            if (
                not cash_proof
                or pending
                or not shutdown
                or not source_tip
                or not verified
                or identity.deployment_id != deployment
                or identity.release_id != from_release
                or identity.strategy_id != session.manifest.strategy_id
                or active[2] != from_release
                or active[3]
                or session.registry.control(deployment) != control
            ):
                raise PermissionError("失联空仓交接缺少完整持久证据")
            facts = json.dumps([cash_proof, verified], sort_keys=True).encode()
            return dict(
                deployment=deployment,
                release=from_release,
                target=target,
                revision=control["revision"],
                shutdown=source_tip,
                history_version=prior,
                flat_cash_evidence=hashlib.sha256(facts).hexdigest(),
                orders=len(verified),
                fills=len(matched),
                cash=cash_proof["closing"],
                charges=cash_proof["charges"],
            )
        target_identity = identity.model_copy(update={"release_id": target})
        destination = root / target
        if (destination / "events.sqlite3").exists():
            journal = EventJournal(target_identity, destination, readonly=True)
            receipt = journal.latest_payload("settled_release_handoff")
            if (
                receipt is None
                or receipt.get("account_cash_proof") != cash_proof
                or receipt["from_release"] != from_release
                or receipt["retained_positions"]
                != {k: str(v) for k, v in expected.items()}
            ):
                raise ValueError("目标发布已经存在不同的运行状态")
            if any(e.kind != "settled_release_handoff" for e in journal.iter_events()):
                raise ValueError("目标发布已经消费策略事件")
        else:
            receipt = dict(
                execution_evidence=prior,
                history_start=start.isoformat(),
                history_end=end.isoformat(),
                from_release=from_release,
                from_journal=active[2],
                to_release=target,
                source_tip=source_tip,
                retained_positions={k: str(v) for k, v in expected.items()},
                terminal_orders=verified,
                account_cash_proof=cash_proof,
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
        with exclusive_lock(session.registry.root / "registry.lock"):
            db.execute("BEGIN IMMEDIATE")
            if (
                session.registry.control(deployment) != control
                or session.kill_switch.status().state != "halted"
                or handoff_version(db, start, end) != prior
                or receipt.get("execution_evidence") != prior
            ):
                raise ValueError("交接时控制、原票或执行证据变化，须重新核对")
            db.execute(
                "UPDATE active_sender SET release=?,journal=? WHERE id=1",
                (target, target),
            )
            target_version = handoff_version(db, start, end)
            db.commit()
    return {
        "history_version": target_version,
        "status": "handed_off_halted",
        "release": target,
        "receipt": receipt,
    }


def recover_settled_owner(
    session, from_release, destroyed_host, previous_workspace, confirm_review=None
):
    """只迁移已停机且整户清空的模拟发送者。逐笔及原票预检后，在旧账本事务内再次绑定。"""
    from qrs.brokers.accounts.ownership import recover_paper_owner
    from qrs.brokers.risk.stop import control_chain

    manifest = session.manifest
    registry = session.registry
    dep = registry.get(manifest.deployment_id)
    if (
        manifest.broker.kind != "alpaca"
        or not manifest.broker.parameters.get("overnight")
        or dep.environment != "paper"
        or dep.metadata.get("broker_kind") != "alpaca"
        or dep.strategy_id != manifest.strategy_id
        or dep.account_digest != manifest.account_digest
        or session.broker.allow_orders
        or session.armed
    ):
        raise PermissionError("仅允许独立只读的夜盘模拟空仓交接")
    review = handoff_settled_release(
        session, from_release=from_release, retained_positions={}, review_owner=True
    )
    folder = registry.directory(dep.deployment_id) / "journals" / from_release
    source = EventJournal(
        JournalIdentity.model_validate(read_json(folder / "run.json")),
        folder,
        readonly=True,
    )

    def verify(db):
        """两次签收均要求相同停单、流水、期末现金和原策略日志。"""
        chain = control_chain(db)
        control = registry.control(dep.deployment_id)
        if (
            not chain
            or chain[-1][1].state != "halted"
            or control["state"] != "paused"
            or control["revision"] != review["revision"]
            or registry.get(dep.deployment_id) != dep
            or handoff_version(db, dep.baseline_at, session.clock.now())
            != review["history_version"]
            or source.latest_event("vnpy_shutdown").digest != review["shutdown"]
            or session.broker.open_orders()
            or session.broker.positions()
            or session.broker.account_snapshot().cash != Decimal(review["cash"])
        ):
            raise PermissionError("原机交接期间账户或停机证据变化")
        return review

    with (
        exclusive_lock(source.lock_path),
        exclusive_lock(registry.root / "registry.lock"),
    ):
        return recover_paper_owner(
            session,
            destroyed_host,
            verify=verify,
            confirm_review=confirm_review,
            previous_workspace=previous_workspace,
        )
