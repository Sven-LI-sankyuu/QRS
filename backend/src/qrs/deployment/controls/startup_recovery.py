"""首个决策前交易连接冲突的显式接续。只继承已完成交接的首日模拟周期。

盘前签收、激活、账户原票及原行情请求都须存在。原接手只写过继承与初始检查点，
尚无运行事件。持锁复核系统停单和新整户观察后才迁移唯一写入者，缺失行情只预热。
"""

import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from qrs.brokers.accounts.ownership import writer_lock
from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.risk.stop import control_chain
from qrs.config import get_settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.releases.maturity import require_admitted
from qrs.deployment.releases.releases import verify_release
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
from qrs.deployment.runtime.events_loop import frozen_runtime_identity
from qrs.io import publish_json, read_json
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock

from .protected_handoff import check_tickets, latest_snapshot, require_tail, required
from .session_inputs import _cycle_binding, _cycle_path, session_terms, verified_grant
from .stopped_orders import fresh_positions
from .stopped_session import Closeout, closing_history, journal, sender
from .strategy_handoff import digest
from .strategy_transfer import prepared_grant, verify_activation, verify_inheritance


def check_stop(events, permit, sequence):
    """原交接之后只接受一次管家崩溃停单，拒绝任意追加控制。"""
    required(
        len(events) == sequence == permit["binding"]["sequence"] + 1 and sequence >= 2,
        "接手后有额外控制或缺少管家停单",
    )
    prior_at, prior, _ = events[-2]
    at, halted, _ = events[-1]
    required(
        prior.state == "armed"
        and prior.operator == permit["operator"]
        and prior_at <= datetime.fromisoformat(permit["activated_at"]) <= at
        and halted.state == "halted"
        and halted.operator == "managed_gateway"
        and halted.trigger_source == "manual"
        and halted.reason == "gateway_managed_restart_requires_explicit_resume",
        "不属于已核实的受管启动故障",
    )


def stopped_process(settings, source, permit):
    """核对原受管启动命令、退出码和连接占用错误，绝不自动解除管家锁。"""
    from qrs.ops.configuration import load_config
    from qrs.ops.query import launch_digest, ops_status

    specs, _, _ = load_config(
        settings.config_root / "ops/services.yaml", settings=settings
    )
    candidates = [
        item
        for item in specs
        if item.deployment_id == source.deployment_id
        and item.tier == "trading_stateful"
        and permit["binding"]["sha256"] in item.command
    ]
    required(len(candidates) == 1, "无法核实原受管发布")
    (spec,) = candidates
    (row,) = [r for r in ops_status(settings) if r["service_id"] == spec.service_id]
    required(
        row["actual_state"] == "crashed_locked"
        and not row["pid"]
        and row["launch_digest"] == launch_digest(spec)
        and row["last_exit_code"] == 1
        and "IBKR API 错误 code=326, request=-1" in row["last_error_summary"]
        and datetime.fromisoformat(row["started_at"])
        <= datetime.fromisoformat(permit["activated_at"])
        <= datetime.fromisoformat(row["updated_at"])
        and not (Path("/proc") / str(permit["pid"])).exists(),
        "原接管进程、发布或退出原因不符",
    )
    return {
        key: row[key]
        for key in ("service_id", "launch_digest", "started_at", "last_error_summary")
    }


def initial_market(folder, grant, permit):
    """按原受管订阅还原席位和空分钟账，拒绝把已经交付过的分钟重新当成空账。"""
    connection = permit["connection"]
    required(connection.isalnum(), "原行情代次不合法")
    market = read_json(folder / "market.json")
    ready = read_json(folder / connection / "ready.json")
    opened = read_json(folder / connection / "opened.json")
    terms = grant["terms"]
    start = datetime.fromisoformat(terms["opened"])
    required(
        permit["ready"] == digest(ready) == opened["ready"] == market["ready"]
        and permit["pid"] == ready["pid"]
        and market["opened"]
        and ready["grant"] == digest(grant)
        and ready["connection"] == market["connection"] == connection
        and ready["revision"]
        == terms["revision"]["digest"]
        == opened["features"]["inputs"]["revision"]
        and permit["through"] == terms["opened"] == market["through"]
        and permit["tip"] is market["tip"] is None
        and market["count"] == 0
        and datetime.fromisoformat(ready["ready_at"])
        < start
        <= datetime.fromisoformat(market["at"])
        <= datetime.fromisoformat(permit["activated_at"])
        < start + timedelta(minutes=1),
        "已处理分钟、开盘或原订阅证据冲突",
    )
    rows = [r for r in ready["diagnostics"] if r["kind"] == "five_second_bar"]
    keys = [r["instrument_id"] for r in rows]
    required(
        rows
        and len(set(keys)) == len(rows)
        and {r["instrument_id"]: r["request"] for r in rows} == ready["requests"]
        and all(
            r["symbol"] + ".SMART" == r["instrument_id"]
            and datetime.fromisoformat(r["sent_at"]) < start
            for r in rows
        ),
        "原分钟集合或时点变化",
    )
    return dict(
        revision=permit["revision"],
        through=permit["through"],
        boundary=dict(
            connection=connection, ready=permit["ready"], interruption=digest(market)
        ),
        minute_state=dict(
            daily_symbols=keys,
            ledger={r["symbol"]: dict(count=0, volume=0) for r in rows},
        ),
    )


def verify_continuation(path, approval, binding):
    """继承的首日凭证链接原批准、原激活和独立接续回执。两份撤权均立即生效。"""
    link = approval["continuation"]
    name = link["source"]
    required(
        Path(name).name == name and name not in ("", ".", "..", binding["release"]),
        "原发布名称不合法",
    )
    original = path.parent.parent / name
    old = read_json(original / "cycle.json")
    active = read_json(original / "activated.json")
    prep = old["preparation"]
    terms = prep["terms"]
    permit, _ = verify_activation(original / "cycle.json", old, active["binding"])
    first = terms["session"] + ".json"
    daily = read_json(original / first)
    stamp = read_json(original / "prepared.json")
    now = datetime.fromisoformat(approval["approved_at"])
    grant = read_json(path.with_name(first))
    required(
        not (original / "cycle.revoked").exists()
        and not path.with_suffix(".revoked").exists()
        and link["activation"] == digest(permit)
        and name == permit["target"]
        and stamp["grant"] == digest(daily)
        and daily
        == dict(
            terms=terms,
            cycle=old,
            operator=old["operator"],
            granted_at=old["approved_at"],
        )
        and datetime.fromisoformat(old["approved_at"])
        <= datetime.fromisoformat(stamp["committed_at"])
        < datetime.fromisoformat(terms["opened"])
        <= datetime.fromisoformat(permit["activated_at"])
        <= now
        < datetime.fromisoformat(prep["takeover_before"])
        and binding
        == approval["binding"]
        == dict(
            permit["binding"],
            release=binding["release"],
            sha256=binding["sha256"],
            sequence=permit["binding"]["sequence"] + 2,
        )
        and approval["handoff"] == old["handoff"]
        and approval["operator"].strip()
        and grant
        == dict(
            cycle=approval,
            terms=dict(
                terms, release_id=binding["release"], release_sha256=binding["sha256"]
            ),
            operator=approval["operator"],
            granted_at=approval["approved_at"],
        )
        and read_json(path.with_name("resumed.json"))
        == dict(grant=digest(grant), sequence=binding["sequence"]),
        "原批准、账户控制、接续回执或唯一日包不符",
    )


def inherited_market(root, approval, store):
    """启动时再验两次交接和初始状态，不能重新导入旧票或用别的日包替代。"""
    link = approval["continuation"]
    name = link["source"]
    folder = root / "session-grants" / name
    path = folder / "cycle.json"
    old = read_json(path)
    permit = read_json(folder / "activated.json")
    source = journal(
        root,
        load_deployment_manifest(root / "release_bundles" / name / "deployment.yaml"),
    )
    previous = old["preparation"]["source"]
    ancestor = journal(
        root,
        load_deployment_manifest(
            root / "release_bundles" / previous / "deployment.yaml"
        ),
    )
    verify_inheritance(path, old, permit["binding"], source, ancestor)
    require_tail(source, 2, permit["checkpoint"])
    saved = source.latest_payload("vnpy_checkpoint")
    handoff, first = store.read_batch(0, None, limit=2)
    required(
        handoff.kind == "startup_continuation"
        and handoff.payload == link
        and first.kind == "vnpy_checkpoint"
        and first.digest == approval["checkpoint"]
        and first.payload
        == dict(
            saved,
            release=store.config.release_id,
            runtime_identity=link["runtime_identity"],
        ),
        "接续日志、原票或检查点变化",
    )
    proof = initial_market(
        folder, read_json(folder / (link["session"] + ".json")), permit
    )
    required(digest(proof) == link["market"], "原始分钟订阅变化")
    return proof


def reviewed_account(db, target, permit, transfer, prep, plan, state, sequence):
    """包括原任务在内的账户流水逐条核销，核对盘前至恢复前全部控制变化。"""
    events = control_chain(db)
    check_stop(events, permit, sequence)
    sender(db, target, permit["target"])
    prefix = len(events) - 2 - len(prep["closing_events"])
    entries = [
        BrokerStatementEntry.model_validate_json(body)
        for (body,) in db.execute("SELECT body FROM broker_statement_entries")
    ]
    received = {
        e.entry_id: e.model_dump(mode="json")
        for e in entries
        if e.client_order_id == plan.client
    }
    expected = {
        e["entry_id"]: e
        for e in transfer["reconciled"]["entries"]
        if e["client_order_id"] == plan.client
    }
    required(
        digest([raw for _, _, raw in events[:prefix]]) == prep["controls"]
        and [x.reason for _, x, _ in events[prefix:-2]] == prep["closing_events"]
        and all(x.operator == "system" for _, x, _ in events[prefix:-2])
        and closing_history(db, plan) == prep["history"]
        and received
        and received == expected
        and {k: v for k, v in state["variables"]["pos_data"].items() if v}
        == transfer["reconciled"]["retained"]
        and all(
            row["state"] in ("filled", "canceled", "rejected")
            for row in state["tickets"].values()
        ),
        "原账户控制、流水、持仓或终态不符",
    )
    return entries


def resume(
    settings, directory, sha, *, original, sequence, operator, confirm, waiting_pid=None
):
    """显式接续同一个已激活的模拟周期。交易端仍由独立管家命令启动。"""
    record = verify_release(directory, sha)
    target = load_deployment_manifest(directory / "deployment.yaml")
    dep = target.deployment_id
    registry = Deployments(settings)
    root = registry.directory(dep)
    bundles = root / "release_bundles"
    path = _cycle_path(registry, target)
    required(
        confirm is True
        and operator.strip()
        and target.environment == "paper"
        and target.broker.kind == "ibkr"
        and directory.resolve() == (bundles / target.release_id).resolve()
        and target.execution_policy.cycle_sessions
        and target.execution_policy.session_scoped
        and target.execution_policy.allow_order_submission
        and not target.observation_only
        and original not in (".", "..", "", target.release_id)
        and Path(original).name == original,
        "仅允许独占、已登记且明确确认的模拟周期",
    )
    require_admitted(settings, target)
    session = BrokerDeploymentSession(settings, target)
    clock = session.clock
    with exclusive_lock(root / "prepare-session.lock"), writer_lock(session):
        source = load_deployment_manifest(bundles / original / "deployment.yaml")
        required(
            source.release_id == original
            and source == target.model_copy(update={"release_id": original}),
            "只允许相同清单的修复版接续",
        )
        old_path = _cycle_path(registry, source)
        grant = prepared_grant(registry, source, clock.now())
        old = grant["cycle"]
        active = read_json(old_path.with_name("activated.json"))
        binding = active["binding"]
        permit, transfer = verify_activation(old_path, old, binding)
        previous = verify_release(bundles / original, binding["sha256"])
        required(
            {k: v for k, v in previous["files"].items() if "_frozen_plugins/" in k}
            == {k: v for k, v in record["files"].items() if "_frozen_plugins/" in k},
            "冻结插件变化",
        )
        prep = old["preparation"]
        plan = Closeout.model_validate(prep["request"])
        ancestor = journal(
            root, load_deployment_manifest(bundles / plan.release / "deployment.yaml")
        )
        prior = journal(root, source)
        verify_inheritance(old_path, old, binding, prior, ancestor)
        require_tail(prior, 2, permit["checkpoint"])
        state = prior.latest_payload("vnpy_checkpoint")
        from .protected_handoff import _waiting_pid

        review = path.with_name("startup_review.json")
        proof = dict(
            original=original,
            target=target.release_id,
            sha256=sha,
            operator=operator,
            sequence=sequence,
            activation=digest(permit),
        )
        if waiting_pid is None:
            fault = stopped_process(settings, source, permit)
        else:
            reviewed = read_json(review)
            fault = reviewed["fault"]
            required(
                reviewed == dict(proof, fault=fault)
                and type(waiting_pid) is int
                and _waiting_pid(settings, target, directory, sha, waiting_pid),
                "缺少原管家崩溃核准或目标未在等待授权",
            )
        market = initial_market(old_path.parent, grant, permit)
        day = grant["terms"]["session"]
        terms = session_terms(registry, target, day, permit["revision"], clock.now())
        daily = path.with_name(day + ".json")
        required(
            terms
            == dict(grant["terms"], release_id=target.release_id, release_sha256=sha)
            and not any(
                p.exists()
                for p in [
                    daily,
                    path,
                    path.with_name("resumed.json"),
                    path.with_suffix(".revoked"),
                    root / "journals" / target.release_id,
                ]
            ),
            "已有接管记录、撤权或首日输入变化",
        )
        session.require_known_outcomes()
        with closing(sqlite3.connect(session.database)) as db:
            reviewed_account(db, target, permit, transfer, prep, plan, state, sequence)
        try:
            session.connect()
            required(
                not session.armed and session.broker.health().healthy,
                "未确认整户只读连接",
            )
            fresh = session.observe(
                statement_start=datetime.fromisoformat(terms["opened"]),
                statement_end=clock.now(),
            )
            session.require_known_outcomes()
            with closing(sqlite3.connect(session.database)) as db:
                entries = reviewed_account(
                    db, target, permit, transfer, prep, plan, state, sequence
                )
                check_tickets(db, state, session.order_status)
                fresh_positions(
                    fresh, prep, plan, target.account_digest, entries, clock.now()
                )
        finally:
            session.disconnect()

        if waiting_pid is None:
            required(
                stopped_process(settings, source, permit) == fault,
                "核对期间原受管故障已变化",
            )
            with closing(sqlite3.connect(session.database)) as db:
                reviewed_account(
                    db, target, permit, transfer, prep, plan, state, sequence
                )
            publish_json(review, dict(proof, fault=fault))
            return dict(
                release=target.release_id,
                sequence=sequence,
                review=digest(read_json(review)),
                positions=len(fresh["positions"]),
                orders=len(fresh["open_orders"]),
                observed_at=fresh["account"]["observed_at"],
            )
        identity = frozen_runtime_identity(target, record["files"])
        link = dict(
            source=original,
            activation=digest(permit),
            market=digest(market),
            fault=fault,
            waiting_pid=waiting_pid,
            session=day,
            runtime_identity=identity,
            snapshot=digest(fresh),
            sequence=sequence,
        )
        store = EventJournal(
            JournalIdentity(
                deployment_id=dep,
                release_id=target.release_id,
                strategy_id=target.strategy_id,
                created_at=registry.get(dep).baseline_at,
            ),
            root / "journals" / target.release_id,
        )
        first = store.append_many(
            [
                ("startup_continuation", link, "restart:" + digest(link)),
                (
                    "vnpy_checkpoint",
                    dict(state, release=target.release_id, runtime_identity=identity),
                    "checkpoint:" + digest(link),
                ),
            ],
            expected_tail=(0, None),
        )[-1]
        expected = dict(
            binding, release=target.release_id, sha256=sha, sequence=sequence + 1
        )
        now = clock.now().isoformat()
        approval = dict(
            binding=expected,
            operator=operator,
            handoff=old["handoff"],
            approved_at=now,
            continuation=link,
            checkpoint=first.digest,
        )
        new = dict(cycle=approval, terms=terms, granted_at=now, operator=operator)
        inherited_market(root, approval, store)

        def guard(db, prior_stop):
            """账户事务内重新读否决、最新观察、原始凭证及日志尾部。"""
            latest = reviewed_account(
                db, target, permit, transfer, prep, plan, state, sequence
            )
            fresh_positions(
                fresh, prep, plan, target.account_digest, latest, clock.now()
            )
            control = registry.control(dep)
            required(
                prior_stop.state == "halted"
                and latest_snapshot(db) == fresh
                and control["revision"] == binding["control"]
                and control["state"] == "active"
                and registry.permits_submission(dep, clock.now())
                and _waiting_pid(settings, target, directory, sha, waiting_pid)
                and read_json(review) == reviewed
                and prepared_grant(registry, source, clock.now()) == grant
                and verify_activation(old_path, old, binding) == (permit, transfer)
                and not path.with_suffix(".revoked").exists()
                and read_json(path) == approval
                and read_json(daily) == new,
                "控制、账户、原始许可或交接事实变化",
            )
            require_tail(prior, 2, permit["checkpoint"])
            require_tail(store, 2, first.digest)
            cursor = db.execute(
                "UPDATE active_sender SET release=?,journal=? WHERE id=1 "
                "AND deployment=? AND release=? AND journal=? AND ledger=''",
                (target.release_id, target.release_id, dep, original, original),
            )
            required(cursor.rowcount == 1, "原发送者已变化")

        with exclusive_lock(prior.lock_path), exclusive_lock(store.lock_path):
            publish_json(path, approval)
            publish_json(daily, new)
            session.kill_switch.resume(confirm=True, operator=operator, guard=guard)
            required(
                _cycle_binding(registry, target) == expected, "接续后账户控制已变化"
            )
            publish_json(
                path.with_name("resumed.json"),
                dict(grant=digest(new), sequence=sequence + 1),
            )
            required(
                verified_grant(registry, target, day, clock.now()) == new,
                "首日接续复核失败",
            )
        return dict(
            release=target.release_id,
            revision=permit["revision"],
            sequence=sequence + 1,
            checkpoint=first.digest,
            approved_at=now,
        )


def main():
    """只允许从经核准的独立冻结目录执行。"""
    directory = Path(os.environ["QRS_RELEASE_ROOT"]).resolve()
    required(
        Path(__file__).resolve().is_relative_to(directory / "backend/src"),
        "须在冻结发布内执行",
    )
    print(
        json.dumps(
            resume(get_settings(), directory, **json.load(sys.stdin)),
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
