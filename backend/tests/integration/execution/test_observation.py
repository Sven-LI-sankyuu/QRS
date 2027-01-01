"""验证事故和费用投影独立于交易，重读核重且不能启动对外投递。"""

import json
from collections import Counter
from contextlib import closing
from datetime import timedelta
from decimal import Decimal

import pytest

from qrs.execution.contracts import Fee
from qrs.execution.journal import Journal
from qrs.notifications.adapters.feishu import render_pages
from qrs.notifications.execution import Evidence
from qrs.notifications.settings import NotificationSettings, Subscription
from qrs.notifications.store import NotificationStore, event_from_row

from .test_account import T, ask, event, fill, opened, permit, snapshot, status, top


def check(a, now):
    """持仓、原票和现金已核清。显式证据触发复核，不能重开普通交易。"""
    a.transport.now = now
    a.mark()
    assert a.reconcile(
        snapshot(
            at=now,
            cash=a.cash,
            positions=a.net(),
            open_tickets=[o.ticket for o in a.working()],
        ),
        raw={"verified": True},
    )
    a.flush()


def check_risk(messages):
    """模拟与实盘的资金事件和恢复都按风险订阅路由，普通运行提醒独立配置。"""
    settings = NotificationSettings(enabled=True)
    for item in messages:
        assert item.category == "health_alert" and item.alert_tier == "L0"
        assert settings.enabled_for(item, Subscription(runtime=False))
        assert not settings.enabled_for(item, Subscription(risk=False))


def card(event):
    """通过飞书实际渲染入口核对可见内容，原事件与身份保持不变。"""
    original = event.model_dump_json()
    (page,) = render_pages(event)
    text = json.dumps(page, ensure_ascii=False)
    assert event.model_dump_json() == original
    assert event.deployment_id not in text and event.event_id not in text
    assert "平台" not in text and "交易计划" not in text
    return text


@pytest.mark.parametrize("amount", ["0", "0.011", "-0.0025"])
def test_account_trade_cards(tmp_path, amount):
    """买卖按逐笔符号区分。到账时间晚于成交，零费用、收费和返还分别保留。"""
    path = tmp_path / "trades.journal"
    a = opened(path)
    at = T + timedelta(minutes=7)
    with closing(a.store):
        assert not ask(a, qty=1)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 1), fill(buy))
        _, stop = a.transport.sent
        fee = Fee(
            entry_id=fill(stop).entry_id, amount=Decimal(amount), currency="USD", at=T
        )
        event(a, status(stop, "filled", 1), fill(stop), fee)
        event(
            a, fee.model_copy(update={"entry_id": fill(buy).entry_id, "at": at}), at=at
        )
    with closing(Journal(path, readonly=True)) as reader:
        messages = Evidence(reader).pending_events
    assert [e.payload.metadata["subtype"] for e in messages] == ["fill", "fill", "fee"]
    bought, sold, delayed = map(card, messages)
    for text in (bought, sold, delayed):
        assert "XYZ" in text and "模拟" in text and "成交时间" in text
        assert "23:00 北京" in text and "委托时间" not in text
        assert "方向待核对" not in text and "标的待核对" not in text
    assert "成交确认" in bought and "买入 1 股" in bought and "100 USD" in bought
    assert "费用待核" in bought
    assert "成交确认" in sold and "卖出 1 股" in sold and "95 USD" in sold
    assert "费用确认" in delayed and "买入 1 股" in delayed and "23:07 北京" in delayed
    assert all(f"{amount} USD" in text for text in (sold, delayed))


@pytest.mark.parametrize(
    "wrong",
    [
        {"quantity": 0},
        {"quantity": True},
        {"price": "NaN"},
        {"fee": "Infinity"},
        {"subtype": "fee", "fee": None},
    ],
)
def test_account_card_rejects_inconsistent_fields(tmp_path, wrong):
    """源事件不完整时渲染失败，拒绝误报方向、费用或成交价。"""
    path = tmp_path / "invalid.journal"
    a = opened(path)
    with closing(a.store):
        assert not ask(a, qty=1)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 1), fill(buy))
    with closing(Journal(path, readonly=True)) as reader:
        (item,) = Evidence(reader).pending_events
    payload = item.payload.model_copy(
        update={"metadata": item.payload.metadata | wrong}
    )
    with pytest.raises(ValueError, match="成交量价或费用"):
        render_pages(item.model_copy(update={"payload": payload}))


@pytest.mark.parametrize("conflict", [False, True])
def test_older_listing_requires_separate_confirmation(tmp_path, conflict):
    """整户接口显示旧票时先停用快照。只有复核仍冲突时才确认风险。"""
    path = tmp_path / "listing.journal"
    a = opened(path)
    with closing(a.store):
        a.record(
            "snapshot",
            snapshot=snapshot(open_tickets=["prior"]),
            matched=False,
            cash_delta=0,
            reason="older_open_order",
            ref="prior",
        )
        a.commit()
        assert not a.trusted
        with closing(Journal(path, readonly=True)) as db:
            evidence = Evidence(db)
            assert not evidence.pending_events
            if conflict:
                assert not a.reconcile(snapshot(open_tickets=["prior"]))
                assert a.mode == "HALTED"
            check(a, T + timedelta(seconds=2))
            check(a, T + timedelta(seconds=122))
            for batch in db.follow():
                evidence.restore(batch)
            assert a.mode == ("HALTED" if conflict else "ACTIVE")
            states = [e.payload.metadata["subtype"] for e in evidence.pending_events]
            assert states == (["open", "recovery"] if conflict else [])
            check_risk(evidence.pending_events)


@pytest.mark.parametrize(
    ("elapsed", "restart", "observed"),
    [(44.999, True, False), (45, False, False), (81, True, False), (81, True, True)],
)
def test_late_confirmation_in_recovery_batch(tmp_path, elapsed, restart, observed):
    """保护超时和足额回读可能同批到达。已报告的超时只进入恢复观察。"""
    path = tmp_path / "orders.journal"
    a = opened(path)
    with closing(a.store), closing(Journal(path, readonly=True)) as reader:
        first = Evidence(reader)
        assert not ask(a, qty=1)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 1), fill(buy))
        _, stop = a.transport.sent
        if observed:
            event(a, at=T + timedelta(seconds=46))
        at = T + timedelta(seconds=elapsed)
        a.transport.now = at
        a.mark()
        if restart:
            a.record("restored", boot="restart")
        a.receive(status(stop, at=at))
        check(a, at)
        for batch in reader.follow():
            first.restore(batch)
        key = "protection:alpha:XYZ"
        late = elapsed >= a.scope.protect_seconds
        assert first.incidents[key]["state"] == ("recovering" if late else "healthy")
        assert a.amounts("alpha", "XYZ") == (1, 1)
        check(a, at + timedelta(seconds=120))
        for batch in reader.follow():
            first.restore(batch)
        messages = [m for m in first.pending_events if m.category == "health_alert"]
        assert [x.payload.metadata["subtype"] for x in messages] == (
            ["open", "recovery"] if late else []
        )
        if late:
            check_risk(messages)
            assert len({x.payload.metadata["incident_group"] for x in messages}) == 1
            assert messages[0].payload.metadata["started_at"] == T.isoformat()
        with closing(Journal(path, readonly=True)) as other:
            assert Evidence(other).pending_events == first.pending_events


@pytest.mark.parametrize("original", ["canceling", "confirming"])
def test_late_then_uncovered_in_one_batch(tmp_path, original):
    """同个恢复批次既证实超时，又证实当下失保。告警和卡片都须反映尚存的缺口。"""
    path = tmp_path / "again.journal"
    a = opened(path, send_seconds=30)
    with closing(a.store), closing(Journal(path, readonly=True)) as reader:
        observed = Evidence(reader)
        assert not ask(a, qty=1)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 1), fill(buy))
        _, stop = a.transport.sent
        at = T + timedelta(seconds=48)
        a.transport.now = at
        a.mark()
        a.record("restored", boot="restart")
        a.receive(status(stop, at=at), arrived_at=at)
        if original == "canceling":
            a.receive(status(stop, "canceling", at=at), arrived_at=at)
        else:
            a.await_report(stop.ref, {"remaining": "0"}, at, required="terms")
        assert a.reconcile(
            snapshot(
                at=at,
                positions=a.net(),
                cash=a.cash,
                open_tickets=[o.ticket for o in a.working()],
            )
        ) == (original == "canceling")
        a.guard_recovery()
        a.flush()
        assert a.mode == "HALTED" and a.amounts("alpha", "XYZ") == (1, 0)
        for batch in reader.follow():
            observed.restore(batch)
        (message,) = [
            m
            for m in observed.pending_events
            if ":protection:" in m.payload.metadata.get("incident_group", "")
        ]
        assert sum(
            m.category == "health_alert" for m in observed.pending_events
        ) == 1 + (original == "confirming")
        assert "保护确认超时" in message.payload.summary
        assert "保护缺口 1 股" in message.payload.summary
        assert "已核清" not in card(message)
        assert observed.incidents["protection:alpha:XYZ"]["state"] == "open"
        assert len(a.writes) == 2
        with closing(Journal(path, readonly=True)) as cold:
            assert Evidence(cold).pending_events == observed.pending_events


def test_protection_timeout_with_existing_ticket(tmp_path):
    """首挂已写出但未获回报时，写出期限一到限制新增，晚到的同票确认恢复覆盖。"""
    from qrs.execution.query import view

    path = tmp_path / "pending.journal"
    a = opened(path, send_seconds=30)
    with closing(a.store), closing(Journal(path, readonly=True)) as reader:
        alerts = Evidence(reader)
        assert not ask(a, qty=1)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 1), fill(buy))
        _, stop = a.transport.sent
        event(a, at=T + timedelta(seconds=1))
        deadline = T + timedelta(seconds=30)
        event(a, at=deadline)
        for batch in reader.follow():
            alerts.restore(batch)
        state = view(a)["holdings"][0]
        assert state["send_before"] == deadline and state["deadline"] == T + timedelta(
            seconds=45
        )
        assert state["resolution"] == "verify_original"
        messages = [m for m in alerts.pending_events if m.category == "health_alert"]
        assert len(messages) == 1 and "限制新增" in messages[0].payload.summary
        assert "先核对原票" in messages[0].payload.summary
        risk = card(messages[0])
        assert "XYZ 保护缺口 1 股" in risk and "先核对原票" in risk
        assert "账户值守人" in risk and "模拟" in risk and "部署详情" not in risk
        at = deadline + timedelta(seconds=2)
        event(a, status(stop, at=at), at=at)
        check(a, at)
        state = view(a)["holdings"][0]
        assert (
            state["confirmed"] == 1 and not state["gap"] and state["resolution"] is None
        )
        assert len(a.transport.sent) == 2


def test_normal_reduction_during_recovery(tmp_path):
    """确认期限内的缩量与卖出打断恢复观察，等待回报本身不触发震荡。"""
    path = tmp_path / "exit.journal"
    a = opened(path)
    with closing(a.store), closing(Journal(path, readonly=True)) as reader:
        assert not ask(a, qty=2)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 2), fill(buy, qty=2))
        stop = a.transport.sent[-1]
        at = T + timedelta(seconds=81)
        event(a, top(at), status(stop, at=at), at=at)
        check(a, at)
        assert not ask(a, "trim", -1, manual=True)
        change = a.transport.sent[-1]
        assert change.op == "replace" and change.quantity == 1
        event(a, status(change, at=at))
        sale = a.transport.sent[-1]
        assert sale.ref == "trim"
        flat = at + timedelta(seconds=1)
        event(a, status(sale, "filled", 1, flat), fill(sale, at=flat), at=flat)
        check(a, at + timedelta(seconds=120))
        first = Evidence(reader)
        key = "protection:alpha:XYZ"
        assert first.incidents[key]["state"] == "recovering"
        check(a, flat + timedelta(seconds=120))
        for batch in reader.follow():
            first.restore(batch)
        assert first.incidents[key]["state"] == "healthy"
        messages = [m for m in first.pending_events if m.category == "health_alert"]
        assert [m.payload.metadata["subtype"] for m in messages] == ["open", "recovery"]


def test_late_fee_and_protection_incident(tmp_path):
    """满额首挂、费用晚到和恢复观察各有证据，冷读与常驻读者产生完全相同的通知。"""
    path = tmp_path / "account.journal"
    with closing(opened(path).store) as protected:
        with pytest.raises(PermissionError):
            Evidence(protected)
    path = tmp_path / "events.journal"
    a = opened(path)
    with closing(a.store), closing(Journal(path, readonly=True)) as first:
        projection = Evidence(first)
        assert not projection.pending_events
        assert not ask(a, qty=1)
        (order,) = a.transport.sent
        event(a, status(order, "filled", 1))
        permit(a, mode="HALTED", paused=True, all_stopped=True)
        event(a, fill(order))
        assert not a.positions["alpha", "XYZ"].revoked and len(a.writes) == 1
        for batch in first.follow():
            projection.restore(batch)
        kinds = [x.payload.metadata["subtype"] for x in projection.pending_events]
        assert kinds == ["fill", "open"]
        assert projection.pending_events[0].payload.metadata["fee"] is None
        assert projection.incidents["protection:alpha:XYZ"]["state"] == "open"
        assert "保护缺口 1 股" in card(projection.pending_events[-1])
        permit(a, all_stopped=False)
        event(a, at=T + timedelta(seconds=1))
        stop = a.transport.sent[-1]
        assert stop.kind == "stop" and stop.quantity == 1
        at = T + timedelta(seconds=2)
        event(a, status(stop, at=at), at=at)
        fee = Fee(
            entry_id=fill(order).entry_id,
            currency="USD",
            amount=Decimal("0.011"),
            at=at,
        )
        event(a, fee, fee)
        check(a, at + timedelta(seconds=119))
        for batch in first.follow():
            projection.restore(batch)
        assert projection.incidents["protection:alpha:XYZ"]["state"] == "recovering"
        check(a, at + timedelta(seconds=120))
        for batch in first.follow():
            projection.restore(batch)
        messages = projection.pending_events
        assert "原仓保护责任已核清" in card(messages[-1])
        assert [x.payload.metadata["subtype"] for x in messages] == [
            "fill",
            "open",
            "fee",
            "recovery",
        ]
        assert (
            messages[2].payload.metadata["reference"] == order.ref
            and messages[2].payload.metadata["fee"] == "0.011"
        )
        assert (
            messages[1].payload.metadata["incident_group"]
            == messages[3].payload.metadata["incident_group"]
        )
        assert (
            a.mode == "HALTED"
            and a.paused
            and a.trusted
            and a.cash == Decimal("9899.989")
        )
        latest = first.sequence
        with closing(Journal(path, readonly=True)) as other:
            replay = Evidence(other)
            assert replay.pending_events == messages
        outbox = NotificationStore(tmp_path / "notifications.db")
        for msg in messages + replay.pending_events:
            assert outbox.emit_event(msg, [], reason="disabled") == []
        with closing(outbox.connect(readonly=True)) as db:
            rows = [
                event_from_row(dict(row)) for row in db.execute("select * from events")
            ]
            assert Counter(item.event_id for item in rows) == Counter(
                item.event_id for item in messages
            )
            assert db.execute("select count(*) from deliveries").fetchone()[0] == 0
        assert latest == a.store.sequence and len(a.writes) == 2


def test_two_unconfirmed_orders_recover_independently(tmp_path):
    """两笔已写出但无回执，逐原单通知。第一笔核清后另一笔仍独立占款并保持告警。"""
    path = tmp_path / "independent.journal"
    a = opened(path)
    with closing(a.store):
        send = a.transport.write

        def lost(command, gate, wire):
            """记录真实测试写出后模拟连接中断。"""
            send(command, gate, wire)
            raise TimeoutError("回报中断")

        a.transport.write = lost
        assert not ask(a, "first", 1, "XYZ", flush=False, ttl=600)
        assert not ask(a, "second", 1, "ABC", flush=False, ttl=600)
        a.flush()
        left, right = a.transport.sent
        assert a.budget()["reserved"] == 202
        with closing(Journal(path, readonly=True)) as reader:
            evidence = Evidence(reader)

            def alarms():
                """真实通知按稳定的原请求身份分组。"""
                for batch in reader.follow():
                    evidence.restore(batch)
                return [
                    event
                    for event in evidence.pending_events
                    if event.category == "health_alert"
                    and ":orders:" in event.payload.metadata["incident_group"]
                ]

            assert evidence.unknown == {left.action, right.action}
            opened_notices = alarms()
            assert len(opened_notices) == 2
            groups = {e.payload.metadata["incident_group"] for e in opened_notices}
            assert len(groups) == 2
            event(a, status(left, "canceled"), status(left, "canceled"))
            event(a, status(left, "canceled"), at=T + timedelta(seconds=121))
            assert len(alarms()) == 2
            # 重复回报没有新证据。再次核对整个账户时，仍有一笔需要查原票。
            a.mark()
            assert not a.reconcile(snapshot(at=a.at))
            a.flush()
            records = alarms()
            assert evidence.unknown == {right.action} and a.budget()["reserved"] == 101
            assert (
                len(records) == 3
                and records[-1].payload.metadata["subtype"] == "recovery"
            )
            assert records[-1].payload.metadata["incident_group"] in groups
            at = T + timedelta(seconds=122)
            event(a, status(right, "canceled", at=at), at=at)
            check(a, at + timedelta(seconds=121))
            records = alarms()
            assert not evidence.unknown and a.budget()["reserved"] == 0
            assert len(records) == 4
            assert {e.payload.metadata["incident_group"] for e in records[2:]} == groups
            assert len({e.event_id for e in records}) == 4
            check_risk(records)
            with closing(Journal(path, readonly=True)) as cold:
                assert Evidence(cold).pending_events == evidence.pending_events


def test_unconfirmed_after_restart(tmp_path):
    """已提交写前依据，回执和异常尚未入库便失联。恢复仍无原票时应报告这笔占用。"""
    from qrs.execution.account import Account

    path = tmp_path / "unconfirmed.journal"
    a = opened(path)
    with closing(a.store):
        assert not ask(a, qty=1, flush=False)
        a._plan()
        a.commit()
        (order,) = a.working()
        cmd = order.pending
        assert cmd and not a.transport.sent
    b = Account(Journal(path), a.transport.clock, a.transport)
    with closing(b.store):
        b.prepare(a.scope, a.release)
        b.mark()
        b.record("restored", boot="restart")
        assert not b.reconcile(snapshot())
        b.flush()
        with closing(Journal(path, readonly=True)) as reader:
            evidence = Evidence(reader)
            assert evidence.unknown == {cmd.action}
            assert [
                entry["state"]
                for key, entry in evidence.incidents.items()
                if key.startswith("orders:")
            ] == ["open"]
            assert b.mode == "HALTED" and b.budget()["reserved"] == 101
            at = T + timedelta(seconds=1)
            event(b, status(cmd, "canceled", at=at), at=at)
            check(b, at)
            check(b, at + timedelta(seconds=121))
            for batch in reader.follow():
                evidence.restore(batch)
            assert not evidence.unknown and not b.transport.sent
            assert b.budget()["reserved"] == 0 and b.mode == "HALTED"
            group = [
                e.payload.metadata["subtype"]
                for e in evidence.pending_events
                if ":orders:" in e.payload.metadata["incident_group"]
            ]
            assert group == ["open", "recovery"]
            check_risk(
                [m for m in evidence.pending_events if m.category == "health_alert"]
            )


def test_first_stop_in_recovery_batch(tmp_path):
    """重连查获原单和迟到逐笔，首挂已写出等待核实，不能混入失联前的未知委托。"""
    from qrs.execution.account import Account

    path = tmp_path / "late-fill.journal"
    a = opened(path)
    with closing(a.store):
        assert not ask(a, qty=1)
        (cmd,) = a.transport.sent
    b = Account(Journal(path), a.transport.clock, a.transport)
    with closing(b.store):
        b.prepare(a.scope, a.release)
        b.mark()
        b.record("restored", boot="restart")
        b.receive(top())
        b.receive(status(cmd, "filled", 1))
        b.receive(fill(cmd))
        assert b.reconcile(snapshot(positions={"XYZ": 1}, cash=9900))
        b.flush()
        stop = a.transport.sent[-1]
        assert stop.kind == "stop" and b.orders[stop.ref].pending == stop
        with closing(Journal(path, readonly=True)) as reader:
            evidence = Evidence(reader)
            assert not evidence.unknown
            assert [e.payload.metadata["subtype"] for e in evidence.pending_events] == [
                "fill"
            ]
