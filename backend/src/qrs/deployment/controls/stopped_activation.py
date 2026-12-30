"""受控接续停机的模拟周期。原任务已释放、原仓已核清、受管行情仍连续才交接。

审批来自独立入口并带原票和短时效。账户锁内复验，写入者与停单开关共用事务。
中断后只接受同一次核销，不覆盖后来的否决、信号或控制。
"""

import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from qrs.brokers.accounts.ownership import writer_lock
from qrs.config import get_settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.releases.maturity import require_admitted
from qrs.deployment.releases.releases import verify_release
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.deployment.runtime.events_loop import frozen_runtime_identity
from qrs.deployment.runtime.prepared_market import checked_market
from qrs.io import publish_json, read_json, sha256_file
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock
from qrs.strategy.definition.registry import get_strategy

from .protected_handoff import latest_snapshot, require_tail, required
from .session_inputs import _cycle_binding, _cycle_path, checked_cycle
from .stopped_orders import check_controls, reconciled_checkpoint
from .stopped_session import journal, previous_close, previous_release, released_task
from .strategy_handoff import digest
from .strategy_transfer import prepared_grant


class Review(BaseModel):
    """一次核准同一准备原件、收尾领取、券商票号和接手进程。"""

    model_config = ConfigDict(extra="forbid")
    pid: int = Field(gt=0, strict=True)
    ticket: str = Field(min_length=1)
    client: str = Field(min_length=1)
    prepared: str = Field(pattern=r"^[a-f0-9]{64}$")
    claim: str = Field(pattern=r"^[a-f0-9]{64}$")
    reviewed_at: AwareDatetime


def managed(settings, directory, sha, pid):
    """核对管家进程、冻结执行入口和实际参数，不接受单独启动的相同命令。"""
    from qrs.ops.query import ops_status

    matches = [
        r
        for r in ops_status(settings)
        if r.get("pid") == pid
        and r["tier"] == "trading_stateful"
        and r["desired_state"] == "running"
        and r["actual_state"] == "running"
    ]
    return len(matches) == 1 and (
        Path("/proc") / str(pid) / "cmdline"
    ).read_bytes().decode().split("\0")[1:] == [
        "-m",
        "qrs.deployment.runtime.events_loop",
        str(directory),
        sha,
        "--confirm",
        "--continuous",
        "",
    ]


def guard_review(grant, plan, review, now):
    """人工检查与实际领取均必须晚于开盘，重试须重新核实原件。"""
    claim = read_json(plan.task_receipt)
    at = datetime.fromisoformat(claim["at"])
    required(
        digest(grant["cycle"]) == review.prepared
        and plan.client == claim["client"] == review.client
        and review.claim == sha256_file(plan.task_receipt)
        and datetime.fromisoformat(grant["terms"]["opened"]) <= at <= review.reviewed_at
        and timedelta(0) <= now - review.reviewed_at < timedelta(seconds=60)
        and now < plan.takeover_before,
        "交接审批、领取身份或有效时间不符",
    )
    return at


def record_once(store, anchor, events):
    """一次提交互相依赖的事实。只复用从指定水位起整批一致的既有结果。"""
    present = store.read_batch(*anchor, limit=len(events) + 1)
    if not present:
        return store.append_many(events, expected_tail=anchor)
    required(
        [(e.kind, e.payload, e.event_id) for e in present] == events,
        "交接日志已存在其他内容",
    )
    return present


def record_transfer(root, source, target, instance, transfer, state):
    """为旧发布补记中断、已核平的成交和一次收盘。新状态只写进新发布。"""
    old = EventJournal(source.config, source.run_directory)
    new = EventJournal(
        JournalIdentity(
            deployment_id=target.deployment_id,
            release_id=target.release_id,
            strategy_id=target.strategy_id,
            created_at=instance.baseline_at,
        ),
        root / "journals" / target.release_id,
    )
    proof = digest(transfer)
    settlement = transfer["settlement"]
    day = settlement["session"]
    status = dict(session=day, at=transfer["reconciled_at"], late=True, transfer=proof)
    interrupted = source.latest_payload("observation_started")
    prior = source.latest_payload("observation_complete")
    events = []
    if interrupted and (not prior or prior["event_id"] != interrupted["event_id"]):
        events.append(
            (
                "observation_interrupted",
                dict(event_id=interrupted["event_id"], transfer=proof),
                "interrupted:" + interrupted["event_id"],
            )
        )
    events.extend(
        [
            (
                "manual_exit_reconciliation",
                dict(transfer=proof, **transfer["reconciled"]),
                "closeout:" + proof,
            ),
            (
                "session_receipt",
                dict(
                    **status, evidence=settlement, received_at=settlement["received_at"]
                ),
                "settlement-input:" + day,
            ),
            ("session_reconciled", status, "reconciled:" + day),
            (
                "session_closed",
                dict(
                    **status,
                    result=transfer["reconciled"]["result"],
                    source_at=settlement["closed"],
                    received_at=settlement["received_at"],
                    receipt=settlement["receipt"],
                ),
                "settled:" + day,
            ),
            (
                "vnpy_shutdown",
                dict(
                    state="verified",
                    transfer=proof,
                    source_checkpoint=transfer["original"],
                ),
                "stopped:" + proof,
            ),
        ]
    )
    closed = record_once(
        old, (transfer["source_sequence"], transfer["source_tip"]), events
    )[-1]
    initial = record_once(
        new,
        (0, None),
        [
            (
                "prepared_cycle_transfer",
                dict(
                    transfer=proof,
                    shutdown=closed.digest,
                    source=transfer["source"],
                    target=target.release_id,
                ),
                "inherited:" + proof,
            ),
            ("vnpy_checkpoint", state, "checkpoint:" + proof),
        ],
    )[-1]
    return old, closed, new, initial


def activate(settings, directory, sha, review, operator):
    """原任务释放后，由同一账户的显式值守入口核对真实受管行情和新鲜账户。"""
    folder = directory.resolve()
    record = verify_release(folder, sha)
    target = load_deployment_manifest(folder / "deployment.yaml")
    registry = Deployments(settings)
    dep = target.deployment_id
    root = registry.directory(dep)
    required(
        operator.strip()
        and target.environment == "paper"
        and target.broker.kind == "ibkr"
        and target.execution_policy.cycle_sessions
        and target.execution_policy.session_scoped
        and folder == (root / "release_bundles" / target.release_id).resolve()
        and not target.observation_only
        and target.execution_policy.allow_order_submission,
        "只允许登记在原目录的盈透模拟周期",
    )
    require_admitted(settings, target)
    cycle = _cycle_path(registry, target)
    activated = cycle.with_name("activated.json")
    transferred = cycle.with_name("transfer.json")
    required(not activated.exists(), "同一次准备已接管")
    grant = prepared_grant(registry, target, datetime.now(UTC))
    approval = grant["cycle"]
    prep = approval["preparation"]
    before = approval["binding"]
    required(before["sha256"] == sha, "目标冻结发布不符")
    expected = dict(
        before,
        control=before["control"] + 1,
        sequence=before["sequence"] + len(prep["closing_events"]) + 1,
    )
    _, factory, _ = get_strategy(target.strategy_id)
    identity = frozen_runtime_identity(target, record["files"])
    instance = registry.get(dep)

    def market():
        """每次接管都重验当前进程与真实水位，不能使用已退出的旧心跳。"""
        return checked_market(
            cycle.parent,
            grant,
            datetime.now(UTC),
            expected_pid=review.pid,
            verify_process=lambda pid: managed(settings, folder, sha, pid),
        )

    with released_task(prep) as plan, exclusive_lock(root / "prepare-session.lock"):
        claimed = guard_review(grant, plan, review, datetime.now(UTC))
        required(not activated.exists(), "原接手已经完成")
        initial = market()
        previous, prior_hash = previous_release(root, target, plan)
        source = journal(root, previous)
        cp = source.latest_event("vnpy_checkpoint")
        required(
            prior_hash == prep["source_sha256"]
            and cp.digest == prep["checkpoint"]
            and source.latest_event("order_processing_result").digest == prep["blocked"]
            and previous_close(
                plan.close_receipt,
                source,
                prep["positions"],
                prior_hash,
                datetime.now(UTC),
                registry=registry,
                cash=prep["cash"],
            )
            == prep["settlement"],
            "原检查点、停机或收盘资料已改变",
        )
        session = BrokerDeploymentSession(settings, target)
        clock = session.clock
        with writer_lock(session):
            original = read_json(transferred) if transferred.exists() else None
            reason = "中断模拟周期已核平 " + review.prepared
            revision = registry.control(dep)
            paused = (
                revision["state"] == "paused"
                and revision["revision"] == before["control"]
            )
            partial = bool(
                original
                and revision["state"] == "active"
                and revision["reason"] == reason
                and revision["revision"] == expected["control"]
            )
            required(paused or partial, "前次核准后的部署状态已有变化")
            committed = partial and session.kill_switch.status().state == "armed"
            if committed:
                required(
                    _cycle_binding(registry, target) == expected, "接管后账户控制已变化"
                )
            else:
                with closing(sqlite3.connect(session.database)) as db:
                    check_controls(db, target, approval, plan)
            if not original:
                require_tail(source, prep["source_sequence"], prep["source_tip"])
            session.require_known_outcomes()
            try:
                session.connect()
                required(
                    not session.armed and session.broker.health().healthy,
                    "未确认只读整户连接",
                )
                fresh = session.observe(
                    statement_start=datetime.fromisoformat(grant["terms"]["opened"]),
                    statement_end=clock.now(),
                )
                session.require_known_outcomes()
                now = clock.now()
                with closing(sqlite3.connect(session.database)) as db:
                    db.execute("BEGIN")
                    state, reconciled = reconciled_checkpoint(
                        db,
                        cp=cp.payload,
                        prep=prep,
                        plan=plan,
                        target=target,
                        identity=identity,
                        factory=factory,
                        now=now,
                        claimed=claimed,
                        status_query=session.order_status,
                        fresh=fresh,
                        reviewed_at=datetime.fromisoformat(original["reconciled_at"])
                        if original
                        else now,
                    )
                required(
                    reconciled["sale"] == review.ticket, "人工复核票号与实际成交不一致"
                )
            finally:
                session.disconnect()
            transfer = dict(
                source=plan.release,
                source_sha256=prior_hash,
                source_tip=prep["source_tip"],
                source_sequence=prep["source_sequence"],
                original=cp.digest,
                target=target.release_id,
                sha256=sha,
                checkpoint=digest(state),
                prepared=review.prepared,
                claim=review.claim,
                operator=operator,
                reconciled_at=original["reconciled_at"]
                if original
                else now.isoformat(),
                reconciled=reconciled,
                settlement=prep["settlement"],
                ready=initial["ready"],
            )
            guard_review(grant, plan, review, clock.now())
            if original:
                required(transfer == original, "已核销的原件与当前申请冲突")
            else:
                publish_json(transferred, transfer)
            old, shutdown, new, saved = record_transfer(
                root, source, target, instance, transfer, state
            )
            required(saved.digest and shutdown.digest, "缺少交接记录")

            def recheck(db, prior):
                """在账户停单事务内连同原账户归属一起核实，拒绝同时到达的新否决。"""
                check_controls(db, target, approval, plan)
                guard_review(grant, plan, review, clock.now())
                at = datetime.fromisoformat(fresh["account"]["observed_at"])
                required(
                    prior.state == "halted"
                    and latest_snapshot(db) == fresh
                    and timedelta(0) <= clock.now() - at < timedelta(seconds=60)
                    and not cycle.with_suffix(".revoked").exists()
                    and read_json(cycle) == approval
                    and read_json(transferred) == transfer
                    and market()["ready"] == initial["ready"],
                    "账户、控制、交接证据或受管行情已改变",
                )
                require_tail(old, shutdown.sequence, shutdown.digest)
                require_tail(new, saved.sequence, saved.digest)
                if paused:
                    registry.transition(
                        dep, "active", reason, paused_revision=before["control"]
                    )
                current = registry.control(dep)
                required(
                    current["state"] == "active"
                    and current["revision"] == expected["control"]
                    and current["reason"] == reason
                    and registry.permits_submission(dep, clock.now()),
                    "已超时或部署授权发生变化",
                )
                cursor = db.execute(
                    "UPDATE active_sender SET release=?,journal=? WHERE id=1 "
                    "AND deployment=? "
                    "AND release=? AND journal=? AND ledger=''",
                    (
                        target.release_id,
                        target.release_id,
                        dep,
                        plan.release,
                        plan.release,
                    ),
                )
                required(cursor.rowcount == 1, "原发送者已变更")

            with exclusive_lock(old.lock_path), exclusive_lock(new.lock_path):
                required(
                    prepared_grant(registry, target, clock.now()) == grant,
                    "准备授权变化",
                )
                if not committed:
                    session.kill_switch.resume(
                        confirm=True, operator=operator, guard=recheck
                    )
                guard_review(grant, plan, review, clock.now())
                required(_cycle_binding(registry, target) == expected, "接手控制变化")
                require_tail(old, shutdown.sequence, shutdown.digest)
                require_tail(new, saved.sequence, saved.digest)
                with closing(sqlite3.connect(session.database)) as db:
                    from .stopped_session import sender

                    sender(db, target, target.release_id)
                    required(latest_snapshot(db) == fresh, "当前整户观察变化")
                permit = dict(
                    binding=expected,
                    prepared=review.prepared,
                    operator=operator,
                    source_tip=prep["source_tip"],
                    revision=plan.input_revision,
                    target=target.release_id,
                    receipt=digest(transfer),
                    activated_at=clock.now().isoformat(),
                    checkpoint=saved.digest,
                    review=review.model_dump(mode="json"),
                    **market(),
                )
                required(
                    permit["ready"] == initial["ready"]
                    and not cycle.with_suffix(".revoked").exists()
                    and clock.now() < plan.takeover_before,
                    "行情代次、授权或时间已变化",
                )
                publish_json(activated, permit)
                checked_cycle(registry, target)
    return dict(
        target=target.release_id,
        sale=review.ticket,
        checkpoint=saved.digest,
        through=permit["through"],
        activated_at=permit["activated_at"],
        pid=review.pid,
    )


def main():
    """只在经核准的发布目录内装配真实策略，禁止从开发目录接管。"""
    directory = Path(os.environ["QRS_RELEASE_ROOT"]).resolve()
    required(
        Path(__file__).resolve().is_relative_to(directory / "backend/src"),
        "必须在冻结发布中执行",
    )
    args = json.load(sys.stdin)
    result = activate(
        get_settings(),
        directory,
        args["sha256"],
        Review.model_validate(args["review"]),
        args["operator"],
    )
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
