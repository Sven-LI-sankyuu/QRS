"""在既有观察发布内增量归档决策与订单关联；只读核验原事件摘要链。"""

from qrs.deployment.definition.deployments import JournalIdentity
from qrs.io import read_json
from qrs.storage.event_journal import EventJournal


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
    for path in sorted(root.glob("*/run.json")):
        if not remaining:
            break
        identity = JournalIdentity.model_validate(read_json(path))
        if (identity.deployment_id, identity.strategy_id, identity.release_id) != (
            instance.deployment_id,
            instance.strategy_id,
            path.parent.name,
        ):
            raise ValueError("策略日志与部署归属不一致")
        if identity.created_at != instance.baseline_at:
            raise ValueError("策略日志与账户期初不一致")
        journal = EventJournal(identity, path.parent, readonly=True)
        mark = watermarks.get(path.parent.name, {"sequence": 0, "digest": None})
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
    return {"journal:" + name: mark for name, mark in watermarks.items()}
