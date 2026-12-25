"""同日比赛模拟盘的显式持仓交接。原停机已核实，保护规则和订单不变，保持停单。"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal

from qrs.brokers.accounts.evidence import handoff_version
from qrs.brokers.accounts.ownership import writer_lock
from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
from qrs.brokers.orders.identity import OrderBook
from qrs.brokers.risk.stop import control_chain
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import load_deployment_manifest
from qrs.deployment.releases.releases import verify_release
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal
from qrs.storage.locking import exclusive_lock


def required(condition, message):
    """授权与证据检查在优化模式也有效。"""
    if not condition:
        raise ValueError(message)


def _closed_stop_cancel(state, action, result):
    """仅允许停机时本地退役的撤单，且原保护票已全成、仓位已清。"""
    work = state["instructions"]
    if len(work["retired"]) != 1:
        return False
    key = work["retired"][0]
    intent = work["intents"].get(key)
    if not intent or intent != action or intent["action"] != "cancel":
        return False
    target = intent["target_client_order_id"]
    ticket = work["done"].get(target)
    if not ticket or ticket not in state["tickets"]:
        return False
    order = BrokerOrderStatus.model_validate(state["tickets"][ticket])
    req = order.request
    return (
        key not in work["done"]
        and intent["client_order_id"] == key
        and req.client_order_id == target == result["client_id"]
        and order.order_id == ticket == result["order_id"]
        and order.state == result["status"] == "filled"
        and order.filled_quantity == req.quantity == Decimal(intent["quantity"])
        and req.side == "sell"
        and req.reduce_only
        and intent["reduce_only"]
        and req.order_type == intent["order_type"] == "stop"
        and req.symbol == intent["symbol"]
        and req.stop_price == Decimal(intent["stop_price"])
        and state["variables"]["pos_data"].get(req.symbol + ".SMART") == 0
    )


def reviewed_checkpoint(source, tip, pending_id, now):
    """接受正常停机、已核清的单个报价或无决策轮询中断。拒绝遗留可执行动作。"""
    pending = set()
    inputs = []
    last = None
    for event in source.iter_events():
        last = event
        if event.kind == "deployment_input":
            pending.add(event.event_id.removeprefix("input:"))
        if event.kind == "deployment_complete":
            pending.remove(event.event_id.removeprefix("complete:"))
        if event.kind in {
            "strategy_input",
            "inherited_strategy_input",
        } and event.payload["features"]["event_kind"] in {
            "minute",
            "preopen",
            "warmup",
        }:
            inputs.append(event)
    cp = source.latest_event("vnpy_checkpoint")
    stop = source.latest_event("vnpy_shutdown")
    context = source.latest_payload("strategy_input")
    closed_cancel = False
    if pending_id is None:
        required(
            not pending
            and last
            and stop
            and last.digest == stop.digest
            and cp
            and cp.sequence < stop.sequence
            and context,
            "未核清正常停机或仍有待定输入",
        )
    elif pending_id.startswith("poll-"):
        original = source.event("input:" + pending_id)
        result = source.latest_event("order_processing_result")
        action = source.latest_event("vnpy_action")
        required(
            pending == {pending_id}
            and original
            and result
            and action
            and cp
            and stop
            and last
            and last.digest == stop.digest
            and original.payload == dict(event_id=pending_id, decision=None, quotes=[])
            and original.sequence
            < result.sequence
            < action.sequence
            < cp.sequence
            < stop.sequence
            and source.latest_event("strategy_input").sequence < original.sequence
            and not any(
                source.iter_kind_events(
                    {"vnpy_submission"}, after_sequence=original.sequence
                )
            )
            and _closed_stop_cancel(
                cp.payload, action.payload["action"], result.payload
            ),
            "空轮询中断后的成交、保护撤单或停机未核清",
        )
        closed_cancel = True
    else:
        original = source.event("input:" + pending_id)
        decision = source.event("context:" + pending_id)
        submitted = source.latest_event("vnpy_submission")
        required(
            last
            and last.kind == "shutdown_repair"
            and last.payload["state"] == "verified"
            and last.payload["authorization"] == "halted"
            and pending == {pending_id}
            and pending_id.startswith("quotes:")
            and original
            and decision
            and submitted
            and cp
            and stop
            and original.sequence
            < decision.sequence
            < submitted.sequence
            < cp.sequence
            < stop.sequence
            < last.sequence
            and decision.payload == context
            and any(
                e.payload["client_id"] in cp.payload["instructions"]["done"]
                for e in source.iter_kind_events(
                    {"vnpy_submission"},
                    after_sequence=decision.sequence,
                    through_sequence=cp.sequence,
                )
            ),
            "未核清原输入与回报",
        )
    required(
        last.digest == tip
        and stop.payload["state"] == "verified"
        and source.latest_payload("observation_started")["event_id"]
        == source.latest_payload("observation_complete")["event_id"],
        "原停机、检查点、未结输入或停机修复原件变化",
    )
    state = cp.payload
    work = state["instructions"]
    market = source.latest_payload("market_input_state")["state"]
    health = source.latest_payload("market_health")
    required(
        state["release"] == source.config.release_id
        and state["runtime_identity"]
        == source.latest_payload("deployment_contract")["runtime_identity"]
        and state["input_reference"]["version"] == context["input_version"]
        and set(work["intents"]) == set(work["done"]) | set(work["retired"])
        and (not work["retired"] or closed_cancel)
        and set(work["done"].values()) == set(state["tickets"])
        and all(
            datetime.fromisoformat(v["expires"]) <= now for v in health["conditions"]
        )
        and datetime.fromisoformat(health["session_open"])
        <= now
        < datetime.fromisoformat(health["session_close"])
        and not market["bars"]
        and not market["late"]
        and not market["input"]["close_emitted"],
        "仍有未结动作、分钟原件或有效入场条件",
    )
    return cp, inputs, market


def protected_positions(checkpoint, observation, account, retained):
    """本地保护必须逐张与原生工作单同票同引用，原生只读视图不推断本地减仓标志。"""
    positions = {
        k.removesuffix(".SMART"): Decimal(str(v))
        for k, v in checkpoint["variables"]["pos_data"].items()
        if v
    }
    held = {p["symbol"]: Decimal(p["quantity"]) for p in observation["positions"]}
    required(
        observation["account"]["account_id"] == account
        and observation["positions_complete"] is True
        and len(held) == len(observation["positions"])
        and positions
        and not positions.keys() & retained.keys()
        and held == (retained | positions)
        and all(v > 0 for v in held.values()),
        "账户或持仓与停机检查点不符",
    )
    stops = {}
    for raw in checkpoint["tickets"].values():
        status = BrokerOrderStatus.model_validate(raw)
        req = status.request
        if status.state == "filled":
            required(status.filled_quantity == req.quantity, "原票成交未齐")
            continue
        required(
            status.state == "open"
            and status.broker_status in {"Submitted", "PreSubmitted"}
            and not status.filled_quantity
            and req.reduce_only
            and req.side == "sell"
            and req.order_type == "stop"
            and req.time_in_force == "gtc"
            and req.stop_price
            and req.stop_price > 0
            and req.quantity == positions.get(req.symbol)
            and req.symbol not in stops,
            "持仓缺少独立全额止损或仍有普通单",
        )
        stops[req.symbol] = status
    required(
        stops.keys() == positions.keys()
        and len(stops) == len(observation["open_orders"]),
        "止损覆盖不足",
    )
    for raw in observation["open_orders"]:
        actual = BrokerOrderStatus.model_validate(raw)
        saved = stops.pop(actual.request.symbol)
        required(
            actual.state == "open"
            and actual.broker_status in {"Submitted", "PreSubmitted"}
            and not actual.filled_quantity
            and actual.order_id == saved.order_id
            and all(
                getattr(actual.request, k) == getattr(saved.request, k)
                for k in (
                    "client_order_id",
                    "symbol",
                    "side",
                    "order_type",
                    "quantity",
                    "time_in_force",
                    "stop_price",
                    "limit_price",
                )
            ),
            "券商保护单与原票不一致",
        )
    return {k: str(v) for k, v in positions.items()}


def import_verified_state(source, destination, checkpoint, inputs, receipt):
    """新日志只引入只读特征及完整策略状态，保留源摘要，永不生成决策或完成事件。"""
    import copy

    state = copy.deepcopy(checkpoint.payload)
    if window := receipt.get("window"):
        params = state["variables"]["rule_state"]["parameters"]
        required(
            params["entry_window_minutes"] == window["before"], "检查点窗口与原版本不符"
        )
        params["entry_window_minutes"] = window["after"]
    ref = state["input_reference"]
    required(
        destination.config.release_id == receipt["to_release"]
        and source.config.release_id == receipt["from_release"]
        and checkpoint.digest == receipt["checkpoint"],
        "检查点或交接目标变化",
    )
    required(
        sum(
            e.digest == ref["digest"]
            and e.event_id == ref["event_id"]
            and e.payload["input_version"] == ref["version"]
            for e in inputs
        )
        == 1,
        "日包引用与原件不一致",
    )
    required(all(e.sequence < checkpoint.sequence for e in inputs), "输入晚于检查点")
    prior = list(destination.iter_events())
    expected = [("protected_release_handoff", "protected:" + receipt["to_release"])]
    expected.extend(("inherited_strategy_input", e.event_id) for e in inputs)
    expected.append(("vnpy_checkpoint", "inherited:" + checkpoint.digest))
    required(
        [(e.kind, e.event_id) for e in prior] == expected[: len(prior)],
        "目标已有其他运行记录",
    )
    if prior:
        fixed = prior[0].payload
        variable = {"history_end", "verified_at", "execution_evidence"}
        required(
            set(fixed) == set(receipt)
            and all(fixed[k] == receipt[k] for k in fixed if k not in variable),
            "目标与已准备的原件不一致",
        )
        receipt = fixed
    destination.append(
        "protected_release_handoff", receipt, "protected:" + receipt["to_release"]
    )
    for event in inputs:
        saved = destination.append(
            "inherited_strategy_input", event.payload, event.event_id
        )
        if event.event_id == ref["event_id"]:
            ref["digest"] = saved.digest
    state["release"] = receipt["to_release"]
    return destination.append(
        "vnpy_checkpoint", state, "inherited:" + checkpoint.digest
    )


def check_tickets(db, state, read_status=None):
    """比对全部本地原票与回报，检查实际成交数量、原币费用和检查点消费集合。"""
    book = OrderBook(db)
    entries = [
        BrokerStatementEntry.model_validate_json(row[0])
        for row in db.execute("SELECT body FROM broker_statement_entries")
    ]
    matched = set()
    for ticket, raw in state["tickets"].items():
        status = BrokerOrderStatus.model_validate(raw)
        client = book.resolve(ticket, status.request)
        if read_status:
            current = read_status(ticket, status.request)
            required(
                current.state == status.state
                and current.filled_quantity == status.filled_quantity
                and current.order_id == ticket
                and current.request == status.request,
                "原票终态或已成交数量变化",
            )
        fills = list(book.fills(entries, client))
        required(
            sum(abs(t.quantity) for t in fills) == status.filled_quantity,
            "逐笔成交与累计不符",
        )
        for t in fills:
            required(
                t.symbol == status.request.symbol
                and (t.quantity > 0) == (status.request.side == "buy")
                and t.entry_id not in matched
                and (
                    t.commission is not None
                    or sum(
                        f.kind == "fee"
                        and f.linked_entry_id == t.entry_id
                        and f.commission is not None
                        and f.currency == t.currency
                        for f in entries
                    )
                    == 1
                ),
                "成交或费用未核清",
            )
            matched.add(t.entry_id)
    required(matched == set(state["fills"]), "策略已消费成交身份不一致")


def require_tail(journal, sequence, digest):
    """锁内核对完整日志末尾，任意种类的后继记录均使旧核验失效。"""
    required(not journal.read_batch(sequence, digest, 1), "核验后日志已有后继记录")


def latest_snapshot(db):
    """取同账户账本刚写入的完整观察。"""
    row = db.execute(
        "SELECT body FROM broker_observations ORDER BY at DESC LIMIT 1"
    ).fetchone()
    required(row, "缺少交接账户观察")
    return json.loads(row[0])


def verify_stop(db, sequence):
    """只核准系统故障及其自动收尾链，拒绝后到人工停单和风险否决。"""
    events = control_chain(db)
    required(len(events) == sequence and sequence > 0, "停单审计水位变化")
    for _, item, _ in reversed(events):
        if item.state == "armed":
            break
        required(
            item.operator == "system"
            and item.trigger_source == "manual"
            and (
                item.reason
                in {
                    "strategy_session_stopping",
                    "strategy_session_finished_requires_review",
                    "unfinished_strategy_shutdown",
                }
                or (item.reason or "").startswith("strategy_runtime_failed:")
            ),
            "包含未授权的停单或风控",
        )
    required(events[-1][1].state == "halted", "账户未停单")


def reviewed_parameters(previous, manifest, window, now):
    """按冻结的交易日核对单日入场窗口。预算、风控、输入和其他策略字段必须完全相同。"""
    expected = previous.model_copy(update={"release_id": manifest.release_id})
    if window is not None:
        import exchange_calendars as xcals

        calendar = xcals.get_calendar("XNYS")
        opening = calendar.session_open(window["session"]).to_pydatetime()
        close = calendar.session_close(window["session"]).to_pydatetime()
        before = previous.strategy_parameters["entry_window_minutes"]
        after = int((close - opening).total_seconds() / 60)
        expires = previous.execution_policy.authorization_expires_at
        required(
            window
            == dict(session=opening.date().isoformat(), before=before, after=after)
            and type(before) is int
            and 0 < before < after
            and opening <= now < close
            and expires
            and close <= expires < close + timedelta(days=1)
            and manifest.environment == "paper",
            "仅允许明确批准的当日入场窗口延长至交易所收盘",
        )
        expected = expected.model_copy(
            update={
                "strategy_parameters": {
                    **previous.strategy_parameters,
                    "entry_window_minutes": after,
                }
            }
        )
    required(expected == manifest, "持仓交接的参数、身份或授权不符")


def handoff_protected_paper(
    session,
    *,
    previous,
    target_sha,
    tip,
    pending_id,
    retained,
    stop_event,
    revision,
    cash,
    window=None,
    confirm=False,
):
    """原写锁内复核同账户持仓、原票、历史与新旧清单。只移交停单中的模拟发送者。"""
    manifest = session.manifest
    dep, target = manifest.deployment_id, manifest.release_id
    root = session.registry.directory(dep)
    control = session.registry.control(dep)
    switch = session.kill_switch
    required(
        confirm is True
        and manifest.environment == "paper"
        and manifest.broker.kind == "ibkr"
        and not session.armed
        and manifest.execution_policy.allow_order_submission
        and not manifest.observation_only
        and manifest.execution_policy.require_human_arm
        and target != previous
        and control["state"] == "paused"
        and control["revision"] == revision
        and switch.status().state == "halted"
        and switch.sequence() == stop_event,
        "需要已复核的模拟账户暂停及停单",
    )
    files = {}
    manifests = {}
    for name in (previous, target):
        registered = read_json(root / "releases" / (name + ".json"))
        bundle = root / "release_bundles" / name
        manifests[name] = load_deployment_manifest(bundle / "deployment.yaml")
        required(
            registered["deployment_id"] == dep
            and registered["release_id"] == name
            and (name != target or registered["sha256"] == target_sha)
            and manifests[name].release_id == name
            and (name != target or manifests[name] == manifest),
            "持仓交接不允许改变参数、身份或授权",
        )
        files[name] = verify_release(bundle, registered["sha256"])["files"]
    reviewed_parameters(manifests[previous], manifest, window, session.clock.now())
    changes = {
        k
        for k in files[target].keys() | files[previous].keys()
        if files[target].get(k) != files[previous].get(k)
    }
    required(
        all(
            k in {"deployment.yaml", "workspace-inputs/plan"}
            or k.startswith(("backend/src/qrs/brokers/", "backend/src/qrs/deployment/"))
            for k in changes
        ),
        "策略、钩子或其他依赖变更须另行核验",
    )
    folder = root / "journals" / previous
    identity = JournalIdentity.model_validate(read_json(folder / "run.json"))
    required(
        identity.release_id == previous
        and identity.deployment_id == dep
        and identity.strategy_id == manifest.strategy_id,
        "旧日志身份不一致",
    )
    source = EventJournal(identity, folder, readonly=True)
    start = (
        manifest.observation.statement_start or session.registry.get(dep).baseline_at
    )
    with (
        writer_lock(session),
        exclusive_lock(source.lock_path),
        closing(sqlite3.connect(session.database)) as db,
        db,
    ):
        cp, inputs, market = reviewed_checkpoint(
            source, tip, pending_id, session.clock.now()
        )
        last = source.latest_event(
            "shutdown_repair"
            if pending_id and pending_id.startswith("quotes:")
            else "vnpy_shutdown"
        )
        require_tail(source, last.sequence, tip)
        verify_stop(db, stop_event)
        required(
            retained.keys() <= set(manifest.risk_limits.allocation_excluded_symbols),
            "保留仓位超出发布范围",
        )
        baseline = latest_snapshot(db)
        protected_positions(cp.payload, baseline, manifest.account_digest, retained)
        required(baseline["account"]["cash_by_currency"] == cash, "原币余额与观察不符")
        session.require_known_outcomes()
        active = db.execute(
            "SELECT deployment,release,journal,ledger FROM active_sender WHERE id=1"
        ).fetchone()
        committed = active == (dep, target, target, "")
        required(
            committed or active == (dep, previous, previous, ""), "原发送者或账本不符"
        )
        path = root / "journals" / target
        if committed:
            required((path / "events.sqlite3").is_file(), "已交接目标缺少原件")
        session.connect()
        try:
            end = session.clock.now()
            first = session.observe(statement_start=start, statement_end=end)
            version = handoff_version(db, start, end)
            protection = protected_positions(
                cp.payload, first, manifest.account_digest, retained
            )
            check_tickets(db, cp.payload, session.order_status)
            second = session.observe(
                statement_start=start, statement_end=session.clock.now()
            )
            for view in (first, second):
                required(
                    protected_positions(
                        cp.payload, view, manifest.account_digest, retained
                    )
                    == protection
                    and view["account"]["cash_by_currency"] == cash,
                    "交接时原币现金或持仓变化",
                )
            at = datetime.fromisoformat(second["account"]["observed_at"])
            required(
                datetime.fromisoformat(first["account"]["observed_at"]) < at,
                "缺少独立快照",
            )
            session.require_known_outcomes()
            check_tickets(db, cp.payload)
            required(latest_snapshot(db) == second, "账户观察已改变")
            receipt = dict(
                from_release=previous,
                to_release=target,
                source_tip=tip,
                source_sequence=last.sequence,
                retained={k: str(v) for k, v in retained.items()},
                cash=cash,
                checkpoint=cp.digest,
                aborted_replay=pending_id,
                history_start=start.isoformat(),
                history_end=end.isoformat(),
                execution_evidence=version,
                revision=cp.payload["input_reference"]["version"],
                boundary=market["boundary"],
                through=market["input"]["through"],
                protection=protection,
                stop_event=stop_event,
                paused_revision=revision,
                window=window,
                verified_at=at.isoformat(),
                authorization="halted",
                baseline="preserved",
                target_sha=target_sha,
            )

            journal = EventJournal(
                identity.model_copy(update={"release_id": target}), path
            )
            if committed:
                required(journal.latest_event("vnpy_checkpoint"), "已交接记录不完整")
            checkpoint = import_verified_state(source, journal, cp, inputs, receipt)
            # 已有成功前缀时使用原收据的固定核验区间，另在本轮重新核对到当前时刻。
            saved = journal.latest_payload("protected_release_handoff")
            fixed_end = datetime.fromisoformat(saved["history_end"])
            required(start <= fixed_end <= end, "交接原件的核验区间不符")
            with (
                exclusive_lock(journal.lock_path),
                exclusive_lock(session.registry.root / "registry.lock"),
            ):
                db.execute("BEGIN IMMEDIATE")
                verify_stop(db, stop_event)
                require_tail(source, last.sequence, tip)
                require_tail(journal, checkpoint.sequence, checkpoint.digest)
                required(latest_snapshot(db) == second, "提交期间出现新的观察")
                required(
                    session.registry.control(dep) == control
                    and switch.status().state == "halted"
                    and switch.sequence() == stop_event
                    and handoff_version(db, start, end) == version
                    and timedelta(0) <= session.clock.now() - at < timedelta(seconds=60)
                    and session.clock.now()
                    < manifest.execution_policy.authorization_expires_at
                    and db.execute(
                        "SELECT deployment,release,journal,ledger"
                        " FROM active_sender WHERE id=1"
                    ).fetchone()
                    == active,
                    "交接前证据版本、控制或时效变化",
                )
                db.execute(
                    "UPDATE active_sender SET release=?,journal=? WHERE id=1",
                    (target, target),
                )
                final = handoff_version(db, start, fixed_end)
                db.commit()
            return dict(
                receipt=saved, history_version=final, checkpoint=checkpoint.digest
            )
        finally:
            session.disconnect()


def _waiting_pid(settings, manifest, folder, sha, expected):
    """只认管家已核准的同一等待进程，启动参数和父进程同时匹配。"""
    from pathlib import Path

    from qrs.ops.query import ops_status

    matches = [
        r
        for r in ops_status(settings)
        if r.get("pid") == expected
        and r["tier"] == "trading_stateful"
        and r["actual_state"] == "running"
    ]
    if len(matches) != 1:
        return False
    root = Path("/proc") / str(expected)
    return (root / "cmdline").read_bytes().decode().split("\0")[1:] == [
        "-m",
        "qrs.cli.app",
        "deployment",
        "run-release",
        str(folder),
        sha,
        "--confirm",
        "--continuous",
        "--wait-for-authorization",
        "",
    ] and folder.parent.parent.name == manifest.deployment_id


def resume_protected_paper(settings, deployment_id, guard, operator):
    """复核同一笔停单交接、当前等待进程和券商原件。账户开关最后单独提交。"""
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.releases.maturity import require_admitted
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

    registry = Deployments(settings)
    root = registry.directory(deployment_id)
    target = guard["release"]
    required(
        any(
            v["release_id"] == target and v["sha256"] == guard["sha256"]
            for v in registry.releases(deployment_id)
        ),
        "没有目标发布登记",
    )
    folder = root / "release_bundles" / target
    verify_release(folder, guard["sha256"])
    m = load_deployment_manifest(folder / "deployment.yaml")
    required(
        m.environment == "paper"
        and m.broker.kind == "ibkr"
        and m.deployment_id == deployment_id
        and m.release_id == target
        and m.account_digest == registry.get(deployment_id).account_digest
        and m.execution_policy.allow_order_submission
        and m.execution_policy.require_human_arm
        and not m.observation_only,
        "接续限已核验模拟交易版本",
    )
    require_admitted(settings, m)
    session = BrokerDeploymentSession(settings, m)
    switch = session.kill_switch
    path = root / "journals" / target
    identity = JournalIdentity.model_validate(read_json(path / "run.json"))
    journal = EventJournal(identity, path, readonly=True)
    rec = journal.latest_payload("protected_release_handoff")
    cp = journal.latest_event("vnpy_checkpoint")
    required(
        rec
        and cp
        and cp.digest == guard["checkpoint"]
        and rec["to_release"] == identity.release_id == target
        and rec["source_tip"] == guard["source_tip"]
        and rec.get("window") == guard.get("window")
        and rec["target_sha"] == guard["sha256"]
        and rec["stop_event"] == guard["stop_event"]
        and rec["paused_revision"] == guard["revision"]
        and identity.deployment_id == deployment_id
        and identity.strategy_id == m.strategy_id,
        "等待授权的检查点与本次交接不一致",
    )
    previous = root / "journals" / rec["from_release"]
    source = EventJournal(
        JournalIdentity.model_validate(read_json(previous / "run.json")),
        previous,
        readonly=True,
    )
    previous_manifest = load_deployment_manifest(
        root / "release_bundles" / rec["from_release"] / "deployment.yaml"
    )
    reviewed_parameters(previous_manifest, m, rec.get("window"), session.clock.now())
    deadline = datetime.fromisoformat(guard["deadline"])
    start = datetime.fromisoformat(rec["history_start"])
    end = datetime.fromisoformat(rec["history_end"])
    revision = rec["paused_revision"]
    reason = f"模拟持仓交接 {target} {cp.digest}"
    retained = {k: Decimal(v) for k, v in rec["retained"].items()}

    def check(db):
        """允许同一凭证在部署已启用、账户事务尚未提交时重核。"""
        verify_stop(db, rec["stop_event"])
        state = registry.control(deployment_id)
        required(
            (state["state"] == "paused" and state["revision"] == revision)
            or (
                state["state"] == "active"
                and state["reason"] == reason
                and state["revision"] == revision + 1
            ),
            "交接期间控制版本已变化",
        )
        required(
            db.execute(
                "SELECT deployment,release,journal,ledger FROM active_sender"
            ).fetchall()
            == [(deployment_id, target, target, "")]
            and handoff_version(db, start, end) == guard["history_version"],
            "发送者或账户证据有变化",
        )
        require_tail(journal, cp.sequence, cp.digest)
        require_tail(source, rec["source_sequence"], rec["source_tip"])
        required(
            session.clock.now()
            < deadline
            <= m.execution_policy.authorization_expires_at
            and _waiting_pid(settings, m, folder, guard["sha256"], guard["pid"]),
            "等待进程或授权期限已变化",
        )
        return state

    def activate(db, prior):
        """拿到账户写事务，再核对新取得的独立观察及控制记录。"""
        state = check(db)
        at = datetime.fromisoformat(fresh["account"]["observed_at"])
        required(
            prior.state == "halted"
            and latest_snapshot(db) == fresh
            and timedelta(0) <= session.clock.now() - at < timedelta(seconds=60),
            "账户观察已变化或过期",
        )
        if state["state"] == "paused":
            registry.transition(
                deployment_id, "active", reason, paused_revision=revision
            )
        required(
            registry.permits_submission(deployment_id, session.clock.now())
            and check(db)["state"] == "active",
            "授权期间部署或账户已变动",
        )

    with (
        writer_lock(session),
        exclusive_lock(source.lock_path),
        exclusive_lock(journal.lock_path),
    ):
        required(
            timedelta(0) < deadline - session.clock.now() <= timedelta(seconds=60),
            "接续审批仅在一分钟内有效",
        )
        session.require_known_outcomes()
        with closing(sqlite3.connect(session.database)) as db:
            check(db)
            try:
                session.connect()
                check_tickets(db, cp.payload, session.order_status)
                fresh = session.observe(
                    statement_start=start, statement_end=session.clock.now()
                )
                required(
                    protected_positions(cp.payload, fresh, m.account_digest, retained)
                    == rec["protection"]
                    and fresh["account"]["cash_by_currency"] == rec["cash"],
                    "恢复前原票、保护或现金变化",
                )
                session.require_known_outcomes()
            finally:
                session.disconnect()
        state = switch.resume(confirm=True, operator=operator, guard=activate)
        return state.model_dump(mode="json")
