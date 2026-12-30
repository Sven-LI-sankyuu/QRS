"""在观察发布前核对决策、委托与成交归属，查询复用已冻结事实。"""

from datetime import datetime

from qrs.data.instruments.calendar import session_date
from qrs.deployment.observation.deployment_metrics import reconciled_executions
from qrs.deployment.observation.statement_sources import execution_events
from qrs.strategy.decisions import DecisionRecord
from qrs.strategy.query.activity import recorded_metrics


def _fill_ownership(original, value, submissions, ticket_links, terms):
    """按完整委托条款核对成交；同票多次修改只确认订单归属。"""
    client, ticket = original.get("client_order_id"), original.get("order_id")
    candidates = ticket_links.get(ticket, set()) if ticket else set()
    if client:
        if candidates and client not in candidates:
            raise ValueError("成交客户身份与已知票号归属冲突")
        if client not in submissions:
            return None, False
        candidates = {client}
    if not candidates:
        return None, False
    at = original.get("broker_at") or original.get("at")
    if not at:
        return None, False
    moment = datetime.fromisoformat(at)
    releases = set()
    for key in candidates:
        parent = submissions[key]
        source = terms[key]
        if value["instrument_id"] != parent["instrument_id"]:
            raise ValueError("成交标的与策略委托冲突")
        if value["side"] != parent["side"]:
            raise ValueError("成交方向与策略委托冲突")
        # 无客户号时，后续同票修改不要求发生于此前的部分成交之前。
        if (client or len(candidates) == 1) and moment < datetime.fromisoformat(
            parent["at"]
        ):
            raise ValueError("成交时刻早于对应委托提交，归属冲突")
        if ticket and parent.get("order_id") and ticket != parent["order_id"]:
            raise ValueError("成交票号与策略客户委托冲突")
        release = source["release_id"]
        releases.add(release)
        if original.get("release_id") and original["release_id"] != release:
            raise ValueError("成交发布身份与策略委托冲突")
    if len(releases) != 1:
        raise ValueError("同一成交票号跨策略发布，归属冲突")
    ordered = sorted(
        candidates, key=lambda key: datetime.fromisoformat(submissions[key]["at"])
    )
    if moment < datetime.fromisoformat(submissions[ordered[0]]["at"]):
        raise ValueError("成交时刻早于原始委托提交，归属冲突")
    if len(ordered) > 1:
        # 同票必须存在明确修改链，避免将票号碰撞当作正常修改。
        for key in ordered[1:]:
            if terms[key]["replaces_order_id"] != ticket:
                raise ValueError("同票多委托缺少修改链，归属冲突")
        return None, True
    return submissions[ordered[0]], True


def _inherited_receipt(marks, term, parent, event):
    """只接受从原提交至回执逐次签收的同一张止损，核对时间与每一代的原票。"""
    from qrs.deployment.controls.strategy_handoff import digest

    body = event["payload"]
    receipt = body.get("receipt") or {}
    ticket = body.get("order_id")
    current = event.get("source_run_id", "")
    if (
        not ticket
        or not current.startswith("journal:")
        or event.get("journal_id") != current.removeprefix("journal:")
        or parent.get("order_id") != ticket
        or parent["status"] not in {"open", "partially_filled"}
        or receipt.get("order_id") != ticket
        or receipt.get("state") != body["status"]
        or receipt.get("request") != term["request"]
        or term["request"].get("client_order_id") != body["client_id"]
    ):
        return False
    proof = digest(term["request"])
    seen = set()
    until = datetime.fromisoformat(body["at"])
    while current != term["source_run_id"]:
        mark = marks.get(current, {})
        link = mark.get("inherited_stops")
        if (
            not link
            or current in seen
            or link["tickets"].get(ticket) != proof
            or marks.get(link["source"], {}).get("digest") != link["tip"]
            or link["sequence"] > mark["sequence"]
            or (
                not seen
                and not link["sequence"] < event["source_sequence"] <= mark["sequence"]
            )
            or datetime.fromisoformat(link["at"]) > until
        ):
            return False
        seen.add(current)
        current = link["source"]
        until = datetime.fromisoformat(link["at"])
    return datetime.fromisoformat(parent["at"]) <= until


def activity_facts(deployment_id, instance, published, cutoff, raw, official, filters):
    """按观察截止核对委托和成交归属，再应用所选窗口。"""
    events = []
    for event in raw:
        if event.get("deployment_id", deployment_id) != deployment_id:
            raise ValueError("复盘事件的部署归属冲突")
        account = event.get("account_digest")
        if account and account != getattr(instance, "account_digest", None):
            raise ValueError("复盘事件的账户归属冲突")
        at = (
            event.get("broker_at")
            or event.get("decision_at")
            or event.get("at")
            or event["recorded_at"]
        )
        if (
            datetime.fromisoformat(at) <= cutoff
            and datetime.fromisoformat(event.get("observed_at") or event["recorded_at"])
            <= cutoff
        ):
            events.append(event)
    events = execution_events(instance, events)
    executions, _, uncertain, boundary, _ = reconciled_executions(
        instance, events, official, cutoff
    )
    rows, submissions, ticket_links, terms = [], {}, {}, {}
    result_events, staged, diagnostics = [], {}, {}
    for event in events:
        kind = event["kind"]
        body = event.get("payload", {})
        namespace = event.get("source_run_id", "") + ":"
        release = event.get("journal_id") or event.get(
            "source_run_id", ""
        ).removeprefix("journal:")
        if body.get("release_id") and body["release_id"] != release:
            raise ValueError("复盘事件的策略发布归属冲突")
        if kind == "strategy_decision" and body.get("decision_id"):
            diagnostics[namespace + body["decision_id"]] = body
            continue
        if kind == "vnpy_action":
            request = body["action"]
            staged[body["client_id"]] = dict(
                event_id=event["row_key"],
                kind="order_update",
                at=body["at"],
                session_date=session_date(
                    body["at"], instance.calendar, instance.timezone
                ),
                instrument_id=request["symbol"],
                client_order_id=body["client_id"],
                decision_id=namespace + body["decision_id"]
                if body.get("decision_id")
                else None,
                action=request["action"],
                side=request["side"],
                quantity=float(request["quantity"]),
                price=float(
                    request.get("limit_price") or request.get("stop_price") or 0
                )
                or None,
                status="pending_effective",
                replaces_order_id=request.get("target_client_order_id"),
            )
            continue
        if kind == "decision_record":
            record = DecisionRecord.model_validate(body)
            key = namespace + record.decision_id
            record = record.model_copy(
                update={
                    "decision_id": key,
                    "instrument_id": record.instrument_id.removesuffix(".SMART")
                    if record.instrument_id
                    else None,
                }
            )
            rows.append(
                dict(
                    event_id=key,
                    kind="decision",
                    at=record.decision_at.isoformat(),
                    session_date=record.session_date.isoformat(),
                    instrument_id=record.instrument_id,
                    decision_id=key,
                    decision=record,
                )
            )
        elif kind == "vnpy_submission" and body.get("request"):
            client = body["client_id"]
            if body["request"].get("client_order_id", client) != client:
                raise ValueError("提交记录与请求的客户身份冲突")
            decision_id = (
                namespace + body["decision_id"] if body.get("decision_id") else None
            )
            value = dict(
                event_id=namespace + client,
                kind="order",
                at=body["at"],
                session_date=session_date(
                    body["at"], instance.calendar, instance.timezone
                ),
                instrument_id=body["request"]["symbol"],
                decision_id=decision_id,
                client_order_id=client,
                action="replace"
                if body["request"].get("replaces_order_id")
                else "submit",
                replaces_order_id=body["request"].get("replaces_order_id"),
                side=body["request"]["side"],
                quantity=float(body["request"]["quantity"]),
                price=float(
                    body["request"].get("limit_price")
                    or body["request"].get("stop_price")
                    or 0
                )
                or None,
                status="unconfirmed",
            )
            if client in submissions and submissions[client] != value:
                raise ValueError("同一客户委托身份出现不同来源")
            submissions[client] = value
            terms[client] = dict(
                release_id=release,
                source_run_id=event.get("source_run_id", ""),
                request=body["request"],
                replaces_order_id=body["request"].get("replaces_order_id"),
            )
        elif kind == "order_processing_result":
            result_events.append((event, body))
    result_events.sort(
        key=lambda pair: (
            datetime.fromisoformat(pair[1]["at"]),
            pair[0].get("source_sequence", 0),
        )
    )
    for event, body in result_events:
        parent = submissions.get(body["client_id"]) or staged.get(body["client_id"])
        if parent is None:
            continue
        term = terms.get(body["client_id"])
        if term and term["source_run_id"] != event.get("source_run_id", ""):
            if instance.environment != "paper" or not _inherited_receipt(
                published.get("source_watermarks", {}), term, parent, event
            ):
                raise ValueError("委托回执跨策略发布，归属冲突")
        parent["status"] = body["status"]
        parent["processing_reason"] = body.get("processing_reason")
        if body.get("order_id"):
            if parent.get("order_id") and parent["order_id"] != body["order_id"]:
                raise ValueError("同一客户委托出现不同票号，归属冲突")
            parent["order_id"] = body["order_id"]
            if body["client_id"] in submissions:
                ticket_links.setdefault(body["order_id"], set()).add(body["client_id"])
        receipt = body.get("receipt", {})
        request = receipt.get("request", {})
        rows.append(
            {
                **parent,
                "event_id": event["row_key"],
                "kind": "order_update",
                "at": body["at"],
                "session_date": session_date(
                    body["at"], instance.calendar, instance.timezone
                ),
                "quantity": float(request["quantity"])
                if request
                else parent["quantity"],
                "price": float(
                    request.get("limit_price") or request.get("stop_price") or 0
                )
                or None,
            }
        )
    rows.extend(submissions.values())
    rows.extend(staged.values())
    event_metadata = {}
    for event in events:
        if event["kind"] != "execution":
            continue
        key = event.get("canonical_execution_id", event["exec_id"])
        previous = event_metadata.get(key)
        if previous and any(
            previous.get(field) is not None
            and event.get(field) is not None
            and previous[field] != event[field]
            for field in ("order_id", "client_order_id")
        ):
            raise ValueError("同一成交的委托归属冲突")
        event_metadata[key] = {
            **(previous or {}),
            **{name: value for name, value in event.items() if value is not None},
        }
    official_days = {row.execution_id: row.day.isoformat() for row in official}
    for key, value in executions.items():
        original = event_metadata.get(key, {})
        client = original.get("client_order_id")
        parent, owned = _fill_ownership(
            original, value, submissions, ticket_links, terms
        )
        at = original.get("broker_at") or original.get("at")
        rows.append(
            dict(
                event_id=key,
                kind="fill",
                at=at,
                session_date=session_date(at, instance.calendar, instance.timezone)
                if at
                else official_days[key],
                instrument_id=value["instrument_id"],
                side=value["side"],
                quantity=float(value["quantity"]),
                price=float(value["price"]),
                order_id=original.get("order_id"),
                client_order_id=client,
                decision_id=parent["decision_id"] if parent else None,
                scope="strategy" if owned else "account",
            )
        )
    evidence = dict(
        decisions=dict(
            state="observed" if published.get("source_watermarks") else "not_recorded",
            reason="仅显示已发布的原始决策",
        ),
        orders=dict(state="observed", reason="仅显示有明确策略归属的委托动作"),
        # 已观测的范围由 state 表达，reason 只记录确实无法归入的成交。
        fills=dict(state="observed"),
        closed_trades=dict(state="unavailable", reason="部署沿用券商逐笔事实"),
    )
    if uncertain or boundary:
        evidence["fills"]["reason"] = (
            f"另有 {uncertain} 条缺少执行身份、"
            f"{boundary} 条仅日期的边界成交无法归入期间"
        )
    if filters.get("detail"):
        for row in rows:
            instrument = row.get("instrument_id")
            row["recorded_metrics"] = recorded_metrics(
                diagnostics.get(row.get("decision_id")),
                instrument
                + (".LOCAL" if instrument.startswith("BINANCE:") else ".SMART")
                if instrument
                else None,
            )
    return dict(evidence=evidence, rows=rows, diagnostics=diagnostics)
