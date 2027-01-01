"""在暂停且停单的原账本上移交不同策略的原生检查点，冻结原登记并支持中断后补完登记。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from qrs.brokers.accounts.ownership import writer_lock
from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.risk.stop import control_chain
from qrs.deployment.controls.owner_recovery import Ledger
from qrs.deployment.controls.protected_handoff import required
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import DeploymentManifest
from qrs.deployment.definition.strategy_binding import _backup
from qrs.deployment.observation.broker_observation import account_database
from qrs.deployment.releases.input_revisions import require_session_input
from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock


def verify_target(
    root: Path, target: DeploymentManifest, binding: dict[str, Any]
) -> None:
    """只认当前登记的完整发布与用途，交接不能在原位修改权限。"""
    required(
        read_json(root / "releases" / (target.release_id + ".json")) == binding
        and binding["execution_policy"]
        == target.execution_policy.model_dump(mode="json"),
        "候选登记或权限变化",
    )


def preflight_execution(
    root: Path,
    target: DeploymentManifest,
    rule: Any,
    cp: dict[str, Any],
    opened: datetime,
    closed: datetime,
    revision: str | None,
    directory: Path,
) -> None:
    """执行候选另核新日包、原票合约、持续行情来源及时效。"""
    from qrs.deployment.runtime.market_inputs import ScheduledMarketInputs
    from qrs.plugins import plugin_entries

    now = datetime.now(UTC)
    policy = target.execution_policy
    expiry = policy.authorization_expires_at
    if not (target.strategy_id and target.deployment_hook and revision):
        raise ValueError("执行候选缺少策略、行情入口或本日日包")
    required(
        not target.observation_only
        and policy.allow_order_submission
        and policy.require_human_arm
        and expiry
        and now < opened < closed <= expiry
        and expiry.date() == closed.date()
        and directory.resolve()
        == (root / "release_bundles" / target.release_id).resolve()
        and len(set(target.symbols)) == len(target.symbols)
        and {o["request"]["symbol"] for o in cp["tickets"].values()}
        <= set(target.symbols),
        "执行候选须有时段授权、持续行情、原票合约和本日日包",
    )
    row = require_session_input(
        root / "session-inputs", revision, target.strategy_id, opened, now
    )
    required(
        row.symbols and set(row.symbols) <= set(target.symbols),
        "换版日包标的超出发布范围",
    )
    inputs = {}
    for name, ref in row.inputs.items():
        raw = Path(ref["path"]).read_bytes()
        required(hashlib.sha256(raw).hexdigest() == ref["sha256"], "交接日包内容已变更")
        row_input = json.loads(raw)
        if not isinstance(row_input, dict):
            raise ValueError("交接日包必须为对象")
        inputs[name] = row_input
    rule.preflight(inputs, opened.date().isoformat(), opened, row.symbols)
    factory = plugin_entries("qrs.deployment_hooks")[target.deployment_hook].load()
    source = factory(rule)
    required(isinstance(source, ScheduledMarketInputs), "需要持续行情调度入口")
    lineage = source.session_inputs(now)
    required(
        lineage["revision"] == revision
        and datetime.fromisoformat(lineage["session_open"]) == opened
        and datetime.fromisoformat(lineage["session_close"]) == closed,
        "持续行情绑定的时段或日包与交接不符",
    )


def verify_transfer(
    root: Path,
    target: DeploymentManifest,
    sha256: str,
    link: dict[str, Any],
    active: tuple[str, str, str, str] | None,
) -> dict[str, Any]:
    """重启和补登记均须看到同一笔已落账的交接、规则回执和新日志。"""
    from qrs.deployment.controls.strategy_handoff import digest

    name = target.release_id
    folder = root / "journals" / name
    signed = read_json(root / "strategy-handoffs" / name / "receipt.json")
    review = signed["review"]
    identity = JournalIdentity.model_validate(read_json(folder / "run.json"))
    journal = EventJournal(identity, folder, readonly=True)
    event = journal.event("transfer:" + name)
    checkpoint = journal.event("inherited:" + review["shutdown"])
    required(
        active == (target.deployment_id, name, name, "")
        and identity.deployment_id == target.deployment_id
        and identity.release_id == name
        and identity.strategy_id == target.strategy_id
        and review["to_release"] == name
        and review["account"] == target.account_digest
        and review["to_strategy"] == target.strategy_id
        and review["target_sha256"] == sha256
        and all(review[k] == v for k, v in link.items())
        and not review["observations_only"]
        and review["input_revision"]
        and signed["sha256"] == digest(review)
        and review["rule_sha256"] == digest(signed["rule_state"])
        and event
        and event.kind == "strategy_release_handoff"
        and checkpoint
        and checkpoint.kind == "vnpy_checkpoint"
        and checkpoint.previous_digest == event.digest
        and checkpoint.payload["variables"]["rule_state"] == signed["rule_state"]
        and event.payload
        == dict(
            **review,
            review_sha256=signed["sha256"],
            runtime_identity=checkpoint.payload["runtime_identity"],
        ),
        "换版回执、发送者或继承日志不一致",
    )
    return signed


def _registration(
    root: Path, path: Path, original: Deployment, target: DeploymentManifest
) -> None:
    """只替换策略身份。原始登记按字节备份，重复执行须满足同一身份。"""
    current = root / "deployment.json"
    previous = Deployment.model_validate_json(
        (path / "deployment.before.json").read_bytes()
    )
    updated = previous.model_copy(update={"strategy_id": target.strategy_id})
    if original == updated:
        return
    required(
        original == previous
        and current.read_bytes() == (path / "deployment.before.json").read_bytes(),
        "原部署登记已变化",
    )
    atomic_json(current, updated.model_dump(mode="json"))


def commit_transfer(
    root: Path,
    instance: Deployment,
    db: sqlite3.Connection,
    cp: dict[str, Any],
    converted: dict[str, Any],
    receipt: dict[str, Any],
    entries: list[BrokerStatementEntry],
    target: DeploymentManifest,
    record: dict[str, Any],
    key: str,
) -> None:
    """先固化新日志，再提交原账户发送归属。最后更新登记，期间新旧发布均不能交易。"""
    from qrs.deployment.runtime.events_loop import frozen_runtime_identity

    name = target.release_id
    path = root / "strategy-handoffs" / name
    required(
        receipt["input_revision"]
        and not target.observation_only
        and receipt["from_strategy"] == instance.strategy_id
        and receipt["to_strategy"] == target.strategy_id
        and receipt["to_release"] == name
        and target.execution_policy.allow_order_submission,
        "观察接收件禁止切换发送者",
    )
    original = (root / "deployment.json").read_bytes()
    required(Deployment.model_validate_json(original) == instance, "部署登记变化")
    _backup(path / "deployment.before.json", original)
    journal = EventJournal(
        JournalIdentity(
            deployment_id=instance.deployment_id,
            release_id=name,
            strategy_id=target.strategy_id,
            created_at=instance.baseline_at,
        ),
        root / "journals" / name,
    )
    identity = frozen_runtime_identity(target, record["files"])
    state = deepcopy(cp)
    state.pop("input_reference", None)
    state.update(
        release=name,
        runtime_identity=identity,
        symbols=[s + ".SMART" for s in target.symbols],
        last_bar=None,
        fees=sorted(
            set(cp.get("fees", []))
            | {
                e.entry_id
                for e in entries
                if e.kind == "fee" and e.linked_entry_id in cp["fills"]
            }
        ),
    )
    state["variables"]["rule_state"] = converted
    state["variables"]["target_data"] = {}
    events = [
        (
            "strategy_release_handoff",
            dict(**receipt, review_sha256=key, runtime_identity=identity),
            "transfer:" + name,
        ),
        ("vnpy_checkpoint", state, "inherited:" + receipt["shutdown"]),
    ]
    prior = [(e.kind, e.payload, e.event_id) for e in journal.iter_events()]
    required(prior == events[: len(prior)], "接收日志已有其他内容")
    for event in events[len(prior) :]:
        journal.append(*event)
    cursor = db.execute(
        "UPDATE active_sender SET release=?,journal=? WHERE id=1 AND deployment=? "
        "AND release=? AND journal=? AND ledger=''",
        (name, name, instance.deployment_id, receipt["release"], receipt["release"]),
    )
    required(cursor.rowcount == 1, "发送发布在移交期间变化")
    db.commit()
    _registration(root, path, instance, target)


def finish_registration(
    registry: Deployments,
    target: DeploymentManifest,
    key: str | None,
    sha256: str,
    link: dict[str, Any],
) -> dict[str, Any] | None:
    """只有数据库已提交同一移交而登记未写完时，才在原锁内修复登记。"""
    dep = target.deployment_id
    root = registry.directory(dep)
    path = root / "strategy-handoffs" / target.release_id
    if (
        not key
        or target.observation_only
        or not (path / "deployment.before.json").exists()
    ):
        return None
    with exclusive_lock(registry.root / "registry.lock"), registry.control_lock(dep):
        instance = registry.get(dep)
        database = account_database(registry.settings, instance)
        ledger = Ledger(registry.settings, database, target)
        with (
            writer_lock(ledger),
            closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db,
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT deployment,release,journal,ledger FROM active_sender WHERE id=1"
            ).fetchone()
            if active != (dep, target.release_id, target.release_id, ""):
                return None
            source = verify_transfer(root, target, sha256, link, active)
            review = source["review"]
            required(
                key == source["sha256"]
                and review["account"] == instance.account_digest
                and registry.control(dep)["state"] == "paused"
                and control_chain(db)[-1][1].state == "halted",
                "不能确认原移交、账户或停单状态",
            )
            _registration(root, path, instance, target)
            return dict(status="transferred_halted", sha256=key, **review)


def require_free_preparation(cycle, day):
    """同一部署同一首日只能有一份有效准备。换包先显式撤销原批准。"""
    for path in cycle.parent.parent.glob("*/cycle.json"):
        if path.with_suffix(".revoked").exists():
            continue
        prior = read_json(path)
        if "preparation" in prior:
            required(
                prior["preparation"]["terms"]["session"] != day,
                "同一首日已有停单下准备，请先核对原批准",
            )


def revoke_preparation(registry, target, sha, prepared, *, operator, reason):
    """盘前在原停单下终止指定准备。保留日包、原任务、账户控制和所有历史回执。"""
    from qrs.io import publish_json

    from .session_inputs import _cycle_binding, _cycle_path
    from .strategy_handoff import digest

    folder = registry.directory(target.deployment_id)
    cycle = _cycle_path(registry, target)
    with exclusive_lock(folder / "prepare-session.lock"):
        grant = prepared_grant(registry, target, datetime.now(UTC))
        approval = grant["cycle"]
        required(
            target.environment == "paper"
            and operator.strip()
            and reason.strip()
            and approval["binding"] == _cycle_binding(registry, target, preparing=True)
            and approval["binding"]["sha256"] == sha
            and digest(approval) == prepared
            and not cycle.with_name("transfer.json").exists()
            and not cycle.with_name("activated.json").exists(),
            "仅可撤销当前停单下、未交接的指定准备",
        )
        now = datetime.now(UTC)
        required(
            now < datetime.fromisoformat(grant["terms"]["opened"]), "盘前准备已到期"
        )
        receipt = dict(
            release=target.release_id,
            sha256=sha,
            preparation_sha256=prepared,
            revoked_at=now.isoformat(),
            operator=operator,
            reason=reason,
        )
        publish_json(cycle.with_suffix(".revoked"), receipt)
        return receipt


def seal_preparation(registry, target, release, approval, request):
    """在旧发送者停单期间签收唯一日包和有时限的接手条件，不改变原控制与发送权。"""
    from qrs.io import publish_json

    from .session_inputs import _cycle_path, _path, preflight_release, session_terms
    from .stopped_session import preview_closeout

    day = target.execution_policy.cycle_sessions[0]
    folder = registry.directory(target.deployment_id)
    now = datetime.fromisoformat(approval["approved_at"])
    terms = session_terms(registry, target, day, request["input_revision"], now)
    opened = datetime.fromisoformat(terms["opened"])
    deadline = datetime.fromisoformat(request["takeover_before"])
    required(
        target.broker.kind == "ibkr"
        and target.environment == "paper"
        and release.resolve()
        == (folder / "release_bundles" / target.release_id).resolve()
        and now < opened < deadline <= datetime.fromisoformat(terms["closed"])
        and approval["binding"]["sha256"] == terms["release_sha256"]
        and datetime.fromisoformat(terms["revision"]["committed_at"]) <= now,
        "准备必须在开盘前完成，接手期限须在同一常规时段内",
    )
    preflight_release(registry, release, terms, target)
    cycle = _cycle_path(registry, target)
    path = _path(registry, target, day)
    with exclusive_lock(folder / "prepare-session.lock"):
        if cycle.exists() or path.exists() or cycle.with_suffix(".revoked").exists():
            raise PermissionError("已签收或已撤销，不能再次准备")
        require_free_preparation(cycle, day)
        conditions = preview_closeout(registry, target, request, approval["binding"])
        prepared = dict(terms=terms, **conditions)
        record = dict(approval, preparation=prepared)
        grant = dict(
            terms=terms,
            cycle=record,
            operator=approval["operator"],
            granted_at=approval["approved_at"],
        )
        if datetime.now(UTC) >= opened:
            raise PermissionError("盘前审查结束时已过开盘")
        publish_json(cycle, record)
        publish_json(path, grant)
        committed = datetime.now(UTC)
        if committed >= opened:
            raise PermissionError("审批提交超过开盘截止")
        from .strategy_handoff import digest

        publish_json(
            cycle.with_name("prepared.json"),
            dict(grant=digest(grant), committed_at=committed.isoformat()),
        )
    return record


def prepared_grant(registry, target, now):
    """在停单下只读复核盘前原件和唯一日包，返回值只能用于建立行情。"""
    from .session_inputs import _cycle_path, _path, session_terms
    from .strategy_handoff import digest

    path = _cycle_path(registry, target)
    if path.with_suffix(".revoked").exists():
        raise PermissionError("周期已撤销")
    record = read_json(path)
    prep = record["preparation"]
    terms = prep["terms"]
    day = target.execution_policy.cycle_sessions[0]
    grant = read_json(_path(registry, target, day))
    stamp = read_json(path.with_name("prepared.json"))
    committed = datetime.fromisoformat(stamp["committed_at"])
    opened = datetime.fromisoformat(terms["opened"])
    required(
        grant
        == dict(
            terms=terms,
            cycle=record,
            operator=record["operator"],
            granted_at=record["approved_at"],
        )
        and stamp["grant"] == digest(grant)
        and committed < opened
        and datetime.fromisoformat(terms["revision"]["committed_at"])
        <= datetime.fromisoformat(record["approved_at"])
        <= committed
        <= now
        and now < datetime.fromisoformat(prep["takeover_before"])
        and terms
        == session_terms(registry, target, day, terms["revision"]["digest"], now)
        and record["binding"]["sha256"] == terms["release_sha256"],
        "盘前签收、唯一输入、时钟或接手期限变化",
    )
    return grant


def verify_activation(path, approval, binding):
    """准备凭证只有在已核身份完成受控交接后生效，新暂停、停单、换版均令它失效。"""
    from .strategy_handoff import digest

    permit = read_json(path.with_name("activated.json"))
    transfer = read_json(path.with_name("transfer.json"))
    review = permit["review"]
    prep = approval["preparation"]
    before = approval["binding"]
    opened = datetime.fromisoformat(prep["terms"]["opened"])
    actual = datetime.fromisoformat(permit["activated_at"])
    reviewed = datetime.fromisoformat(review["reviewed_at"])
    expected = dict(
        before,
        control=before["control"] + 1,
        sequence=before["sequence"] + 1 + len(prep["closing_events"]),
    )
    required(
        binding == expected == permit["binding"]
        and permit["prepared"]
        == digest(approval)
        == transfer["prepared"]
        == review["prepared"]
        and permit["operator"].strip()
        and permit["operator"] == transfer["operator"]
        and permit["source_tip"] == prep["source_tip"] == transfer["source_tip"]
        and transfer["source"] == prep["source"] == prep["request"]["release"]
        and transfer["source_sequence"] == prep["source_sequence"]
        and transfer["source_sha256"] == prep["source_sha256"]
        and transfer["original"] == prep["checkpoint"]
        and transfer["settlement"] == prep["settlement"]
        and transfer["claim"] == review["claim"]
        and transfer["reconciled"]["sale"] == review["ticket"]
        and review["client"] == prep["request"]["client"]
        and review["pid"] == permit["pid"]
        and permit["ready"] == transfer["ready"]
        and permit["revision"] == prep["terms"]["revision"]["digest"]
        and permit["target"] == before["release"] == transfer["target"]
        and transfer["sha256"] == before["sha256"]
        and opened
        <= reviewed
        <= actual
        < datetime.fromisoformat(prep["takeover_before"])
        and actual - reviewed < timedelta(seconds=60)
        and opened <= datetime.fromisoformat(transfer["reconciled_at"]) <= actual
        and permit["receipt"] == digest(transfer),
        "未核实盘前计划的交接或控制已变化",
    )
    return permit, transfer


def verify_inheritance(path, approval, binding, store, source):
    """接手及重启时核对旧停机到初始检查点的连接。每笔写出无需遍历历史事件。"""
    from .strategy_handoff import digest

    permit, transfer = verify_activation(path, approval, binding)
    proof = permit["receipt"]
    closed = source.event("stopped:" + proof)
    inherited = store.event("inherited:" + proof)
    saved = store.event("checkpoint:" + proof)
    required(
        closed
        and inherited
        and saved
        and source.config.release_id == transfer["source"]
        and store.config.release_id == transfer["target"]
        and closed.kind == "vnpy_shutdown"
        and closed.payload
        == dict(
            state="verified", transfer=proof, source_checkpoint=transfer["original"]
        )
        and inherited.kind == "prepared_cycle_transfer"
        and inherited.sequence == 1
        and inherited.payload
        == dict(
            transfer=proof,
            shutdown=closed.digest,
            source=transfer["source"],
            target=transfer["target"],
        )
        and saved.kind == "vnpy_checkpoint"
        and saved.sequence == 2
        and saved.previous_digest == inherited.digest
        and saved.digest == permit["checkpoint"]
        and digest(saved.payload) == transfer["checkpoint"],
        "原发布停机、继承记录与初始检查点不一致",
    )
