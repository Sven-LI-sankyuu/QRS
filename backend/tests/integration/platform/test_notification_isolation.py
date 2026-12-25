"""用本机临时账本、合成服务及可控假渠道复现通知交错，不接入真实服务。"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.observation.observation_duty import still_expected
from qrs.io import write_json
from qrs.notifications import build_worker, emit_notification
from qrs.notifications.adapters.feishu import render_pages
from qrs.notifications.contracts import (
    ChannelConfig,
    NotificationEvent,
    NotificationPayload,
    SendResult,
    timestamp,
)
from qrs.notifications.query.status import pipeline_status
from qrs.notifications.settings import NotificationSettings, Subscription
from qrs.notifications.store import NotificationStore
from qrs.notifications.worker import NotificationWorker
from qrs.ops.query import process_identity


def event(identity, kind="market_watch", tier="L2", **meta):
    """用稳定业务字段构造最小公开事件。"""
    deployment = meta.get("control_revision") or kind == "order" or tier == "L0"
    return NotificationEvent(
        event_id=identity,
        dedupe_key=identity,
        title="测试",
        environment="paper" if deployment else "platform",
        deployment_id="demo" if deployment else None,
        category=kind,
        alert_tier=tier,
        severity="error",
        created_at=datetime.now(UTC),
        payload=NotificationPayload(metadata=meta),
    )


def channel(name):
    """快慢两路只使用内存适配器。"""
    return ChannelConfig(
        channel_id=name,
        adapter="webhook",
        webhook_env="TEST_URL",
        minimum_send_interval=0,
    )


def test_blocked_channel(tmp_path):
    """未放行慢目标时快目标已完成两次，慢目标无重复领取。"""
    store = NotificationStore(tmp_path / "box.db")
    for key in ["slow", "fast1", "fast2"]:
        store.emit_event(event(key), ["slow" if key == "slow" else "fast"])
    release, entered, completed = Event(), Event(), Event()
    seen = []

    def send(row):
        """以信号控制在途请求，消除对机器速度的依赖。"""
        if row.event_id == "slow":
            entered.set()
            assert release.wait(10)
        seen.append(row.event_id)
        if row.event_id == "fast2":
            completed.set()
        return SendResult(state="sent")

    adapters = {k: SimpleNamespace(send=send) for k in ("slow", "fast")}
    worker = NotificationWorker(store, [channel(k) for k in adapters], adapters)
    with ThreadPoolExecutor(2) as pool:
        try:
            worker.poll(pool)
            assert entered.wait(3)
            deadline = time.monotonic() + 5
            while not completed.wait(0.01) and time.monotonic() < deadline:
                worker.poll(pool)
            assert seen == ["fast1", "fast2"]
        finally:
            release.set()
    assert seen == ["fast1", "fast2", "slow"]


def test_mixed_queue(tmp_path):
    """三次紧急后给成交机会，连续成交也必须让日报前进。"""
    db = NotificationStore(tmp_path / "out.db")
    for i in range(24):
        for prefix, kind, tier in [
            ("watch", "market_watch", "L2"),
            ("fill", "order", "L1"),
            ("risk", "health_alert", "L0"),
        ]:
            db.emit_event(event(prefix + str(i), kind, tier), ["mixed"])
    order = []
    for _ in range(72):
        row = db.claim_due("mixed", 0)
        order.append(row["event_id"])
        db.finish(row, SendResult(state="sent"))
    assert len(set(order)) == 72
    assert order[:4] == ["risk0", "risk1", "risk2", "fill0"]
    assert order.index("watch0") <= 15


def test_control_revision_and_claim(tmp_path, monkeypatch):
    """持写锁时控制不接触通知，暂停重启后已领取的旧报告静默。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    reg = Deployments(settings)
    now = datetime.now(UTC)
    instance = Deployment(
        name="demo",
        deployment_id="demo",
        strategy_id="example",
        environment="paper",
        currency="USD",
        account_digest="0" * 20,
        started_at=now,
        baseline_at=now,
    )
    write_json(
        reg.directory("demo") / "deployment.json", instance.model_dump(mode="json")
    )
    write_json(reg.directory("demo") / "control.json", dict(state="active", revision=1))
    store = NotificationStore(settings.storage_root / "notifications.db")
    sample = event("report", "periodic_report", control_revision=1)
    store.emit_event(sample, ["local"])
    worker = NotificationWorker(store, [channel("local")], {})

    def verify(row):
        """在领取之后、真实请求之前改变控制修订。"""
        with store.connect() as db, monkeypatch.context() as local:
            db.execute("BEGIN IMMEDIATE")
            local.setattr(
                NotificationStore, "connect", lambda *_: pytest.fail("控制访问通知库")
            )
            assert reg.transition("demo", "paused", "maintenance") == reg.control(
                "demo"
            )
            assert reg.transition("demo", "active", "finished")["revision"] == 3
            db.rollback()
        return still_expected(settings, row)

    worker.still_expected = verify
    worker.tick()
    with store.connect(readonly=True) as db:
        assert tuple(
            db.execute("SELECT state,attempt_count FROM deliveries").fetchone()
        ) == ("failed", 0)
    assert still_expected(
        settings, event("trade", "order", "L1", account_responsibility=True)
    )


def test_source_health(tmp_path):
    """全局启用边界不随查询移动，明确失败、未知、路由缺口各自留证。"""
    s = Settings(tmp_path, tmp_path / "storage")
    config = NotificationSettings(enabled=True, defaults=Subscription(enabled=False))
    assert config.enabled_for(event("watch")) and config.enabled_for(
        event("data", "health_alert", pipeline_id="cn")
    )
    write_json(
        s.config_root / "notifications/settings.yaml", config.model_dump(mode="json")
    )
    root = s.storage_root / "health_probes"
    write_json(root / "producers.json", dict(state="healthy", updated_at=timestamp()))
    write_json(
        s.runtime_root / "services/notification-worker.json",
        dict(
            state="healthy",
            updated_at=timestamp(),
            pid=os.getpid(),
            process_instance=process_identity(os.getpid()),
        ),
    )
    assert pipeline_status(s)["status"] == "unknown"
    write_json(
        root / "activation.json",
        dict(
            enabled=True,
            activation_at=timestamp(datetime.now(UTC) - timedelta(seconds=5)),
        ),
    )
    store = NotificationStore(s.storage_root / "notifications.db")
    for state in ("permanent_error", "unknown_timeout"):
        store.emit_event(event(state), ["local"])
        store.finish(store.claim_due("local", 0), SendResult(state=state))
    store.emit_event(event("none"), [], reason="unmatched")
    result = pipeline_status(s)
    assert result["status"] == "degraded"
    assert result["current_counts"] == dict(failed=1, unknown=1)
    assert result["disposition_counts"]["unmatched"] == 1
    assert store.claim_due("local", 0) is None


def test_changed_recipient(tmp_path, monkeypatch):
    """相同渠道名改地址后，原投递不能被新机器人领取发送。"""
    s = Settings(tmp_path, tmp_path / "storage")
    directory = s.config_root / "notifications"
    write_json(directory / "settings.yaml", dict(enabled=True))
    write_json(
        directory / "channels.yaml", dict(channels=[channel("local").model_dump()])
    )
    write_json(
        directory / "routes.yaml",
        dict(routes=[dict(source="market_watch", channel_ids=["local"])]),
    )
    monkeypatch.setenv("TEST_URL", "http://localhost/first")
    emit_notification(event("sample"), settings=s)
    monkeypatch.setenv("TEST_URL", "http://localhost/second")
    worker = build_worker(s)
    worker.adapters.clear()
    assert worker.tick()[0]["result"] == "target_changed"


@pytest.mark.parametrize("edge", ["open", "recovery"])
def test_private_diagnostics(edge, tmp_path):
    """旧异常、恢复与恶意链接中的诊断仅供本机查看。"""
    account = f"DU{123456:06d}"
    detail = f"Traceback {tmp_path / 'hidden' / 'params.py'} --token {account}"
    row = event(
        "sensitive",
        "health_alert",
        subtype=edge,
        root_cause=detail,
        traceback=detail,
        account="private-id",
    )
    row = row.model_copy(update={"details_url": "https://site/path?token=private-id"})
    card = json.dumps(render_pages(row), ensure_ascii=False)
    assert all(
        key not in card
        for key in ("hidden", "token", account, "private-id", "Traceback")
    )


def test_supervisor_keeps_control_with_corrupt_incident(tmp_path):
    """真实管家循环提供控制口，损坏事故状态只影响独立巡检。"""
    import asyncio
    import sys
    import tempfile
    from functools import partial

    from qrs.cli.ops import control
    from qrs.ops.client import request_control
    from qrs.ops.configuration import load_config
    from qrs.ops.notifications import check_services
    from qrs.ops.supervisor import Supervisor

    async def exercise(runtime):
        """启动合成服务，注入事故文件损坏，核对控制和变化历史。"""
        s = Settings(tmp_path, tmp_path / "storage", runtime_override=runtime)
        path = s.config_root / "ops/services.yaml"
        write_json(
            path,
            dict(
                root=str(tmp_path),
                database="{storage}/ops.db",
                runtime="{runtime}",
                services=[
                    dict(
                        service_id="demo",
                        cwd=str(tmp_path),
                        command=[
                            "/usr/bin/env",
                            "TEST=1",
                            sys.executable,
                            "-c",
                            "import time; time.sleep(30)",
                        ],
                        tier="infra",
                    )
                ],
            ),
        )
        specs, db, _ = load_config(path, settings=s)
        sup = Supervisor(specs, db, runtime)
        sup.on_control = partial(control, sup)
        target = runtime / "notification-incidents/demo.json"
        target.parent.mkdir()
        target.write_text("{broken")
        task = asyncio.create_task(sup.run())
        try:
            for _ in range(100):
                if sup.rows.get("demo") and sup.rows["demo"].actual_state == "running":
                    break
                await asyncio.sleep(0.03)
            assert check_services(s) == [
                dict(service_id="demo", error_type="JSONDecodeError")
            ]
            assert (await request_control(runtime, dict(action="ping")))["ok"]
            assert sup.rows["demo"].actual_state == "running"
            target.rename(target.with_suffix(".archive"))
            assert not check_services(s)
            assert json.loads(target.read_text())["seq"] >= 2
        finally:
            sup.stopping.set()
            await task

    with tempfile.TemporaryDirectory() as tmp:
        from pathlib import Path

        asyncio.run(exercise(Path(tmp)))


def test_shared_upstream_recovery_replay(tmp_path):
    """同一上游中断只报一次，重建巡检进度后仍须等两个不同数据集全部恢复。"""
    from qrs.data.pipelines.notifications import reconcile_runs
    from qrs.data.pipelines.ops_store import DataOpsStore

    s = Settings(tmp_path, tmp_path / "storage")
    directory = s.config_root / "notifications"
    write_json(directory / "settings.yaml", dict(enabled=True))
    write_json(
        directory / "channels.yaml", dict(channels=[channel("local").model_dump()])
    )
    write_json(
        directory / "routes.yaml",
        dict(routes=[dict(source="data", channel_ids=["local"])]),
    )
    store = DataOpsStore(s)
    since = datetime.now(UTC)
    pipelines = [
        dict(pipeline_id=name, dataset_key=name, source_id="sample", label=name)
        for name in ("a", "b")
    ]

    def check():
        """模拟全新进程，只从已提交的两个账本重建状态。"""
        return reconcile_runs(
            store,
            NotificationSettings(enabled=True),
            pipelines,
            datetime.now(UTC),
            since,
        )

    for p in pipelines:
        name = p["pipeline_id"]
        for attempt in range(3):
            rid = f"{name}-{attempt}"
            store.record_run_start(
                rid,
                name,
                pipeline_id=name,
                source_id="sample",
                trigger="scheduled",
                target_date="2026-12-23",
            )
            store.record_run_failure(
                rid,
                "UPSTREAM_DISCONNECTED",
                "连接中断",
                next_retry_at=timestamp(),
                evidence_path=None,
            )
    assert len(check()) == len(check()) == 1
    for p in pipelines:
        name = p["pipeline_id"]
        store.record_run_start(
            name,
            name,
            pipeline_id=name,
            source_id="sample",
            trigger="scheduled",
            target_date="2026-12-23",
        )
        store.record_run_success(name, name + "-revision")
        assert bool(check()) == (name == "a")
    assert not check()
    with NotificationStore(s.storage_root / "notifications.db").connect(
        readonly=True
    ) as db:
        rows = [
            json.loads(r[0])["payload"]["metadata"]
            for r in db.execute("SELECT payload_json FROM events ORDER BY rowid")
        ]
    assert [r["subtype"] for r in rows] == ["fault", "recovery"]
    assert rows[0]["affected_pipelines"] == ["a", "b"]
    assert {r["published_revision"] for r in rows[1]["resolutions"]} == {
        "a-revision",
        "b-revision",
    }


def test_recovery_recipient(tmp_path):
    """拒收故障或故障后新加的收件人都不会单独收到恢复。"""
    db = NotificationStore(tmp_path / "out.db")
    targets = {name: name for name in ("good", "bad", "new")}
    db.emit_event(
        event("open", "health_alert", incident_group="test", subtype="fault"),
        ["good", "bad"],
        targets=targets,
    )
    db.finish(db.claim_due("good", 0), SendResult(state="sent"))
    db.finish(db.claim_due("bad", 0), SendResult(state="permanent_error"))
    db.emit_event(
        event("close", "health_alert", incident_group="test", subtype="recovery"),
        ["good", "bad", "new"],
        targets=targets,
    )
    names = ["good", "bad", "new"]
    worker = NotificationWorker(
        db,
        [channel(k) for k in names],
        {"good": SimpleNamespace(send=lambda _: SendResult(state="sent"))},
    )
    assert [v["result"] for v in worker.tick()] == [
        "sent",
        "fault_not_received",
        "fault_not_received",
    ]


def test_reject_duplicate_maintenance():
    """独立调度与独立观察能并行，共用数据或账户职责则拒绝。"""
    from qrs.ops.configuration import verify_maintenance

    observer = SimpleNamespace(
        service_id="observer", command=["qrs.ops.maintenance", "--observations-only"]
    )
    scheduler = SimpleNamespace(
        service_id="scheduler", command=["data", "maintain-all", "--data-only"]
    )
    verify_maintenance([observer, scheduler])
    scheduler.command.pop()
    with pytest.raises(ValueError, match="观察职责重复"):
        verify_maintenance([observer, scheduler])


@pytest.mark.parametrize("session,hour", [("2026-12-23", 10), ("2026-07-07", 9)])
def test_daily_statement_deadline(session, hour):
    """纯日报账户等到纽约次日的报表窗口，夏令时也不套用实时账户截止点。"""
    from qrs.deployment.observation.notification_schedule import report_windows

    instance = SimpleNamespace(
        calendar="XNYS", metadata=dict(observation_source="statement")
    )
    day = datetime.fromisoformat(session).replace(tzinfo=UTC)
    (deadline,) = [
        end
        for dt, kind, _, end in report_windows(instance, day)
        if dt == session and kind == "close"
    ]
    assert deadline == day + timedelta(days=1, hours=hour, minutes=15)


def test_service_edges_survive_poll_gap(tmp_path, monkeypatch):
    """两轮间经过退避、熔断与持续恢复，保留历史，不补送过时故障。"""
    from qrs.ops import configuration
    from qrs.ops.contracts import ServiceRuntimeRow, ServiceSpec
    from qrs.ops.notifications import check_services
    from qrs.ops.store import OpsStore

    s = Settings(tmp_path, tmp_path / "storage")
    directory = s.config_root / "notifications"
    write_json(directory / "settings.yaml", dict(enabled=True))
    write_json(
        directory / "channels.yaml", dict(channels=[channel("local").model_dump()])
    )
    write_json(
        directory / "routes.yaml",
        dict(routes=[dict(source="service", channel_ids=["local"])]),
    )
    write_json(s.config_root / "ops/services.yaml", {})
    path = s.storage_root / "ops.db"
    store = OpsStore(path)
    spec = ServiceSpec(
        service_id="demo", tier="infra", command=["demo"], cwd=str(tmp_path)
    )
    monkeypatch.setattr(
        configuration, "load_config", lambda *a, **kw: ([spec], path, s.runtime_root)
    )
    row = ServiceRuntimeRow("demo", "infra", desired_state="running", last_exit_code=0)
    for state, seconds in [
        ("backing_off", 200),
        ("circuit_open", 190),
        ("running", 180),
    ]:
        row.actual_state = state
        row.updated_at = timestamp(datetime.now(UTC) - timedelta(seconds=seconds))
        store.write(row)
    # 用同一条运行事实模拟健康的当前探针，历史仍从真实数据库读取。
    monkeypatch.setattr("qrs.ops.query.service_rows", lambda rows, specs: rows)
    assert not check_services(s)
    row.desired_state = row.actual_state = "stopped"
    row.updated_at = timestamp()
    store.write(row)
    assert not check_services(s)
    assert not check_services(s)
    with NotificationStore(s.storage_root / "notifications.db").connect(
        readonly=True
    ) as db:
        assert [
            r[0].rsplit(":", 1)[-1]
            for r in db.execute("SELECT dedupe_key FROM events ORDER BY rowid")
        ] == ["recovered"]
        assert (
            db.execute("SELECT count(*) FROM deliveries WHERE state='sent'").fetchone()[
                0
            ]
            == 0
        )
    history = json.loads(
        (s.runtime_root / "notification-incidents/demo.json").read_text()
    )["history"]
    assert len(history) == 1 and history[0]["closed_reason"] == "recovered"


def test_request_outcomes(monkeypatch):
    """未发请求、限流、明确拒绝和已发送后回复丢失各有独立结果。"""
    from unittest.mock import Mock

    import requests

    from qrs.notifications.adapters import feishu

    adapter = feishu.FeishuWebhookAdapter(
        "https://open.feishu.cn/open-apis/bot/v2/hook/test"
    )
    row = event("network", "health_alert", service_id="test")
    post = Mock(
        side_effect=[
            requests.ConnectTimeout(),
            requests.ReadTimeout(),
            SimpleNamespace(status_code=429),
            SimpleNamespace(status_code=403),
        ]
    )
    monkeypatch.setattr(feishu.requests, "post", post)
    assert [adapter.send(row).state for _ in range(4)] == [
        "retryable_error",
        "unknown_timeout",
        "retryable_error",
        "permanent_error",
    ]
    monkeypatch.setattr(feishu, "render_pages", Mock(side_effect=ValueError))
    assert adapter.send(row).state == "permanent_error"
    assert post.call_count == 4


def test_risk_check_continues_while_report_is_busy(tmp_path, monkeypatch):
    """报告保持在途时再次核对资金风险，同一报告没有重叠执行。"""
    from threading import Thread

    from qrs.ops import notification_maintenance as maintenance

    s = Settings(tmp_path, tmp_path / "storage")
    entered, release, first, second, step, stop = (Event() for _ in range(6))
    reports = []

    def check(settings, name):
        """报告等待测试信号，其余三个来源各自返回。"""
        if name == "producers":
            reports.append(name)
            entered.set()
            assert release.wait(8)
        if name == "service":
            (second if first.is_set() else first).set()

    def advance(seconds):
        """由测试推进一轮轮询，保留真实执行池和独占锁。"""
        assert step.wait(8)
        step.clear()

    monkeypatch.setattr(maintenance, "_check", check)
    thread = Thread(
        target=maintenance.run_sources,
        args=(s, SimpleNamespace(is_set=stop.is_set, wait=advance)),
    )
    thread.start()
    try:
        assert entered.wait(3) and first.wait(3)
        step.set()
        deadline = time.monotonic() + 3
        while not second.wait(0.01) and time.monotonic() < deadline:
            step.set()
        assert second.is_set()
        assert reports == ["producers"]
    finally:
        stop.set()
        step.set()
        release.set()
        thread.join(8)
    assert not thread.is_alive()


def test_frozen_observer_exec_identity(tmp_path):
    """观察发布核验后原地执行冻结程序，目录、参数或解释器变化时仍拒绝。"""
    import sys

    from qrs.ops.query import _observation_launcher

    frozen = tmp_path / "frozen" / "sample"
    source = frozen / "backend/src"
    source.mkdir(parents=True)
    (tmp_path / "cwd").symlink_to(source)
    (tmp_path / "exe").symlink_to(sys.executable)
    prefix = [sys.executable, "-m", "qrs.cli.app", "deployment"]
    launch = [*prefix, "observe-release", str(frozen), "a" * 64]
    spec = SimpleNamespace(
        command=["/usr/bin/env", "X=Y", *launch], observation_release="sample"
    )
    actual = [*prefix, "observe-broker", str(frozen / "deployment.yaml")]

    def encode(argv):
        """Linux 进程参数按空字节切分，最后一个参数同样有终止符。"""
        return os.fsencode("\0".join([*argv, ""]))

    assert _observation_launcher(tmp_path, encode(actual), spec) == encode(launch)
    for args in [
        actual + ["--once"],
        actual[:-1] + ["other.yaml"],
        ["/wrong/python", *actual[1:]],
    ]:
        assert _observation_launcher(tmp_path, encode(args), spec) == encode(args)
    (tmp_path / "cwd").unlink()
    assert _observation_launcher(tmp_path, encode(actual), spec) == encode(actual)


def test_two_targets_across_sender_restart(tmp_path):
    """跨重启保留每个目标的真实尝试次数，租约过期与回包丢失都不能重发。"""
    path = tmp_path / "box.db"
    box = NotificationStore(path)
    now = datetime.now(UTC)
    names = ["alpha", "beta"]
    attempts = []

    def send(item):
        """第一个目标依次出现限流、拒绝、断连与响应丢失。"""
        attempts.append(item.event_id)
        if item.event_id == "lost":
            raise ConnectionError
        result = {
            "busy": "retryable_error" if attempts.count("busy") == 1 else "sent",
            "deny": "permanent_error",
            "timeout": "unknown_timeout",
        }
        return SendResult(state=result[item.event_id])

    def restart():
        """第二个目标始终接收成功，每次按同一路径重建真实发送器。"""
        return NotificationWorker(
            NotificationStore(path),
            [channel(k) for k in names],
            dict(
                alpha=SimpleNamespace(send=send),
                beta=SimpleNamespace(send=lambda _: SendResult(state="sent")),
            ),
            clock=lambda: now,
        )

    for key in ["crash", "busy", "deny", "lost", "timeout", "expired"]:
        sample = event(key)
        if key == "expired":
            sample = sample.model_copy(
                update={"expires_at": now + timedelta(seconds=5)}
            )
        box.emit_event(sample, names)
        box.emit_event(sample, names)
    now += timedelta(seconds=1)
    claimed = box.claim_due("alpha", 0, now=now)
    assert claimed["event_id"] == "crash"

    def states(name):
        """从原件取状态、尝试次数与失败原因。"""
        with box.connect(readonly=True) as db:
            return {
                key: (state, count, json.loads(error)["code"] if error else None)
                for key, state, count, error in db.execute(
                    "SELECT event_id,state,attempt_count,last_error FROM deliveries "
                    "WHERE channel_id=?",
                    (name,),
                )
            }

    assert len(restart().tick()) == 6
    assert set(states("beta").values()) == {("sent", 1, None)}
    assert states("alpha")["crash"] == ("sending", 1, None)
    now += timedelta(seconds=31)
    box.expire(now)
    with pytest.raises(ValueError, match="租约"):
        box.finish(claimed, SendResult(state="sent"), now=now)
    restart().tick()
    assert states("alpha")["busy"] == ("pending", 1, "retryable_error")
    now += timedelta(seconds=3)
    restart().tick()
    assert states("alpha") == {
        "crash": ("unknown", 1, "lease_expired"),
        "busy": ("sent", 2, None),
        "deny": ("failed", 1, "permanent_error"),
        "lost": ("unknown", 1, "unknown_timeout"),
        "timeout": ("unknown", 1, "unknown_timeout"),
        "expired": ("failed", 0, "expired"),
    }
    assert attempts == ["busy", "deny", "lost", "timeout", "busy"]
    assert restart().tick() == []
