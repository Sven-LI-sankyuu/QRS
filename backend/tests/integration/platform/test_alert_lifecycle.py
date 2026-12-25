"""隔离时钟与物理渠道，验证同一次发生在巡检、只读投影及复核入口中的身份。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qrs.api.queries.alerts import (
    delivery_alerts,
    deployment_alerts,
    project,
    service_alerts,
)
from qrs.config import Settings
from qrs.deployment.observation.health_probe import HealthProbe
from qrs.io import read_json, write_json
from qrs.notifications.contracts import (
    NotificationEvent,
    NotificationPayload,
    SendResult,
)
from qrs.notifications.query.misses import misses, review_misses
from qrs.notifications.store import NotificationStore


def event(key, subtype="open", **changes):
    """同一次故障的多个变化共享发生身份。"""
    return NotificationEvent(
        event_id=key,
        dedupe_key=key,
        title="样本",
        environment="platform",
        category="health_alert",
        severity="error",
        created_at=datetime.now(UTC),
        payload=NotificationPayload(
            metadata=dict(subtype=subtype, incident_group="provider")
        ),
        **changes,
    )


@pytest.mark.parametrize("outcome", ["unknown_timeout", "permanent_error", "sent"])
@pytest.mark.parametrize("target", ["original", "other", None])
def test_recovery_scope(tmp_path, outcome, target):
    """首次已收件，升级结果不明也不能借用旧地址或阻断同目标恢复。"""
    box = NotificationStore(tmp_path / "box.db")
    for name, subtype, result in [
        ("first", "open", "sent"),
        ("upgrade", "flapping", outcome),
    ]:
        box.emit_event(event(name, subtype), ["local"], targets={"local": target})
        box.finish(box.claim_due("local", 0), SendResult(state=result))
    box.emit_event(
        event("resolved", "recovery"), ["local"], targets={"local": "original"}
    )
    row = box.claim_due("local", 0)
    assert row["event_id"] == "resolved" and box.fault_received(row) == (
        target == "original"
    )
    with box.connect(readonly=True) as db:
        assert db.execute(
            "SELECT count(*) FROM deliveries WHERE state='unknown'"
        ).fetchone()[0] == int(outcome == "unknown_timeout")


def test_late_recovery(tmp_path):
    """故障未发时直接停发，已在途结果必须先落盘，限流重试不再发送。"""
    store = NotificationStore(tmp_path / "box.db")
    targets = {"a": "one", "b": "two"}
    store.emit_event(event("open"), list(targets), targets=targets)
    claimed = store.claim_due("a", 0)
    store.emit_event(event("resolved", "recovery"), list(targets), targets=targets)
    assert store.claim_due("a", 0) is None
    store.finish(claimed, SendResult(state="retryable_error"))
    for channel in targets:
        row = store.claim_due(channel, 0)
        assert row["event_id"] == "resolved" and not store.fault_received(row)


def test_exact_review(tmp_path):
    """过期原件不可改写，拒绝不完整清单，新增差异须另行核实。"""
    s = Settings(tmp_path, tmp_path / "storage")
    box = NotificationStore(s.storage_root / "notifications.db")

    def miss(key):
        """构造完整的路由与有效期记录。"""
        now = datetime.now(UTC)
        box.emit_event(event(key, expires_at=now + timedelta(seconds=10)), ["local"])
        box.expire(now + timedelta(seconds=20))
        return next(i for i in misses(s) if not i["review"])["occurrence"]

    args = dict(
        operator="demo",
        impact="订单提醒",
        evidence="回执与原事件",
        limitations="原因未确认",
        prevention="检查队列",
    )
    old = miss("one")
    batch = miss("two")
    with pytest.raises(ValueError):
        review_misses(s, old, **args)
    first = review_misses(s, batch, **args)
    assert review_misses(s, batch, **args) == first
    with pytest.raises(ValueError):
        review_misses(s, batch, **dict(args, impact="changed"))
    assert miss("three") != batch
    assert sorted((v["phase"], v["pending_count"]) for v in delivery_alerts(s)) == [
        ("history", 2),
        ("review", 1),
    ]
    with box.connect(readonly=True) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM deliveries WHERE attempt_count=0 "
                "AND state='failed' AND ack_at IS NULL"
            ).fetchone()[0]
            == 3
        )


def test_observer_replay(tmp_path, monkeypatch):
    """路由故障期间保留原发生与恢复，独立请求不被观察恢复或服务停用抹掉。"""
    s = Settings(tmp_path, tmp_path / "storage")
    write_json(s.config_root / "notifications/settings.yaml", dict(enabled=True))
    probe = HealthProbe(s, query=Mock())
    instance = SimpleNamespace(
        name="test",
        environment="paper",
        deployment_id="demo",
        metadata={},
        account_digest="account",
    )
    probe.registry = SimpleNamespace(
        get=lambda name: instance, control=lambda name: dict(state="paused")
    )
    probe._service_issues = lambda name: []
    start = datetime.now(UTC) - timedelta(seconds=600)
    mock = Mock(side_effect=ValueError("路由损坏"))
    monkeypatch.setattr(
        "qrs.deployment.observation.health_probe.emit_notification", mock
    )
    path = probe.root / "demo.json"

    def check(second, status, generation="one"):
        """从同批事实构造部署页和概览，禁止查询写入。"""
        at = start + timedelta(seconds=second)
        obs = dict(
            state=status,
            release="v1",
            started_at=generation,
            at=at.isoformat(),
            process="crashed_locked" if status == "failed" else "running",
        )
        issues = [
            dict(
                source="account",
                code="submission_unknown",
                message="未知",
                pending_ids=["one"],
            )
        ]
        if status in {"failed", "stale"}:
            issues.append(dict(source="observation", code="watch", message="中断"))
        state = dict(
            observers={"watch": obs},
            health=dict(status="degraded", active_issues=issues),
            execution_gate=dict(state="blocked"),
        )
        probe.query.status.return_value = state
        try:
            probe.tick("demo", at)
        except ValueError as exc:
            assert str(exc) == "路由损坏"
        item = dict(name="demo", deployment_id="demo", status=state)
        saved = path.read_bytes()
        ops = (
            [
                dict(
                    source="ops:watch",
                    title="watch",
                    severity="error",
                    detail="故障",
                    target_path="/",
                )
            ]
            if status == "failed"
            else []
        )
        local = deployment_alerts(s, item)
        top = service_alerts(s, ops, [item])
        assert project(s, [*top, *local]) == project(s, deployment_alerts(s, item))
        assert saved == path.read_bytes()
        return [r["occurrence"] for r in local if r["phase"] == "current"]

    assert len(check(0, "failed")) == 1
    first = check(61, "failed")
    assert len(first) == 2
    assert check(65, "stale", "two") == first
    assert check(70, "verified", "two") == first
    assert check(190, "unknown", "two") == first
    assert check(192, "verified", "two") == first
    assert check(191, "failed", "two") == first
    assert check(313, "verified", "two") == first[:1]
    mock.side_effect = None
    check(320, "failed")
    again = check(381, "failed")
    assert again[0] == first[0] and again[1] != first[1]
    assert check(382, "stopped") == first[:1]
    assert [r["closed_reason"] for r in read_json(path)["history"]] == [
        "recovered",
        "observation_stopped",
    ]


def test_observation_without_probe(tmp_path):
    """巡检证据缺失时展示同一发布的现场异常，保留未核实结论。"""
    s = Settings(tmp_path, tmp_path / "storage")
    status = dict(
        observers={
            "watch": dict(state="failed", process="crashed_locked", release="v1")
        },
        health=dict(
            status="degraded", active_issues=[dict(source="observation", code="watch")]
        ),
    )
    item = dict(name="test", deployment_id="demo", status=status)
    top = service_alerts(s, [dict(source="ops:watch")], [item])
    (row,) = project(s, [*top, *deployment_alerts(s, item)])
    assert row["condition"] == "unverified" and row["phase"] == "current"
    assert row["evidence"] == ["crashed_locked", "missing_snapshot"]
    assert not s.storage_root.exists()


def test_retired_observer_fails_before_control(tmp_path):
    """退场后拒绝沿用管家旧清单；其他服务可独立操作。"""
    from qrs.cli.ops import launch_specs

    s = Settings(tmp_path, tmp_path / "storage")
    other = SimpleNamespace(service_id="worker", observation_release=None)
    observer = SimpleNamespace(
        service_id="watch", deployment_id="demo", observation_release="v1"
    )
    with pytest.raises(ValueError, match="当前清单"):
        launch_specs(s, [other], "watch")
    with pytest.raises(KeyError, match="Deployment 不存在"):
        launch_specs(s, [other, observer], "watch")
    assert launch_specs(s, [other, observer], "worker") == [other]
    assert not s.storage_root.exists()


def test_confirmation_restart_and_late_sample(monkeypatch):
    """观察中断和重启打断计时，迟到样本不得撤销已经确认的发生。"""
    from qrs.notifications import incidents

    start = datetime(2026, 1, 1, tzinfo=UTC)
    state = {}

    def step(second, failing, expected, edge=None):
        """每次从持久化的事实继续。"""
        nonlocal state
        state, actual = incidents.advance_incident(
            state, failing, start + timedelta(seconds=second)
        )
        assert (state["state"], actual) == (expected, edge)

    step(0, True, "suspecting")
    step(59, False, "healthy")
    step(60, True, "suspecting")
    step(119, None, "suspecting")
    step(120, True, "suspecting")
    step(180, True, "open", "open")
    opened = state.copy()
    step(179, False, "open")
    assert state == opened
    step(182, False, "recovering")
    step(240, True, "flapping", "flapping")
    step(241, False, "recovering")
    step(360, None, "flapping")
    step(361, False, "recovering")
    monkeypatch.setattr(incidents, "PROCESS_ID", "new")
    step(481, False, "recovering")
    step(600, False, "recovering")
    step(601, False, "healthy", "recovered")
    assert state["incident_seq"] == opened["incident_seq"] == 1
    step(2500, True, "suspecting")
    step(2560, True, "open", "open")
    assert state["incident_seq"] == 2
