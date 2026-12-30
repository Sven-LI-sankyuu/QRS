"""原任务仍在收尾时，在同一受管进程内记录盘前订阅及实收分钟，等待显式交接。

等待期间没有账户会话。行情连接的代次、每批原请求和已收齐水位都必须连续。
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from qrs.deployment.controls.protected_handoff import required
from qrs.deployment.controls.session_inputs import (
    _cycle_binding,
    _cycle_path,
    checked_cycle,
    session_contracts,
)
from qrs.deployment.controls.strategy_handoff import digest
from qrs.deployment.controls.strategy_transfer import prepared_grant
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.io import publish_json, read_json
from qrs.storage.atomic import atomic_json

from .input_resources import MarketInputResources
from .market_inputs import MINUTE, ScheduledMarketInputs


def process_start(pid):
    """进程号复用后原回执失效。"""
    return (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[19]


def next_minute(previous, features, boundary):
    """按上次落盘的请求和实收证据核对整批分钟，同一连接内也不允许重订替换。"""
    minute = features["market_health"]["minute"]
    expected = boundary["requests"]
    end = datetime.fromisoformat(previous) + MINUTE
    bars = {row["instrument_id"]: row for row in features["bars"]}
    receipts = minute["receipts"]
    required(
        end.isoformat() == features["ended_at"] == minute["ended_at"]
        and minute["subscriptions"]["connection"] == boundary["connection"]
        and minute["subscriptions"]["requests"] == expected
        and not minute["missing"]
        and len(bars) == len(features["bars"])
        and bars.keys() == expected.keys() == receipts.keys() == set(minute["expected"])
        and all(
            receipts[key]["connection"] == boundary["connection"]
            and receipts[key]["request"] == expected[key]
            and datetime.fromisoformat(row["ended_at"]) == end
            and datetime.fromisoformat(row["received_at"])
            == datetime.fromisoformat(receipts[key]["received_at"])
            and end
            <= datetime.fromisoformat(row["received_at"])
            < datetime.fromisoformat(minute["deadline"])
            for key, row in bars.items()
        ),
        "准备区间的分钟、原请求或实收时点不连续",
    )
    return end.isoformat()


def stage_tick(inputs, path, state, now):
    """只消费冻结行情。每分钟一次性保存原件，独立记录尚未开盘时的请求回执。"""
    if inputs.poll_inputs(now):
        raise PermissionError("盘前准备不允许策略事件")
    rows = inputs.provider.subscription_diagnostics()
    requests = inputs.live_bars.copy()
    quotes = [r for r in rows if r["kind"] == "quote"]
    capacity = inputs.rotation.config.slots - inputs.reserved_quotes
    required(
        inputs.connection == inputs.provider.connection_id
        and len(quotes) <= capacity
        and len(requests) <= inputs.config.max_symbols
        and not inputs.conditions,
        "准备期间连接、信号或行情容量异常",
    )
    if not state.get("ready") and (
        set(requests) == set(inputs.defaults)
        and len(quotes) == min(capacity, len(inputs._targets()))
        and all(t < inputs.opened for t in inputs.sent_at.values())
        and now < inputs.opened
    ):
        boundary = dict(
            pid=os.getpid(),
            start=process_start(os.getpid()),
            connection=inputs.connection,
            revision=inputs.lineage["revision"],
            grant=state["grant"],
            requests=requests,
            ready_at=now.isoformat(),
            diagnostics=rows,
            reserved=inputs.reserved_quotes,
            contracts=state.get("contracts"),
        )
        publish_json(path / "ready.json", boundary)
        state.update(ready=digest(boundary), boundary=boundary)
    if state.get("ready"):
        required(requests == state["boundary"]["requests"], "准备后的分钟请求已变化")
    elif now >= inputs.opened:
        raise PermissionError("开盘前未完成持续分钟与报价订阅")
    while inputs.prepared_evidence:
        event = inputs.prepared_evidence.pop(0)
        features = event["decision"]["features"]
        if "bars" in features:
            through = next_minute(state["through"], features, state["boundary"])
            index = state["count"] + 1
            record = dict(
                through=through,
                previous=state["tip"],
                ready=state["ready"],
                event=event["event_id"],
                features=features,
            )
            publish_json(path / f"minute-{index:03d}.json", record)
            state.update(through=through, count=index, tip=digest(record))
        elif features["event_kind"] == "preopen":
            publish_json(
                path / "opened.json", dict(ready=state["ready"], features=features)
            )
            state["opened"] = True
    required(inputs.through.isoformat() == state["through"], "未记录完整准备进度")
    if now >= state["due"] or state.get("last") != state["count"]:
        update = dict(
            ready=state.get("ready"),
            opened=state.get("opened", False),
            through=state["through"],
            count=state["count"],
            tip=state["tip"],
            at=now.isoformat(),
            diagnostics=rows,
            queue=inputs.inbox.snapshot()[2],
            received=inputs.inbox.boundary()[:2],
        )
        atomic_json(
            path.parent / "market.json", dict(connection=inputs.connection, **update)
        )
        state.update(due=now + timedelta(seconds=1), last=state["count"])


def wait_prepared(settings, manifest, factory, hook, stop):
    """订阅端仅能读取盘前签收。停止、撤权和接手超时均关闭自身行情。"""
    registry = Deployments(settings)
    now = datetime.now(UTC)
    grant = prepared_grant(registry, manifest, now)
    approval, terms = grant["cycle"], grant["terms"]
    opened = datetime.fromisoformat(terms["opened"])
    prep = approval["preparation"]
    deadline = datetime.fromisoformat(prep["takeover_before"])
    cycle = _cycle_path(registry, manifest)
    permit = cycle.with_name("activated.json")
    required(
        now < opened
        and not permit.exists()
        and approval["binding"] == _cycle_binding(registry, manifest, preparing=True),
        "已过盘前准备期限、已接手或控制已变化",
    )
    inputs = hook(factory(**manifest.strategy_parameters))
    required(isinstance(inputs, ScheduledMarketInputs), "准备须使用已登记的调度行情")
    inputs.bind_session(terms, registry.directory(manifest.deployment_id))
    inputs.prepare_market(now, reserve_quotes=1)
    adapter = manifest.create_broker(settings)
    reader = adapter.open_market_reader(prep["request"]["market_client"])
    try:
        contracts = {}

        def verify(*args):
            """保存同一只读连接核过的路由、时段和指令类型。"""
            contracts.update(reader.require_regular_session(*args))

        symbols = session_contracts(factory, manifest, terms, None, verify=verify)
        required(contracts.keys() == set(symbols), "盘前合约未全部核验")
        inputs.bind_inputs(MarketInputResources(reader, symbols), datetime.now(UTC))
        path = cycle.parent / inputs.connection
        state = dict(
            grant=digest(grant),
            count=0,
            tip=None,
            through=terms["opened"],
            due=now,
            contracts=contracts,
        )
        while not stop.is_set():
            now = datetime.now(UTC)
            if now >= deadline or cycle.with_suffix(".revoked").exists():
                raise PermissionError("准备超时或授权已撤销")
            stage_tick(inputs, path, state, now)
            if permit.exists():
                receipt = read_json(permit)
                required(
                    state.get("opened")
                    and state.get("ready")
                    and receipt["ready"] == state["ready"]
                    and receipt["connection"] == inputs.connection
                    and receipt["pid"] == os.getpid()
                    and checked_cycle(registry, manifest) == approval,
                    "接管缺少本进程、本次准备和原控制的完整凭证",
                )
                return reader, inputs, path, state, deadline
            inputs.inbox.wait(inputs.inbox.snapshot()[0], 0.2)
        raise InterruptedError("准备阶段已收到停止请求")
    except BaseException:
        reader.disconnect()
        raise


def attach_prepared(staged, session, runtime, store, stop):
    """核准连接后排空接管期间实收的分钟，再以实际启用时刻划定完整新分钟。"""
    reader, inputs, path, state, deadline = staged
    session.broker.attach_market_reader(reader)
    while True:
        now = session.clock.now()
        if stop.is_set() or now >= deadline:
            raise PermissionError("接管时停止或接管超时")
        stage_tick(inputs, path, state, now)
        at = session.clock.now()
        if inputs.through == at.replace(second=0, microsecond=0):
            revision = session.session_grant["terms"]["revision"]["digest"]
            inputs.activate_market(runtime.strategy.rule, at, revision)
            store.append(
                "prepared_market_handoff",
                dict(
                    ready=state["ready"],
                    through=state["through"],
                    tip=state["tip"],
                    count=state["count"],
                    activated_at=at.isoformat(),
                    revision=revision,
                    connection=inputs.connection,
                    first_complete_end=(
                        inputs.through + (1 if inputs.through == at else 2) * MINUTE
                    ).isoformat(),
                ),
                "prepared:" + revision,
            )
            return
        inputs.inbox.wait(inputs.inbox.snapshot()[0], 0.05)


def checked_market(directory, grant, now, *, expected_pid, verify_process):
    """在账户写锁下复查当前受管进程、开盘前请求及每根实收原件。"""
    progress = read_json(directory / "market.json")
    connection = progress["connection"]
    required(isinstance(connection, str) and connection.isalnum(), "行情代次不合法")
    path = directory / connection
    initial = read_json(path / "ready.json")
    terms = grant["terms"]
    opened = datetime.fromisoformat(terms["opened"])
    mark = datetime.fromisoformat(progress["at"])
    ready = digest(initial)
    required(
        initial["connection"] == connection
        and initial["pid"] == expected_pid
        and initial["grant"] == digest(grant)
        and initial["revision"] == terms["revision"]["digest"]
        and initial["reserved"] == 1
        and datetime.fromisoformat(grant["granted_at"])
        <= datetime.fromisoformat(initial["ready_at"])
        < opened
        <= mark
        <= now
        and now - mark < timedelta(seconds=5)
        and now
        < datetime.fromisoformat(grant["cycle"]["preparation"]["takeover_before"])
        and progress["ready"] == ready
        and progress["opened"]
        and read_json(path / "opened.json")["ready"] == ready
        and process_start(expected_pid) == initial["start"]
        and verify_process(expected_pid),
        "缺少本次受管进程的开盘前订阅、有效心跳或接手时限",
    )
    for rows in (initial["diagnostics"], progress["diagnostics"]):
        receipts = {
            row["instrument_id"]: row["request"]
            for row in rows
            if row["kind"] == "five_second_bar"
            and datetime.fromisoformat(row["sent_at"]) < opened
        }
        required(
            receipts == initial["requests"]
            and len(rows) == len({r["request"] for r in rows})
            and len(receipts) == sum(r["kind"] == "five_second_bar" for r in rows),
            "盘口或分钟的原请求已变化",
        )
    through, tip = terms["opened"], None
    required(progress["count"] == (now - opened) // MINUTE, "最近一根完整分钟尚未核实")
    for index in range(1, progress["count"] + 1):
        row = read_json(path / f"minute-{index:03d}.json")
        through = next_minute(through, row["features"], initial)
        required(
            row["through"] == through
            and row["previous"] == tip
            and row["event"] == "minute:" + through
            and row["ready"] == ready,
            "准备分钟顺序变化或出现缺项",
        )
        tip = digest(row)
    required(
        through == progress["through"] and tip == progress["tip"], "分钟原件与水位不符"
    )
    return dict(
        ready=ready, through=through, tip=tip, connection=connection, pid=expected_pid
    )
