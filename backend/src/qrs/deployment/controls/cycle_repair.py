"""模拟周期修复后的原凭证复核。同日只接续已核清的中断，收盘后只承接尚未开盘的时段。"""

from datetime import datetime
from pathlib import Path

from qrs.io import publish_json, read_json

from .protected_handoff import require_tail, required
from .session_inputs import session_terms
from .strategy_handoff import digest


def check_settlement(source, review, checkpoint, now):
    """串起原授权、原始收盘、账户核对与已提交的结算，拒绝结算后另有交易或未消费的成交。"""
    day = review["closed_session"]
    auth = source.event("session:" + day)
    proof = source.event("ledger:" + day)
    receipt = source.event("settlement-input:" + day)
    closed = source.event("settled:" + day)
    required(
        auth
        and proof
        and receipt
        and closed
        and checkpoint
        and auth.kind == "session_authorization"
        and auth == source.latest_event("session_authorization")
        and digest(auth.payload) == review["cycle_grant"]
        and auth.payload["terms"]["release_id"] == source.config.release_id
        and auth.payload["terms"]["session"] == day
        and auth.payload["terms"]["revision"]["digest"] == review["revision"]
        and receipt.kind == "session_receipt"
        and proof.kind == "session_reconciled"
        and closed.kind == "session_closed"
        and closed.digest == review["settlement"]
        and auth.sequence
        < receipt.sequence
        < proof.sequence
        < closed.sequence
        < checkpoint.sequence,
        "前场授权、收盘原件、核账或结算不完整",
    )
    raw = receipt.payload
    event = raw["event"]
    decision = event["decision"]
    key = event["event_id"]
    last = source.latest_event("strategy_input")
    complete = source.event("complete:" + key)
    status = proof.payload
    cp = checkpoint.payload
    close = datetime.fromisoformat(auth.payload["terms"]["closed"])
    required(
        last
        and last.event_id == "context:" + key
        and last.payload["features"]["event_kind"] == "close"
        and last.payload["features"]["session_inputs"] == raw["inputs"]
        and last.payload["input_version"]
        == decision["input_version"]
        == review["revision"]
        and source.latest_payload("deployment_input") == event
        and complete
        and complete.kind == "deployment_complete"
        and complete.payload == dict(event_id=key, settlement=day)
        and proof.sequence < last.sequence < complete.sequence < closed.sequence
        and raw["session"] == status["session"] == day
        and status["authorization"] == auth.digest
        and closed.payload["result"]
        and closed.payload
        == dict(
            status,
            receipt=receipt.digest,
            received_at=raw["received_at"],
            source_at=decision["signal_at"],
            result=closed.payload["result"],
        )
        and close
        == datetime.fromisoformat(decision["signal_at"])
        <= datetime.fromisoformat(raw["received_at"])
        <= datetime.fromisoformat(status["at"])
        <= now
        and status["fills"] == sorted(cp["fills"]) == sorted(cp["fill_progress"])
        and all(row["confirmed"] for row in status["protection"])
        and not cp["unreported"]
        and not (source.latest_payload("protection_state") or {}).get("active")
        and not any(
            source.iter_kind_events(
                {
                    "vnpy_action",
                    "vnpy_submission",
                    "execution_protection",
                    "session_pending",
                    "session_restricted",
                    "order_processing_result",
                },
                after_sequence=closed.sequence,
            )
        ),
        "前场收盘身份、实际时刻、成交进度或保护责任不符",
    )
    return last


def settled_source(store, grant, rule):
    """跨日首次核账回到原日志取证。目标只保存交接及检查点，不能冒充原发布签发凭证。"""
    from qrs.deployment.definition.deployments import JournalIdentity
    from qrs.storage.event_journal import EventJournal

    link = grant["cycle"]["repair"]
    day = link["closed_session"]
    record = store.event("protected:" + store.config.release_id)
    required(
        record and record.kind == "protected_release_handoff", "新版本缺少收盘交接"
    )
    handoff = record.payload
    review = handoff["inline_review"]
    inherited = store.event("inherited:" + handoff["checkpoint"])
    required(
        handoff["to_release"] == store.config.release_id
        and handoff["from_release"] == link["source"]
        and handoff["source_tip"] == link["source_tip"]
        and handoff["target_sha"] == grant["terms"]["release_sha256"]
        and inherited
        and inherited.kind == "vnpy_checkpoint"
        and inherited.digest == link["checkpoint"]
        and review["settlement"] == link["settlement"]
        and review["cycle_grant"] == link["grant"]
        and review["closed_session"] == day
        and grant["terms"]["session"]
        == grant["cycle"]["binding"]["policy"]["cycle_sessions"][1],
        "跨日原件、检查点或下一场授权不符",
    )
    folder = store.run_directory.parent / link["source"]
    identity = JournalIdentity.model_validate(read_json(folder / "run.json"))
    required(
        identity == store.config.model_copy(update={"release_id": link["source"]}),
        "原结算日志与交接身份不符",
    )
    source = EventJournal(identity, folder, readonly=True)
    require_tail(source, handoff["source_sequence"], link["source_tip"])
    auth = source.event("session:" + day)
    closed = source.event("settled:" + day)
    required(
        auth
        and digest(auth.payload) == link["grant"]
        and closed
        and closed.kind == "session_closed"
        and closed.digest == link["settlement"]
        and rule.session_settlement(day) == closed.payload["result"],
        "原授权、结算结果或恢复的策略状态不符",
    )
    return source, auth.payload["cycle"]


def check_interruption(source, pending, pending_id, review, last, checkpoint, shutdown):
    """只接受未交给策略的单条报价。重新确认已撤单、已处理回报和原持仓检查点。"""
    original = source.event("input:" + pending_id)
    grant = source.latest_event("session_authorization")
    stopped = source.latest_event("observation_complete")
    result = source.latest_event("order_processing_result")
    required(
        pending == {pending_id}
        and pending_id.startswith("quotes:")
        and original
        and grant
        and stopped
        and result
        and shutdown
        and last
        and checkpoint
        and grant.sequence < stopped.sequence < original.sequence
        and original.sequence < result.sequence < checkpoint.sequence
        and checkpoint.sequence < shutdown.sequence < last.sequence
        and last.kind == "shutdown_repair"
        and last.payload
        == dict(
            state="verified", authorization="halted", release=source.config.release_id
        )
        and not original.payload["quotes"]
        and original.payload["event_id"] == pending_id
        and original.payload["decision"]["features"]["event_kind"] == "quote"
        and stopped.payload["acknowledged"] is True
        and not stopped.payload.get("invalidation")
        and not source.event("context:" + pending_id)
        and not source.event("committed:" + pending_id)
        and not source.event("consumed:" + pending_id)
        and not any(
            source.iter_kind_events(
                {
                    "strategy_input",
                    "vnpy_submission",
                    "vnpy_action",
                    "execution_protection",
                },
                after_sequence=original.sequence,
            )
        ),
        "行情已交付、撤单后仍有动作或未完成停机核实",
    )
    row = result.payload
    cp = checkpoint.payload
    ticket = cp["tickets"][row["order_id"]]
    first = source.event("session:" + grant.payload["terms"]["session"])
    required(
        first
        and first.digest == grant.digest
        and digest(grant.payload) == review["cycle_grant"]
        and grant.payload["terms"]["revision"]["digest"] == review["revision"]
        and row["receipt"] == ticket
        and ticket["state"] == "canceled"
        and ticket["broker_status"] in {"Cancelled", "ApiCancelled"}
        and ticket["request"]["side"] == "buy"
        and ticket["request"]["condition"]
        and ticket["request"]["client_order_id"] == row["client_id"]
        and cp["unreported"] == []
        and set(cp["fill_progress"]) == set(cp["fills"])
        and not (source.latest_payload("protection_state") or {}).get("active"),
        "撤单、原日包或成交保护回执不全",
    )


def _original(path, name, day, before):
    """按已签收的原发布校验首日授权来源，后到撤权立即生效。"""
    from .startup_recovery import verify_continuation

    required(
        name not in ("", ".", "..", path.parent.name) and Path(name).name == name,
        "原发布路径非法",
    )
    root = path.parent.parent / name
    old_path = root / "cycle.json"
    grant = read_json(root / (day + ".json"))
    cycle = read_json(old_path)
    required(
        not old_path.with_suffix(".revoked").exists()
        and not path.with_suffix(".revoked").exists()
        and cycle == grant["cycle"]
        and ("continuation" in cycle) != ("repair" in cycle)
        and "preparation" not in cycle
        and cycle["binding"]["sequence"] < before
        and cycle["binding"]["release"] == name
        and grant["terms"]["session"] == day
        and cycle["binding"]["policy"]["cycle_sessions"][0] == day,
        "缺少原接续周期、原首日凭证或已有撤权",
    )
    if "continuation" in cycle:
        verify_continuation(old_path, cycle, cycle["binding"])
    else:
        verify_repaired_cycle(old_path, cycle, cycle["binding"])
    return grant


def _check_closed_window(path, link, old, stamp):
    """只允许在已结算首日与下一交易日之间换版。原发布不能已签发后续凭证。"""
    import exchange_calendars as calendars

    days = old["cycle"]["binding"]["policy"]["cycle_sessions"]
    previous = path.parent.parent / old["terms"]["release_id"]
    required(
        len(days) > 1
        and link["closed_session"] == days[0]
        and len(link["settlement"]) == 64
        and not path.with_name(days[0] + ".json").exists()
        and not any((previous / (day + ".json")).exists() for day in days[1:])
        and datetime.fromisoformat(old["terms"]["closed"])
        <= stamp
        < calendars.get_calendar("XNYS").session_open(days[1]).to_pydatetime(),
        "原时段未结束、已签收后续日包或已到下次开盘",
    )


def review_closed_cycle(registry, manifest, previous, review, stop_event, now):
    """交出发送权前重验原周期和已提交的原日包，不为已收盘时段创建新授权。"""
    from qrs.deployment.releases.input_revisions import require_session_input

    from .session_inputs import _cycle_path, verified_inputs

    path = _cycle_path(registry, manifest)
    day = manifest.execution_policy.cycle_sessions[0]
    old = _original(path, previous, day, stop_event)
    _check_closed_window(path, review, old, now)
    terms = old["terms"]
    row = require_session_input(
        registry.directory(manifest.deployment_id) / "session-inputs",
        review["revision"],
        manifest.strategy_id,
        datetime.fromisoformat(terms["opened"]),
        now,
    )
    required(
        review["cycle_grant"] == digest(old)
        and terms["deployment_id"] == manifest.deployment_id
        and terms["account_digest"] == manifest.account_digest
        and terms["release_sha256"] == review["from_sha"]
        and terms["revision"] == row.model_dump(mode="json")
        and not any(
            path.with_name(d + ".json").exists()
            for d in manifest.execution_policy.cycle_sessions
        ),
        "原发布、账户、日包或待签收时段已改变",
    )
    verified_inputs(terms)
    return old


def verify_repaired_cycle(path, approval, binding):
    """每次授权复查前后两版及更早的批准。仅允许修复包和控制版本发生已签收的改变。"""
    link = approval["repair"]
    day = binding["policy"]["cycle_sessions"][0]
    old = _original(path, link["source"], day, binding["sequence"])
    prior = old["cycle"]["binding"]
    stamp = approval["approved_at"]
    required(
        link["grant"] == digest(old)
        and binding
        == approval["binding"]
        == dict(
            prior,
            release=binding["release"],
            sha256=binding["sha256"],
            control=prior["control"] + 2,
            sequence=link["stop_event"] + 1,
        )
        and prior["sequence"] < link["stop_event"]
        and approval["handoff"] == old["cycle"]["handoff"]
        and approval["operator"].strip()
        and datetime.fromisoformat(old["granted_at"]) <= datetime.fromisoformat(stamp),
        "持仓接续改变原周期、控制或交接人",
    )
    resumed = read_json(path.with_name("resumed.json"))
    if "closed_session" in link:
        _check_closed_window(path, link, old, datetime.fromisoformat(stamp))
        required(
            resumed == dict(cycle=digest(approval), sequence=binding["sequence"]),
            "收盘后接续回执与批准不符",
        )
        return
    current = read_json(path.with_name(day + ".json"))
    required(
        datetime.fromisoformat(stamp) < datetime.fromisoformat(old["terms"]["closed"])
        and current
        == dict(
            terms=dict(
                old["terms"],
                release_id=binding["release"],
                release_sha256=binding["sha256"],
            ),
            cycle=approval,
            operator=approval["operator"],
            granted_at=stamp,
        )
        and resumed == dict(grant=digest(current), sequence=binding["sequence"]),
        "持仓接续改变原周期、控制、日包或截止时间",
    )


def publish_repair(registry, manifest, receipt, checkpoint, operator, now, db):
    """在原账户控制事务中绑定修复版本，原发送者、授权和交接停止点均已复查。"""
    from qrs.brokers.risk.stop import control_chain

    from .session_inputs import _cycle_path

    path = _cycle_path(registry, manifest)
    day = manifest.execution_policy.cycle_sessions[0]
    review = receipt["inline_review"]
    settled = "closed_session" in review
    if settled:
        prior = review_closed_cycle(
            registry,
            manifest,
            receipt["from_release"],
            review,
            receipt["stop_event"],
            now,
        )
    else:
        prior = _original(path, receipt["from_release"], day, receipt["stop_event"])
        terms = session_terms(registry, manifest, day, receipt["revision"], now)
        required(
            terms
            == dict(
                prior["terms"],
                release_id=manifest.release_id,
                release_sha256=receipt["target_sha"],
            )
            and now < datetime.fromisoformat(terms["closed"]),
            "同日接续已过期或改变首日凭证",
        )
    previous = prior["cycle"]["binding"]
    events = control_chain(db)
    required(
        len(events) == receipt["stop_event"]
        and events[previous["sequence"] - 1][1].state == "armed"
        and all(t[1].state == "halted" for t in events[previous["sequence"] :])
        and receipt["paused_revision"] == previous["control"] + 1
        and review["cycle_grant"] == digest(prior)
        and review["from_sha"] == prior["terms"]["release_sha256"]
        and review["to_sha"] == receipt["target_sha"]
        and receipt["revision"] == review["revision"]
        and operator.strip(),
        "原批准、首日凭证、故障停单或控制版本已变化",
    )
    binding = dict(
        previous,
        release=manifest.release_id,
        sha256=receipt["target_sha"],
        control=receipt["paused_revision"] + 1,
        sequence=receipt["stop_event"] + 1,
    )
    link = dict(
        source=receipt["from_release"],
        grant=digest(prior),
        stop_event=receipt["stop_event"],
        source_tip=receipt["source_tip"],
        checkpoint=checkpoint.digest,
    )
    if settled:
        link.update(closed_session=day, settlement=review["settlement"])
    stamp = read_json(path)["approved_at"] if path.exists() else now.isoformat()
    approval = dict(
        binding=binding,
        repair=link,
        handoff=prior["cycle"]["handoff"],
        operator=operator,
        approved_at=stamp,
    )
    required(datetime.fromisoformat(stamp) <= now, "接续审批时钟无效")
    files = {path: approval}
    if settled:
        resume = dict(cycle=digest(approval), sequence=binding["sequence"])
    else:
        grant = dict(cycle=approval, terms=terms, operator=operator, granted_at=stamp)
        files[path.with_name(day + ".json")] = grant
        resume = dict(grant=digest(grant), sequence=binding["sequence"])
    files[path.with_name("resumed.json")] = resume
    for file, value in files.items():
        if file.exists():
            required(read_json(file) == value, "接续已存在不同凭证")
        else:
            publish_json(file, value)
    verify_repaired_cycle(path, approval, binding)
