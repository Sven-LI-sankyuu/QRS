"""在既有观察发布内增量归档决策与订单关联；只读核验原事件摘要链。"""

from decimal import Decimal

from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal


def prior_strategy_review(root, instance):
    """只认同一模拟部署已落账的交接。仅做过核对的候选不具备历史继承权。"""
    from qrs.deployment.controls.strategy_handoff import digest

    for before in (root / "strategy-handoffs").glob("*/deployment.before.json"):
        old = type(instance).model_validate(read_json(before))
        if (
            instance.environment != "paper"
            or not old.strategy_id
            or old.model_copy(update={"strategy_id": instance.strategy_id}) != instance
        ):
            continue
        name = before.parent.name
        signed = read_json(before.with_name("receipt.json"))
        review = signed["review"]
        binding = read_json(root / "releases" / (name + ".json"))
        link = binding["strategy_handoff"]
        if (
            review["to_strategy"] != instance.strategy_id
            or review["from_strategy"] != old.strategy_id
            or review["account"] != instance.account_digest
            or review["deployment"] != instance.deployment_id
            or review["to_release"] != name
            or review["observations_only"]
            or not review["input_revision"]
            or review["target_sha256"] != binding["sha256"]
            or binding["deployment_id"] != instance.deployment_id
            or binding["release_id"] != name
            or link["from_release"] != review["release"]
            or link["from_strategy"] != old.strategy_id
            or link["to_strategy"] != instance.strategy_id
            or signed["sha256"] != digest(review)
            or review["rule_sha256"] != digest(signed["rule_state"])
            or any(review[k] != value for k, value in link.items())
        ):
            raise ValueError("历史日志的交接回执与发布不符")
        folder = root / "journals" / name
        identity = JournalIdentity.model_validate(read_json(folder / "run.json"))
        journal = EventJournal(identity, folder, readonly=True)
        first, inherited = journal.read_batch(limit=2)
        if (
            identity.deployment_id != instance.deployment_id
            or identity.release_id != name
            or identity.strategy_id != instance.strategy_id
            or identity.created_at != instance.baseline_at
            or first.kind != "strategy_release_handoff"
            or first.event_id != "transfer:" + name
            or inherited.kind != "vnpy_checkpoint"
            or inherited.event_id != "inherited:" + review["shutdown"]
            or inherited.payload["variables"]["rule_state"] != signed["rule_state"]
            or first.payload
            != dict(
                **review,
                review_sha256=signed["sha256"],
                runtime_identity=inherited.payload["runtime_identity"],
            )
        ):
            raise ValueError("历史日志缺少已核验的继承检查点")
        return review
    raise ValueError("策略日志与部署归属不一致")


def _protected_link(root, journals, marks, name):
    """从已发布的交接和首个继承检查点证明原止损的连续性，不改写原日志。"""
    from qrs.deployment.controls.strategy_handoff import digest

    target = journals[name]
    mark = marks[name]
    if mark["sequence"] < 2:
        return None
    (first,) = target.read_batch(limit=1)
    if first.kind not in {"protected_release_handoff", "strategy_release_handoff"}:
        return None
    row = first.payload
    origin = row["from_release"]
    tip = row.get("source_tip") or row.get("shutdown")
    if (
        name != row["to_release"]
        or name == origin
        or origin not in journals
        or not tip
        or marks.get(origin, {}).get("digest") != tip
    ):
        return None
    source = journals[origin]
    if source.read_batch(marks[origin]["sequence"], tip, limit=1):
        return None
    if first.kind == "protected_release_handoff":
        if source.config.strategy_id != target.config.strategy_id:
            return None
    elif (
        row["from_strategy"] != source.config.strategy_id
        or row["to_strategy"] != target.config.strategy_id
        or row["release"] != origin
        or row["observations_only"]
    ):
        return None
    old = source.latest_event("vnpy_checkpoint")
    if not old or (
        first.kind == "protected_release_handoff" and old.digest != row["checkpoint"]
    ):
        return None
    cursor = first
    while cursor.sequence < mark["sequence"]:
        batch = target.read_batch(
            cursor.sequence,
            cursor.digest,
            limit=min(16, mark["sequence"] - cursor.sequence),
        )
        if not batch:
            return None
        cursor = next(
            (item for item in batch if item.kind != "inherited_strategy_input"),
            batch[-1],
        )
        if cursor.kind != "inherited_strategy_input":
            break
    if (
        cursor.kind != "vnpy_checkpoint"
        or not old.payload.get("tickets")
        or old.payload["tickets"] != cursor.payload.get("tickets")
    ):
        return None
    binding = read_json(root / "releases" / (name + ".json"))
    if (
        binding["deployment_id"] != target.config.deployment_id
        or binding["release_id"] != name
        or binding["sha256"] != (row.get("target_sha") or row.get("target_sha256"))
    ):
        return None
    tickets = {}
    for ticket, status in old.payload["tickets"].items():
        req = status["request"]
        if (
            status["state"] == "open"
            and status["order_id"] == ticket
            and req["order_type"] == "stop"
            and req["side"] == "sell"
            and req["reduce_only"]
            and req["time_in_force"] == "gtc"
            and req["client_order_id"]
        ):
            if first.kind == "protected_release_handoff":
                amount = row["protection"].get(req["symbol"])
            else:
                stop = row["stops"].get(ticket)
                if not stop:
                    continue
                symbol, amount, price, tif = stop
                if (
                    symbol != req["symbol"]
                    or tif != req["time_in_force"]
                    or Decimal(price) != Decimal(req["stop_price"])
                ):
                    continue
            if not amount or Decimal(amount) != Decimal(req["quantity"]):
                continue
            tickets[ticket] = digest(req)
    if tickets:
        return dict(
            source="journal:" + origin,
            tip=tip,
            at=cursor.recorded_at.isoformat(),
            sequence=cursor.sequence,
            tickets=tickets,
        )
    return None


def observe_decision_journals(settings, instance, state, collect):
    """与账户事实一同发布水位，网页始终读取同代本地历史。"""
    root = settings.storage_root / "deployments" / instance.deployment_id / "journals"
    watermarks = state.setdefault("decision_journals", {})
    symbols = set(state.get("journal_symbols", []))
    known = {path.parent.name for path in root.glob("*/run.json")}
    if set(watermarks) - known:
        raise ValueError("已发布的策略决策日志丢失")
    if any(
        not path.with_name("run.json").is_file()
        for path in root.glob("*/events.sqlite3")
    ):
        raise ValueError("策略事件日志缺少归属配置")
    remaining = 1000
    prior = None
    journals = {}
    for path in sorted(root.glob("*/run.json")):
        if not remaining:
            break
        identity = JournalIdentity.model_validate(read_json(path))
        if (identity.deployment_id, identity.release_id) != (
            instance.deployment_id,
            path.parent.name,
        ):
            raise ValueError("策略日志与部署归属不一致")
        if identity.created_at != instance.baseline_at:
            raise ValueError("策略日志与账户期初不一致")
        journal = EventJournal(identity, path.parent, readonly=True)
        journals[identity.release_id] = journal
        mark = watermarks.get(path.parent.name, {"sequence": 0, "digest": None})
        if identity.strategy_id != instance.strategy_id:
            # 原策略只读到已发布的末尾，新增事件、未签收旧日志和任意第三方均拒绝。
            if prior is None:
                prior = prior_strategy_review(root.parent, instance)["from_strategy"]
            if (
                identity.strategy_id != prior
                or identity.release_id not in watermarks
                or journal.read_batch(mark["sequence"], mark["digest"], limit=1)
            ):
                raise ValueError("旧策略日志归属或已发布水位发生变化")
            continue
        inputs = {}
        while remaining and (
            batch := journal.read_batch(
                mark["sequence"], mark["digest"], limit=min(remaining, 100)
            )
        ):
            remaining -= len(batch)
            for event in batch:
                if event.kind == "deployment_contract":
                    symbols.update(event.payload.get("symbols", []))
                if event.kind == "deployment_input":
                    inputs[event.event_id] = event
                if event.kind == "deployment_complete":
                    key = event.payload["event_id"]
                    # 同批输入已逐条验过摘要链。跨发布水位的完成事件才需回查。
                    original = inputs.pop("input:" + key, None) or journal.event(
                        "input:" + key
                    )
                    if original is None:
                        raise ValueError("已完成的策略事件缺少原始输入")
                    decision = original.payload.get("decision")
                    if decision and decision["features"].get("bars"):
                        collect(
                            dict(
                                kind="consumed_bars",
                                journal_id=identity.release_id,
                                at=event.recorded_at.isoformat(),
                                recorded_at=event.recorded_at.isoformat(),
                                observed_at=event.recorded_at.isoformat(),
                                payload=dict(
                                    event_id=key,
                                    input_version=decision["input_version"],
                                    available_at=decision["available_at"],
                                    bars=decision["features"]["bars"],
                                    source_bars=decision["features"].get(
                                        "source_bars", []
                                    ),
                                ),
                            ),
                            "journal:" + identity.release_id,
                            event.sequence,
                        )
                if event.kind in {
                    "decision_record",
                    "vnpy_submission",
                    "order_processing_result",
                    "vnpy_action",
                    "strategy_decision",
                }:
                    payload = event.payload
                    at = (
                        payload.get("decision_at")
                        or payload.get("at")
                        or event.recorded_at.isoformat()
                    )
                    collect(
                        dict(
                            kind=event.kind,
                            at=at,
                            recorded_at=event.recorded_at.isoformat(),
                            observed_at=event.recorded_at.isoformat(),
                            payload=payload,
                            journal_id=identity.release_id,
                        ),
                        "journal:" + identity.release_id,
                        event.sequence,
                    )
                mark = {"sequence": event.sequence, "digest": event.digest}
            watermarks[path.parent.name] = mark
    state["journal_symbols"] = sorted(symbols)
    result = {"journal:" + name: mark for name, mark in watermarks.items()}
    if (
        instance.environment == "paper"
        and instance.metadata.get("broker_kind") == "ibkr"
    ):
        for name in journals.keys() & watermarks.keys():
            if link := _protected_link(root.parent, journals, watermarks, name):
                result["journal:" + name] = dict(watermarks[name], inherited_stops=link)
    return result
