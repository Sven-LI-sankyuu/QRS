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
from qrs.notifications.query.notifications import NotificationQuery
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


@pytest.mark.parametrize("kind", ["market_watch", "periodic_report"])
def test_closing_price_precision_is_local_to_market_watch(kind):
    """同一份高精度数据只在看盘卡片按两位展示，保留空点和原始事件。"""
    tables = [
        dict(
            columns=["品种", "收盘"],
            rows=[["指数", "7,393.3999 点"], ["铜", "5.3780 美元/磅"], ["缺失", "—"]],
        )
    ]
    charts = [
        dict(
            kind="line",
            title="近期收盘",
            unit="点",
            decimals=2,
            points=[
                dict(at="2026-12-28T21:00:00Z", value=None),
                dict(at="2026-12-29T21:00:00Z", value=7393.39990234375),
            ],
        )
    ]
    row = event("close", kind=kind).model_copy(
        update={"payload": NotificationPayload(tables=tables, charts=charts)}
    )
    original = row.model_dump()
    body = {
        item["tag"]: item for item in render_pages(row)[0]["card"]["body"]["elements"]
    }
    assert row.model_dump() == original
    closes = [item["c1"] for item in body["table"]["rows"]]
    spec = body["chart"]["chart_spec"]
    values = [point["value"] for point in spec["data"]["values"]]
    if kind == "market_watch":
        assert closes == ["7,393.40 点", "5.38 美元/磅", "—"]
        assert values == [None, 7393.4]
        assert spec["axes"][1]["label"]["formatter"] == ",.2f"
        for mode in ("mark", "dimension"):
            assert (
                spec["tooltip"][mode]["content"][0]["valueFormatter"] == "{value:,.2f}"
            )
    else:
        assert closes == ["7,393.3999 点", "5.3780 美元/磅", "—"]
        assert values == [None, 7393.39990234375]
        assert "tooltip" not in spec and "label" not in spec["axes"][1]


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


def local_routes(settings, monkeypatch):
    """仅装配本地目标摘要，不打开网络。"""
    directory = settings.config_root / "notifications"
    write_json(
        directory / "channels.yaml", dict(channels=[channel("local").model_dump()])
    )
    write_json(directory / "routes.yaml", dict(routes=[dict(channel_ids=["local"])]))
    monkeypatch.setenv("TEST_URL", "http://localhost/offline")


def test_source_health(tmp_path, monkeypatch):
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
    assert pipeline_status(s)["status"] == "degraded"
    for name in ("service", "platform", "data"):
        write_json(
            root / (name + ".json"), dict(state="healthy", updated_at=timestamp())
        )
    assert pipeline_status(s)["configuration_error"]
    local_routes(s, monkeypatch)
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


@pytest.mark.parametrize("deployment", [None, "demo"])
@pytest.mark.parametrize(
    "age,expected", [(0, "healthy"), (45, "stale"), (-60, "stale")]
)
def test_probe_freshness(tmp_path, deployment, age, expected):
    """平台和部署摘要校验巡检时间，保留原始采样时间和磁盘证据。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    write_json(settings.config_root / "notifications/settings.yaml", dict(enabled=True))
    root = settings.storage_root / "health_probes"
    producer = "producer-demo" if deployment else "producers"
    write_json(root / f"{producer}.json", dict(state="healthy", updated_at=timestamp()))
    path = root / ("demo.json" if deployment else "service.json")
    at = (datetime.now(UTC) - timedelta(seconds=age)).isoformat()
    original = dict(state="healthy", updated_at=at, errors=[])
    write_json(path, original)
    page = NotificationQuery(settings).page(deployment_id=deployment, health_only=True)
    assert page["health_probe"] == dict(state=expected, updated_at=at)
    if not deployment:
        check = page["pipeline"]["source"]["checks"]["service"]
        assert check["state"] == expected and check["updated_at"] == at
    assert json.loads(path.read_text()) == original


@pytest.mark.parametrize("deployment", [None, "demo"])
def test_unreadable_probe_keeps_history(tmp_path, deployment, monkeypatch):
    """巡检原件损坏须明确报告，已持久化的通知仍可查阅。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    write_json(settings.config_root / "notifications/settings.yaml", dict(enabled=True))
    path = (
        settings.storage_root
        / "health_probes"
        / ("demo.json" if deployment else "service.json")
    )
    path.parent.mkdir(parents=True)
    path.write_text("{broken")
    local_routes(settings, monkeypatch)
    store = NotificationStore(settings.storage_root / "notifications.db")
    store.emit_event(event("order", "order", "L1"), ["local"])
    page = NotificationQuery(settings).page(deployment_id=deployment)
    assert page["health_probe"] is None
    assert "JSONDecodeError" in page["pipeline"]["configuration_error"]
    assert page["total"] == len(page["rows"]) == 1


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
            assert (
                json.loads(
                    (s.storage_root / "notification-incidents/demo.json").read_text()
                )["seq"]
                >= 2
            )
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


@pytest.mark.parametrize(
    "result",
    [
        "up_to_date",
        "succeeded",
        "waiting_observer",
        "confirmed",
        "retry_wait",
        "blocked",
    ],
)
def test_statement_retry_state(tmp_path, monkeypatch, result):
    """已发布和补取成功清除旧异常。新失败按当前错误类型与连续次数处理。"""
    from qrs.deployment.observation import statement_sync as sync
    from qrs.io import read_json

    settings = Settings(tmp_path, tmp_path / "store", runtime_override=tmp_path / "run")
    instance = SimpleNamespace(
        deployment_id="observer",
        environment="paper",
        account_digest="a" * 20,
        metadata={"broker_kind": "ibkr", "observation_source": "statement"},
    )
    registry = SimpleNamespace(
        get=lambda _: instance, control=lambda _: {"state": "active"}
    )
    monkeypatch.setattr(sync, "Deployments", lambda _: registry)
    monkeypatch.setattr(
        sync, "statement_status", lambda **_: {"status": "configured_unverified"}
    )
    now = datetime.now(UTC)
    target = datetime(2026, 12, 30, tzinfo=UTC).date()
    monkeypatch.setattr(sync, "target_date", lambda _: target)
    seen = set()
    if result == "up_to_date":
        seen.add("new")
    monkeypatch.setattr(
        sync,
        "published_through",
        lambda *_: (target if seen else target - timedelta(days=1), seen),
    )
    path = sync.sync_path(settings, instance)
    prior = sync.record_failure(
        settings, instance, {}, TimeoutError("生成超时"), now - timedelta(hours=2)
    )
    assert prior["error_type"] == "TimeoutError" and prior["failure_count"] == 1
    attempts = []

    def fetch(*args, **kwargs):
        """模拟实际子任务读到的持久状态，拒绝使用外部网络。"""
        attempts.append(read_json(path))
        if result == "retry_wait":
            raise RuntimeError("HTTP连接失败")
        if result == "blocked":
            raise ValueError("报表身份冲突")
        return {"sha256": "new", "xml_path": tmp_path / "sample.xml"}

    def publish(*args):
        """原件交给观察进程后，确认发布和等待发布分开。"""
        if result == "succeeded":
            seen.add("new")
        return {"status": "published" if seen else "registered"}

    monkeypatch.setattr(sync, "fetch_statement", fetch)
    monkeypatch.setattr(sync, "publish_statement", publish)
    row = sync.sync_once(settings, instance.deployment_id)
    expected = "waiting_observer" if result == "confirmed" else result
    assert row == read_json(path) and row["status"] == expected
    assert len(attempts) == int(result != "up_to_date")
    if result in {"blocked", "retry_wait"}:
        assert row["failure_count"] == 2 and row["error"]
        assert row["error_type"] == (
            "ValueError" if result == "blocked" else "RuntimeError"
        )
        assert bool(row["next_attempt_at"]) == (result == "retry_wait")
    else:
        assert row.get("error_type") is None and row["error"] is None
        assert row["failure_count"] == 0
        assert bool(row.get("last_success_at")) == (result == "succeeded")
    for current in attempts:
        assert current["status"] == "running" and current["failure_count"] == 1
        assert current.get("error_type") is None and current.get("error") is None
    if expected == "waiting_observer":
        at = datetime.fromisoformat(row["last_attempt_at"])
        assert (
            sync.sync_request(settings, instance, at + timedelta(seconds=300)) is None
        )
        assert read_json(path) == row
        if result == "confirmed":
            seen.add("new")
        check = at + timedelta(seconds=301)
        assert sync.sync_request(settings, instance, check) is None
        updated = read_json(path)
        if result == "confirmed":
            assert updated["status"] == "up_to_date" and not updated.get("error_type")
            assert updated["last_success_at"] == check.isoformat()
        else:
            assert (
                updated["status"] == "blocked"
                and updated["error_type"] == "TimeoutError"
            )
            assert "未被部署观察发布" in updated["error"]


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
        (s.storage_root / "notification-incidents/demo.json").read_text()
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


def test_independent_notification_evidence(tmp_path, monkeypatch):
    """进程、来源、配置和回执互不遮挡，读不到生产报告时其他巡检仍然可用。"""
    from qrs.api.queries.alerts import project
    from qrs.ops import query

    s = Settings(tmp_path, tmp_path / "storage")
    root = s.storage_root / "health_probes"
    config = s.config_root / "notifications/settings.yaml"
    write_json(config, dict(enabled=True))
    local_routes(s, monkeypatch)
    good = dict(state="healthy", updated_at=timestamp())
    stale = dict(
        state="healthy", updated_at=timestamp(datetime.now(UTC) - timedelta(minutes=1))
    )
    write_json(
        root / "activation.json",
        dict(activation_at=timestamp(datetime.now(UTC) - timedelta(minutes=3))),
    )
    for name in ("service", "platform"):
        write_json(root / (name + ".json"), good)
    write_json(root / "data.json", stale)
    worker = s.runtime_root / "services/notification-worker.json"
    write_json(worker, stale)
    monkeypatch.setattr(
        query,
        "ops_status",
        lambda _: [
            dict(
                service_id="notification_sources",
                actual_state="unverified",
                tier="infra",
                desired_state="running",
                last_error_summary="模拟故障",
            )
        ],
    )
    store = NotificationStore(s.storage_root / "notifications.db")
    store.emit_event(event("pending"), ["demo"])
    store.emit_event(event("unmatched"), [], reason="unmatched")
    alerts = project(s, query.ops_alerts(s))
    assert {a["source"] for a in alerts} == {
        "ops:notification_sources",
        "notifications:producers",
        "notifications:data",
        "notifications:routes",
        "ops:notification_sender",
    }
    assert len({a["occurrence"] for a in alerts}) == 5
    worker.unlink()
    status = pipeline_status(s)
    assert status["sender"]["queues"][0]["count"] == 1
    assert status["sender"]["state"] == "missing"
    write_json(
        worker,
        dict(**good, pid=os.getpid(), process_instance=process_identity(os.getpid())),
    )
    (root / "data.json").write_text("{")
    write_json(config, dict(invalid=True))
    status = pipeline_status(s)
    assert status["configuration_error"] and status["sender"]["state"] == "healthy"
    assert status["source"]["checks"]["data"]["state"] == "unreadable"
    assert status["current_counts"] == {"pending": 1}
    assert status["source"]["checks"]["platform"]["state"] == "healthy"
    assert all(a["source"] != "ops:notification_sender" for a in query.ops_alerts(s))


def test_receipt_matches_endpoint_tier_and_start(tmp_path, monkeypatch):
    """未验路径只能由同址、同级、本次启动以来的新受理证实。"""
    s = Settings(tmp_path, tmp_path / "storage")
    directory = s.config_root / "notifications"
    write_json(directory / "settings.yaml", dict(enabled=True))
    write_json(
        directory / "channels.yaml", dict(channels=[channel("local").model_dump()])
    )
    write_json(
        directory / "routes.yaml",
        dict(routes=[dict(alert_tier=["L1", "L2"], channel_ids=["local"])]),
    )
    started = timestamp(datetime.now(UTC) - timedelta(seconds=5))
    write_json(
        s.storage_root / "health_probes/activation.json", dict(activation_at=started)
    )
    worker = s.runtime_root / "services/notification-worker.json"
    write_json(
        worker,
        dict(
            state="healthy",
            pid=os.getpid(),
            process_instance=process_identity(os.getpid()),
            updated_at=timestamp(),
            started_at=started,
        ),
    )
    store = NotificationStore(s.storage_root / "notifications.db")
    monkeypatch.setenv("TEST_URL", "http://localhost/one")
    for key, tier, outcome in [
        ("uncertain", "L1", "unknown_timeout"),
        ("accepted", "L2", "sent"),
    ]:
        emit_notification(event(key, tier=tier), settings=s)
        store.finish(store.claim_due("local", 0), SendResult(state=outcome))
    info = pipeline_status(s)["sender"]["channels"]["local"]
    assert set(info["accepted_tiers"]) == {"L2"} and "L1" in info["unverified_tiers"]
    monkeypatch.setenv("TEST_URL", "http://localhost/two")
    info = pipeline_status(s)["sender"]["channels"]["local"]
    assert not info["verified"] and not info["accepted_tiers"]
    monkeypatch.setenv("TEST_URL", "http://localhost/one")
    write_json(
        worker,
        dict(
            state="healthy",
            pid=os.getpid(),
            process_instance=process_identity(os.getpid()),
            updated_at=timestamp(),
            started_at=timestamp(),
        ),
    )
    assert not pipeline_status(s)["sender"]["channels"]["local"]["accepted_tiers"]


def test_service_group_is_only_a_projection(tmp_path, monkeypatch):
    """同一管家中断只建立可见关联，独立问题、历史与原投递责任保留。"""
    from dataclasses import asdict
    from unittest.mock import Mock

    from qrs.api.queries.alerts import project, service_alerts
    from qrs.ops import notifications, query
    from qrs.ops.contracts import ServiceRuntimeRow, ServiceSpec

    s = Settings(tmp_path, tmp_path / "storage")
    write_json(s.config_root / "notifications/settings.yaml", dict(enabled=True))
    monkeypatch.setattr(
        "qrs.notifications.query.status.pipeline_status", lambda _: dict(enabled=False)
    )
    emit = Mock()
    monkeypatch.setattr(notifications, "emit_notification", emit)
    specs = {
        f"infra_{i}": ServiceSpec(
            service_id=f"infra_{i}",
            tier="infra",
            command=["example"],
            cwd=str(tmp_path),
        )
        for i in range(8)
    }
    now = datetime.now(UTC)
    rows = [
        ServiceRuntimeRow(
            name,
            "infra",
            desired_state="running",
            actual_state="running",
            supervisor_instance="former",
            supervisor_pid=os.getpid(),
            last_health_ok_at=now.isoformat(),
            probe_interval="5",
            launch_digest=query.launch_digest(spec),
        )
        for name, spec in specs.items()
    ]
    viewed = query.service_rows([asdict(r) for r in rows], specs)
    monkeypatch.setattr(query, "ops_status", lambda _: viewed)
    for seconds in (0, 70, 200):
        for row in rows:
            row.actual_state = "unverified"
            notifications.emit_service_edge(
                row,
                s,
                specs=specs,
                runtime=s.runtime_root,
                at=now + timedelta(seconds=seconds),
            )
    items = project(s, service_alerts(s, query.ops_alerts(s), []))
    assert len(items) == 8 and len({r["cause_id"] for r in items}) == 1
    assert len({r["issue_id"] for r in items}) == 8 and emit.call_count == 0
    assert "cause_id" not in project(s, [items[0].copy()])[0]
    rows[0].actual_state = "circuit_open"
    notifications.emit_service_edge(
        rows[0], s, specs=specs, runtime=s.runtime_root, at=now + timedelta(seconds=210)
    )
    viewed[0]["actual_state"] = "circuit_open"
    viewed[1]["actual_state"] = "running"
    items = project(s, service_alerts(s, query.ops_alerts(s), []))
    assert sum(bool(r.get("cause_id")) for r in items) == 6
    assert items[0]["source"] == "ops:infra_0" and emit.call_count == 1


def test_deployment_alerts_stay_separate(tmp_path, monkeypatch):
    """两份活动责任分别投递，暂停项无普通提醒，切换页面与重建发送器都不重投。"""
    from unittest.mock import Mock

    from qrs.deployment.observation import health_probe as hp
    from qrs.ops.contracts import ServiceSpec
    from qrs.ops.query import ops_alerts

    s = Settings(tmp_path, tmp_path / "store")
    write_json(s.config_root / "notifications/settings.yaml", dict(enabled=True))
    box = NotificationStore(s.storage_root / "notifications.db")
    names = ["alpha", "beta", "paused"]
    probe = hp.HealthProbe(s, query=Mock())
    probe.registry = SimpleNamespace(
        get=lambda k: SimpleNamespace(
            deployment_id=k, environment="paper", name=k, metadata={}
        ),
        control=lambda k: dict(state="paused" if k == "paused" else "active"),
    )
    probe.query.status.return_value = dict(
        health=dict(active_issues=[]), execution_gate=dict(state="blocked")
    )
    specs = [
        ServiceSpec(
            service_id=k,
            deployment_id=k,
            tier="infra",
            command=["test"],
            cwd=str(tmp_path),
        )
        for k in names
    ]
    rows = [
        dict(
            service_id=k,
            desired_state="running",
            actual_state="unverified",
            last_error_summary="管家待核实",
            last_exit_code=None,
        )
        for k in names
    ]
    probe._ops_snapshot = specs, rows, tmp_path
    events = []

    def capture(item, **_):
        """按各自部署交给两个隔离目标。"""
        events.append(item)
        return box.emit_event(item, [item.deployment_id])

    monkeypatch.setattr(hp, "emit_notification", capture)
    start = datetime.now(UTC)
    for offset in [0, 61, 80]:
        now = start + timedelta(seconds=offset)
        for key in names:
            write_json(
                probe.root / f"producer-{key}.json",
                dict(state="healthy", updated_at=now.isoformat()),
            )
            probe.tick(key, now)
    assert [e.deployment_id for e in events] == names[:2]
    assert len({e.event_id for e in events}) == 2
    assert all("process_unverified" in str(e.payload.metadata) for e in events)
    attempts = []

    def send(item):
        """以确定回执统计实际投递次数。"""
        attempts.append(item.event_id)
        return SendResult(state="sent")

    for _ in range(2):
        ops_alerts(s)
        NotificationWorker(
            box,
            [channel(k) for k in names[:2]],
            {k: SimpleNamespace(send=send) for k in names[:2]},
            clock=lambda: now,
        ).tick()
    assert sorted(attempts) == sorted(e.event_id for e in events)
    with box.connect(readonly=True) as db:
        assert [
            tuple(r)
            for r in db.execute(
                "select channel_id,state,attempt_count from deliveries order by 1"
            )
        ] == [(k, "sent", 1) for k in names[:2]]
