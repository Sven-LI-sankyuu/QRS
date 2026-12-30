"""使用隔离账户、模拟时间与断开的传输重放告警，禁止外部发送。"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from qrs.data.pipelines.pipeline_sources import eastmoney_frame
from qrs.data.transport.transport_policy import (
    DEFAULTS,
    ProviderSession,
    ProviderTransportPolicy,
)
from qrs.deployment.observation import health_probe as hp


def test_disconnect_budget(tmp_path, monkeypatch):
    """每轮真实调用次数受唯一预算限制。"""
    send = Mock(side_effect=requests.ConnectionError("offline"))
    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(ProviderSession, "_take_token", lambda self: None)
    policy = ProviderTransportPolicy(**DEFAULTS["eastmoney"], backoff_seconds=0)
    item = SimpleNamespace(
        upstream_symbol="000300.SS", relationship="index", benchmark_id="demo"
    )
    with ProviderSession(
        "eastmoney", SimpleNamespace(runtime_root=tmp_path), policy
    ) as session:
        for n in (1, 2):
            with pytest.raises(requests.ConnectionError):
                eastmoney_frame(
                    session, item, date(2026, 12, 11), date(2026, 12, 12), tmp_path
                )
            assert send.call_count == 3 * n


@pytest.fixture
def sample(tmp_path, monkeypatch):
    """捕获发件箱入口，保留实际事故文件。"""
    instance = SimpleNamespace(
        deployment_id="demo", environment="paper", name="test", metadata={}
    )
    config = SimpleNamespace(
        enabled=True,
        display_timezone="Asia/Shanghai",
        subscription=Mock(return_value=SimpleNamespace(enabled=True)),
        link=lambda path: "https://example.org/" + path,
    )
    send = Mock()
    monkeypatch.setattr(hp, "load_settings", Mock(return_value=config))
    monkeypatch.setattr(hp, "emit_notification", send)
    probe = hp.HealthProbe(
        SimpleNamespace(config_root=tmp_path, storage_root=tmp_path), query=Mock()
    )
    probe.registry = SimpleNamespace(
        get=lambda _: instance, control=lambda _: {"state": "paused"}
    )
    probe._service_issues = lambda _: []

    def tick(elapsed, issue):
        """按调用者提供的事实推进。"""
        probe.query.status.side_effect = issue if isinstance(issue, Exception) else None
        probe.query.status.return_value = {
            "health": {
                "active_issues": [
                    dict(
                        code="submission_unknown",
                        source="account",
                        severity="error",
                        message="未知提交",
                        references=issue,
                    )
                ]
                if issue
                else []
            },
            "execution_gate": {"state": "blocked"},
        }
        return probe.tick(
            "demo", datetime(2026, 12, 13, tzinfo=UTC) + timedelta(seconds=elapsed)
        )

    return tick, send, config


@pytest.mark.parametrize("failure", [FileNotFoundError(), ValueError("损坏")])
def test_unknown_not_recovered(sample, failure):
    """缺证据期间保留未决，恢复需要完整连续窗口。"""
    tick, send, _ = sample
    tick(0, ["a"])
    for second in (10, 131):
        result = tick(second, failure)
        assert result["families"]["account:submission_unknown:L0"]["state"] == "open"
        assert any(i["code"] == "submission_unknown" for i in result["issues"])
    tick(132, [])
    tick(250, failure)
    tick(252, [])
    tick(371, [])
    assert send.call_count == 1
    tick(372, [])
    tick(500, [])
    assert [c.args[0].title for c in send.call_args_list] == ["账户风险", "运行恢复"]
    assert all(
        c.args[0].payload.metadata["execution_gate"] == "blocked"
        for c in send.call_args_list
    )


def test_confirmed_resolution(sample):
    """单笔解决不清除第二笔，重复输入不重复开单。"""
    tick, send, _ = sample
    for second, ids in [
        (0, ["a", "b"]),
        (1, ["b"]),
        (2, ["b"]),
        (10, []),
        (131, []),
        (132, []),
    ]:
        tick(second, ids)
    assert [c.args[0].title for c in send.call_args_list] == ["账户风险", "运行恢复"]


def test_restart_new_order_and_disabled(sample, monkeypatch):
    """新增未决应立即报告，重启打断计时，关闭订阅仍保留风险。"""
    from qrs.notifications import incidents

    tick, send, config = sample
    tick(0, ["a"])
    tick(1, ["a", "b"])
    tick(2, ["a", "b"])
    tick(10, [])
    monkeypatch.setattr(incidents, "PROCESS_ID", "next")
    tick(131, [])
    assert send.call_count == 2
    tick(251, [])
    assert send.call_count == 3
    config.enabled = False
    assert tick(300, ["c"])["state"] == "degraded"
    assert send.call_count == 3


def test_ledger_independent_of_observation(tmp_path, monkeypatch):
    """损坏观察不影响账本。只有原单回执能清除，人工停单一直生效。"""
    import sqlite3

    from qrs.brokers.contracts import BrokerOrderRequest, BrokerOrderStatus
    from qrs.brokers.risk.stop import KillSwitchStore
    from qrs.config import Settings
    from qrs.deployment.definition.deployment_registry import Deployment, Deployments
    from qrs.deployment.observation.broker_observation import account_database
    from qrs.deployment.query.trading_status import TradingStatusQuery
    from qrs.io import write_json

    settings = Settings(tmp_path, tmp_path / "storage")
    now = datetime.now(UTC)
    item = Deployment(
        deployment_id="demo",
        name="demo",
        environment="paper",
        account_digest="1" * 20,
        currency="USD",
        started_at=now,
        baseline_at=now,
        metadata={"observation_source": "broker"},
    )
    registry = Deployments(settings)
    registry.create(item)
    path = account_database(settings, item)
    KillSwitchStore(path).halt("停单")
    order = BrokerOrderRequest(
        client_order_id="original",
        symbol="DEMO",
        quantity=1,
        side="buy",
        order_type="market",
    )
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE broker_submissions(client_id TEXT,request TEXT,result TEXT)"
        )
        db.execute("CREATE TABLE broker_cancellations(order_id TEXT,result TEXT)")
        db.execute(
            "INSERT INTO broker_submissions VALUES('original',?,NULL)",
            (order.model_dump_json(),),
        )
        db.execute("INSERT INTO broker_cancellations VALUES('other',NULL)")
    write_json(settings.storage_root / "deployment_views/demo/latest.json", {})
    query = TradingStatusQuery(settings)
    result = query.status("demo", include_probe=False)
    issues = result["health"]["active_issues"]
    assert {i["code"] for i in issues} == {
        "submission_unknown",
        "cancellation_unknown",
        "missing",
    }
    original = next(i for i in issues if i["code"] == "submission_unknown")
    assert original["halted_at"] and original["checked_at"]
    write_json(
        settings.storage_root / "health_probes/demo.json",
        {
            "families": {
                "account:submission_unknown:L0": {"state": "open", "issues": [original]}
            }
        },
    )
    with sqlite3.connect(path) as db:
        db.execute("UPDATE broker_submissions SET result='{}'")
    assert "submission_unknown" in {
        i["code"] for i in query.status("demo")["health"]["active_issues"]
    }
    receipt = BrokerOrderStatus(request=order, order_id="ticket", state="canceled")
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE broker_submissions SET result=?", (receipt.model_dump_json(),)
        )
    result = query.status("demo")
    assert {i["code"] for i in result["health"]["active_issues"]} == {
        "cancellation_unknown",
        "missing",
    }
    assert result["execution_gate"]["state"] == "blocked"
    assert KillSwitchStore(path).status().state == "halted"


def test_data_recovery_and_terminal_failure(tmp_path, monkeypatch):
    """终止错误当轮报告，后续发布缺一标的或来源错配都不能归档原故障。"""
    import pandas as pd

    from qrs.config import Settings
    from qrs.data.pipelines import display_feeds as display
    from qrs.data.pipelines import pipeline_worker as worker
    from qrs.data.pipelines.ops_store import DataOpsStore

    settings = Settings(tmp_path, tmp_path / "storage")
    store = DataOpsStore(settings)
    pipeline = dict(
        kind="market_watch",
        label="demo",
        pipeline_id="cn",
        source_id="eastmoney",
        dataset_key="feed:demo",
    )
    from qrs.data.pipelines.notifications import reconcile_runs
    from qrs.io import write_json
    from qrs.notifications.settings import NotificationSettings
    from qrs.notifications.store import NotificationStore

    directory = settings.config_root / "notifications"
    write_json(directory / "settings.yaml", dict(enabled=True))
    write_json(directory / "routes.yaml", dict(routes=[dict(channel_ids=["demo"])]))
    write_json(
        directory / "channels.yaml",
        dict(
            channels=[
                dict(channel_id="demo", adapter="webhook", webhook_env="SAMPLE_URL")
            ]
        ),
    )
    since = datetime.now(UTC)
    events = []

    refresh = Mock(side_effect=ValueError("FEED_INVALID_PRICE：bad"))
    monkeypatch.setattr(display, "refresh_display_feed", refresh)

    def run(identity, target):
        """执行实际运行边界，用受控版本替代外部下载。"""
        store.record_run_start(
            identity,
            "feed:demo",
            pipeline_id="cn",
            source_id="eastmoney",
            trigger="scheduled",
            target_date=target,
            metadata={"pipeline": pipeline},
        )
        result = worker.execute_pipeline(settings, identity)
        if identity == "first":
            assert not (settings.storage_root / "notifications.db").exists()
        reconcile_runs(
            store,
            NotificationSettings(enabled=True),
            [pipeline],
            datetime.now(UTC),
            since,
        )
        with NotificationStore(settings.storage_root / "notifications.db").connect(
            readonly=True
        ) as db:
            events[:] = [
                r[0]
                for r in db.execute(
                    "SELECT "
                    "json_extract(payload_json,'$.payload.metadata.subtype') "
                    "FROM events ORDER BY rowid"
                )
            ]
        return result

    old, new = "2026-12-11", "2026-12-14"
    assert run("first", old) == 1 and len(events) == 1
    assert store.run("first")["next_retry_at"] is None
    refresh.side_effect = None
    refresh.return_value = {"feed_id": "demo", "feed_revision": "v"}
    frames = {}
    monkeypatch.setattr(
        display,
        "display_source",
        Mock(
            return_value=(
                tmp_path,
                dict(symbols=["a", "b"], upstream_source_id="eastmoney"),
            )
        ),
    )
    monkeypatch.setattr(display, "display_frames", Mock(return_value=frames))
    for symbol in ("a", "b"):
        frames[symbol] = pd.DataFrame(
            dict(
                date=["2026-12-10", old, new],
                open=1,
                high=2,
                low=1,
                close=2,
                volume=3,
                provider_used="eastmoney",
            )
        )
    frames["b"].loc[1, "provider_used"] = "other"
    assert run("second", new) == 1
    assert len(events) == 2 and store.run("first")["state"] == "failed"
    frames["b"].loc[1, "provider_used"] = "eastmoney"
    assert run("third", new) == run("fourth", new) == 0
    assert store.run("first")["state"] == "superseded"
    assert events == [
        "fault",
        "fault",
        "recovery",
    ]


def test_price_evidence():
    """微小矛盾和严重错误同样拒绝，保留整个批次的证据。"""
    import pandas as pd

    from qrs.data.quality.feed_validation import _validate_prices

    frame = pd.DataFrame(
        dict(
            symbol="A",
            timestamp=pd.to_datetime(["2010-01-04", "2015-03-27"]),
            open=[3536, 3957.542],
            high=[3537, 3993.032],
            low=[3535.230, 3993.032],
            close=[3535.229, 3993.032],
            volume=1,
        )
    )
    for batch in (frame.iloc[:1], frame.iloc[1:], frame):
        with pytest.raises(ValueError, match="FEED_INVALID_PRICE") as exc:
            _validate_prices(batch)
        assert exc.value.source_evidence["count"] == len(batch)
    report = exc.value.source_evidence
    assert report["max_deviation"] == pytest.approx(35.490)
    assert len(report["dates"]) == len(report["samples"]) == 2


def test_overview_fault_isolation_and_scope(tmp_path, monkeypatch):
    """二十项成功不遮盖旧故障，索引和单市场故障不能影响独立账户风险。"""
    from qrs.api.queries import overview_query as overview
    from qrs.config import Settings
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.query.market_watch import WatchMarket
    from qrs.experiment.definition.index import Registry

    settings = Settings(tmp_path, tmp_path / "storage")
    query = overview.OverviewQuery()
    query.settings = settings
    settings.ensure_directories()
    query.registry = Registry(settings)
    query.deployment_query = Mock()
    query._overview_index = Mock(side_effect=ValueError("private"))
    state = dict(
        health=dict(
            status="stale",
            active_issues=[
                dict(
                    source="account",
                    code="submission_unknown",
                    message="未知",
                    severity="error",
                )
            ],
        ),
        execution_gate=dict(state="blocked"),
        notification=dict(status="inactive"),
    )
    item = dict(
        deployment_id="demo",
        name="demo",
        strategy_id=None,
        strategy_name="demo",
        lifecycle="paused",
        environment="paper",
        currency="USD",
        latest_equity=None,
        latest_fact_at=None,
        return_verified=False,
        change_percent=None,
        return_session_date=None,
        status=state,
    )
    query.deployment_query.summaries.return_value = [
        item,
        {
            **item,
            "deployment_id": "paused",
            "status": {**state, "health": dict(status="stale", active_issues=[])},
        },
    ]
    store = DataOpsStore(settings)
    store.configure(
        dict(
            label="看盘",
            pipeline_id="cn",
            source_id="eastmoney",
            kind="market_watch",
            calendar="XSHG",
            schedule_rule="daily_post_close:XSHG:30",
            dataset_key="feed:demo",
            enabled=True,
        )
    )
    store.record_run_start(
        "failed",
        "feed:demo",
        pipeline_id="cn",
        source_id="eastmoney",
        trigger="scheduled",
        target_date="2026-12-11",
    )
    store.record_run_failure(
        "failed", "TEST", "disconnect", evidence_path="evidence", next_retry_at=None
    )
    for idx in range(20):
        store.record_run_start(
            str(idx),
            "feed:other",
            pipeline_id=None,
            source_id="other",
            trigger="manual",
            target_date=None,
        )
        store.record_run_success(str(idx), "v")

    def sessions(self, **kwargs):
        """明确声明一个同源缺口和一个独立读取故障。"""
        if self.market == WatchMarket.US:
            raise FileNotFoundError("secret path")
        return dict(
            source_id="eastmoney",
            dataset_id="demo",
            lagging=self.market == WatchMarket.CN,
            target_session="2026-12-11",
            last_published_session="2026-12-10",
            covered_dates=["2026-12-10"],
        )

    monkeypatch.setattr(overview.MarketWatchQuery, "sessions", sessions)
    out = query.overview()
    assert set(out["errors"]) == {"研究索引", "看盘/us"}
    assert (
        out["counts"]["strategies"] is None and out["counts"]["deployment_issues"] == 1
    )
    assert out["infrastructure"]["data_jobs"] == dict(total=20, succeeded=20, failed=0)
    first, second, scheduler = out["alerts"]
    assert scheduler["code"] == "SCHEDULER_HEARTBEAT_STALE"
    assert first["severity"] == "error" and first["target_path"] == "/deployments/demo"
    assert second["related_path"] == "/market-watch?market=cn"
    state["health"]["status"] = "offline"
    state["health"]["active_issues"][0]["message"] = "文案变化"
    assert query.overview()["alerts"][0]["occurrence"] == first["occurrence"]
    query._overview_index.side_effect = AssertionError("unexpected")
    with pytest.raises(AssertionError, match="unexpected"):
        query.overview()


def test_manual_failures_share_scope(tmp_path):
    """同源同范围两次失败归组，另一来源成功不能覆盖。"""
    from qrs.config import Settings
    from qrs.data.pipelines.ops_store import DataOpsStore
    from qrs.data.query.data_operations import DataOperationsQuery

    settings = Settings(tmp_path, tmp_path / "storage")
    store = DataOpsStore(settings)
    for index, source in enumerate(["same", "same", "other"]):
        identity = str(index)
        store.record_run_start(
            identity,
            "feed:demo",
            pipeline_id=None,
            source_id=source,
            trigger="manual",
            target_date=None,
            metadata={
                "scope": {
                    "symbols": ["AAA"],
                    "start": "2026-01-01",
                    "end": "2026-01-02",
                }
            },
        )
        if source == "same":
            store.record_run_failure(
                identity,
                "TEST",
                "price",
                evidence_path="quality/" + identity,
                next_retry_at=None,
            )
        else:
            store.record_run_success(identity, "revision")
    ops = DataOperationsQuery(settings, None)
    assert ops.runs(active_only=False)["total"] == 3
    result = ops.runs(manual_only=True, group_failures=True, state="failed")
    assert result["total"] == 1
    assert {i["evidence_path"] for i in result["items"][0]["members"]} == {
        "quality/0",
        "quality/1",
    }


def test_expiry_and_late_execution(sample):
    """暂停期间晚到成交保留同一身份，过期交易授权仍拒绝。"""
    from qrs.deployment.observation.notification_events import DeploymentEventProducer
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
    from qrs.notifications.policy import lifecycle_suppressed

    now = datetime.now(UTC)
    item = SimpleNamespace(
        deployment_id="demo",
        account_digest="synthetic",
        environment="paper",
        name="demo",
        metadata={},
    )
    producer = object.__new__(DeploymentEventProducer)
    fact = dict(
        kind="fill",
        quantity="1",
        price="9",
        price_currency="USD",
        currency="USD",
        symbol="TEST",
        occurred_at=(now - timedelta(hours=1)).isoformat(),
        entry_id="synthetic",
    )
    args = (item, dict(state="paused"), fact, now.isoformat(), now, sample[2])
    event = producer._event(*args)
    assert not lifecycle_suppressed(event)
    assert event.dedupe_key == producer._event(*args).dedupe_key
    assert event.payload.metadata["sync_delay_minutes"] == 60
    from qrs.deployment.controls.execution_policy import ExecutionPolicy

    session = SimpleNamespace(
        armed=True,
        _confirmed_exit=None,
        registry=Mock(),
        manifest=SimpleNamespace(
            deployment_id="demo",
            execution_policy=ExecutionPolicy(
                allow_order_submission=True, authorization_expires_at=now
            ),
        ),
    )
    with pytest.raises(PermissionError, match="execution_authorization_expired"):
        BrokerDeploymentSession._authorize_order(
            session, SimpleNamespace(reduce_only=False), now
        )


def test_request_limit_and_error_classification(tmp_path, monkeypatch):
    """适配器可收紧请求上限，网址中的日期不能冒充状态码。"""
    from qrs.data.quality.error_classifier import classify_data_error
    from qrs.data.sources.multi.yahoo.daily import request_json

    failure = requests.ConnectionError("20240429")
    send = Mock(side_effect=failure)
    monkeypatch.setattr(requests.Session, "send", send)
    monkeypatch.setattr(ProviderSession, "_take_token", lambda self: None)
    policy = ProviderTransportPolicy(**DEFAULTS["yahoo_finance"], backoff_seconds=0)
    with ProviderSession(
        "yahoo_finance", SimpleNamespace(runtime_root=tmp_path), policy
    ) as session:
        with pytest.raises(requests.ConnectionError):
            request_json(
                session,
                ["https://query1.finance.yahoo.com/chart"],
                {},
                max_attempts=2,
                timeout=1,
            )
    assert send.call_count == 2
    assert classify_data_error(failure).code == "UPSTREAM_DISCONNECTED"
    assert classify_data_error(requests.Timeout("202401")).code == "UPSTREAM_TIMEOUT"
    for status, code in ((403, "HTTP_403"), (429, "RATE_LIMIT"), (503, "HTTP_5XX")):
        response = requests.Response()
        response.status_code = status
        assert (
            classify_data_error(requests.HTTPError(response=response)).code
            == "UPSTREAM_" + code
        )


def test_concurrent_heartbeat(tmp_path, monkeypatch):
    """查询期间写者刚发布的心跳不能被判为未来时间。"""
    from qrs.config import Settings
    from qrs.io import write_json
    from qrs.notifications.query import status

    settings = Settings(tmp_path, tmp_path / "storage")
    clock = Mock(wraps=datetime)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    clock.now.return_value = start
    monkeypatch.setattr(status, "datetime", clock)
    config = SimpleNamespace(
        enabled=True, subscription=Mock(return_value=SimpleNamespace(enabled=True))
    )
    monkeypatch.setattr(status, "load_settings", Mock(return_value=config))
    source = settings.storage_root / "health_probes/producers.json"
    sender = settings.runtime_root / "services/notification-worker.json"
    write_json(
        source,
        dict(
            state="healthy",
            updated_at=start.isoformat(),
            activation_at=start.isoformat(),
        ),
    )
    write_json(
        source.with_name("activation.json"), dict(activation_at=start.isoformat())
    )
    for name in ("service", "data", "platform"):
        write_json(
            source.with_name(name + ".json"),
            dict(state="healthy", updated_at=start.isoformat()),
        )
    later = start + timedelta(seconds=1)
    import os

    from qrs.ops.query import process_identity

    write_json(
        sender,
        dict(
            state="healthy",
            updated_at=later.isoformat(),
            pid=os.getpid(),
            process_instance=process_identity(os.getpid()),
        ),
    )
    read = status.read_json

    def concurrent_read(path):
        """模拟请求读取期间时钟向前推进一秒。"""
        if path == sender:
            clock.now.return_value = later
        return read(path)

    monkeypatch.setattr(status, "read_json", concurrent_read)
    assert status.pipeline_status(settings)["status"] == "healthy"
    write_json(
        sender,
        dict(state="healthy", updated_at=(later + timedelta(seconds=1)).isoformat()),
    )
    assert status.pipeline_status(settings)["sender"]["state"] == "stale"


def test_watch_requires_previous_session(tmp_path, monkeypatch):
    """跨周末存在缺日时，详情只能展示具备真实前收的日期。"""
    import pandas as pd

    from qrs.config import Settings
    from qrs.data.pipelines import display_feeds
    from qrs.data.query.market_watch import MarketWatchQuery, WatchMarket
    from qrs.io import write_json

    query = MarketWatchQuery(Settings(tmp_path, tmp_path / "storage"), WatchMarket.US)
    dates = ["2026-12-09", "2026-12-10", "2026-12-14", "2026-12-15"]
    frame = pd.DataFrame(dict(date=dates, open=2, high=2, low=1, close=1, volume=1))
    manifest = dict(
        symbols=["demo"],
        upstream_source_id="demo",
        partitions=[dict(symbols=["demo"], rows=len(frame))],
    )
    write_json(tmp_path / "manifest.json", manifest)
    monkeypatch.setattr(
        display_feeds, "display_frames", Mock(return_value={"demo": frame})
    )
    source = (tmp_path, manifest, ())
    monkeypatch.setattr(query, "_source", Mock(return_value=source))
    assert query._available(source) == ("2026-12-10", "2026-12-15")
    with pytest.raises(FileNotFoundError):
        query.snapshot("2026-12-14")


def test_shutdown_grace_and_protection():
    """正常收尾保留一分钟，明确失败和保护缺口立即承担账户责任。"""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    issue = dict(code="shutdown_pending", observed_at=start.isoformat())
    assert not hp.account_responsibility(issue, start + timedelta(seconds=59))
    assert hp.account_responsibility(issue, start + timedelta(seconds=60))
    for evidence in (dict(error="TimeoutError"), dict(requires_intervention=True)):
        assert hp.account_responsibility({**issue, "evidence": evidence}, start)
    for code in ("protection_gap", "protection_missing", "risk_halt"):
        assert hp.account_responsibility(dict(code=code), start)
    assert not hp.account_responsibility(dict(code="process_exit"), start)


def test_fill_after_complete_before_failed_shutdown(tmp_path, monkeypatch):
    """成交后的未保护数量不能被旧快照清除，正常发送中的短暂差额不触发停机告警。"""
    import sqlite3
    from contextlib import closing

    from qrs.deployment.controls import controls

    path = tmp_path / "account.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE active_sender(id, deployment, journal)")
        db.execute("INSERT INTO active_sender VALUES(1, 'paper', 'test')")
        db.commit()
    monkeypatch.setattr(controls, "account_database", lambda *_: path)
    records = {}
    journal = SimpleNamespace(latest_event=records.get)
    monkeypatch.setattr(controls, "_active_journal", lambda *_: journal)
    instance = SimpleNamespace(metadata={}, deployment_id="paper")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    gap = dict(symbol="TEST", owned="7", covered="2", confirmed=False)
    full = dict(gap, covered="7", confirmed=True)

    def add(kind, seq, **payload):
        """按事件顺序模拟同一秒内多份日志。"""
        records[kind] = SimpleNamespace(
            sequence=seq, recorded_at=start, payload=payload
        )

    def inspect():
        """只通过巡检入口验证保护责任及可解除项。"""
        _, issues, checked, errors = controls.account_evidence(None, instance, None, {})
        assert not errors
        return {item["code"]: item for item in issues}, checked

    add("vnpy_shutdown", 1, state="running")
    add("deployment_complete", 2, protection=[])
    add("execution_protection", 3, coverage=[gap])
    issues, checked = inspect()
    assert not issues and "protection_gap" not in checked
    add("vnpy_shutdown", 4, state="pending", error="RuntimeError")
    issues, checked = inspect()
    assert set(issues) == {"shutdown_pending", "protection_gap"}
    warning = issues["protection_gap"]
    assert hp.account_responsibility(warning, start)
    assert warning["evidence"]["coverage"] == [gap]
    assert "TEST" in warning["message"] and "7" in warning["message"]
    assert "2" in warning["message"]
    add("deployment_complete", 5, protection=[full])
    issues, checked = inspect()
    assert set(issues) == {"shutdown_pending"} and "protection_gap" not in checked
    add("vnpy_shutdown", 6, state="running")
    assert "protection_gap" not in inspect()[1]
    add("deployment_complete", 7, protection=[full])
    assert "protection_gap" in inspect()[1]
    add("vnpy_shutdown", 8, state="verified")
    assert "shutdown_pending" in inspect()[1]


@pytest.mark.parametrize(
    "action",
    [
        "recover",
        "stop",
        "disable",
        "missing",
        "restart",
        "example",
        "timeout",
        "market",
    ],
)
def test_observation_delivery(tmp_path, monkeypatch, action):
    """真实入箱和领取，核对暂停、连续恢复、未知中断、停止与发送前复查。"""
    from qrs.config import Settings
    from qrs.deployment.observation import observation_duty as duty
    from qrs.io import write_json
    from qrs.notifications import build_worker
    from qrs.notifications.contracts import SendResult

    settings = Settings(tmp_path, tmp_path / "storage")
    directory = settings.config_root / "notifications"
    write_json(directory / "settings.yaml", {"enabled": True})
    write_json(
        directory / "channels.yaml",
        {
            "channels": [
                dict(
                    channel_id="local",
                    adapter="webhook",
                    webhook_env="FAKE_ENDPOINT",
                    minimum_send_interval=0,
                )
            ]
        },
    )
    write_json(
        directory / "routes.yaml",
        {
            "routes": [
                dict(category="health_alert", alert_tier="L2", channel_ids=["local"])
            ]
        },
    )
    monkeypatch.setenv("FAKE_ENDPOINT", "http://localhost/test")
    obs = SimpleNamespace(observation_release="frozen")
    row = {"desired_state": "running"}
    pairs = {} if action == "example" else {"watch": (obs, row)}
    monkeypatch.setattr(duty, "duties", lambda *_: pairs)
    worker = build_worker(settings)
    worker.still_expected = lambda event: duty.still_expected(settings, event)
    channel = Mock()
    channel.send.return_value = SendResult(state="sent", external_message_id="fixed")
    worker.adapters = {"local": channel}
    instance = SimpleNamespace(
        deployment_id="demo", name="fixture", environment="paper", metadata={}
    )
    probe = hp.HealthProbe(settings, query=Mock())
    control = {"state": "paused"}
    probe.registry = SimpleNamespace(get=lambda _: instance, control=lambda _: control)
    probe._service_issues = lambda _: []
    start = datetime.now(UTC)

    def tick(elapsed, state="failed", generation="one"):
        """使用合成时钟，事故边沿和数据库由正式逻辑处理。"""
        duty_row = dict(
            service="watch", state=state, release="frozen", started_at=generation
        )
        issues = (
            []
            if state == "verified" or state == "stopped"
            else [dict(source="observation", code="watch", message="观察中断")]
        )
        if action == "example":
            issues = [dict(source="ops", code="process_exit", message="示例结束")]
        probe.query.status.return_value = dict(
            health=dict(active_issues=issues),
            execution_gate=dict(state="blocked"),
            observers={"watch": duty_row} if pairs else {},
        )
        worker.clock = lambda: start + timedelta(seconds=elapsed + 5)
        return probe.tick("demo", start + timedelta(seconds=elapsed))

    if action == "market":
        control.update(state="active", revision=2)
        write_json(settings.storage_root / "deployments/demo/control.json", control)
        for second in (0, 61, 62, 90, 209, 210, 211):
            now = start + timedelta(seconds=second)
            write_json(
                settings.storage_root / "health_probes/producer-demo.json",
                dict(updated_at=now.isoformat(), state="healthy"),
            )
            bad = second < 90
            faults = (
                [
                    dict(
                        source="market",
                        code="market_quotes",
                        message="缺价",
                        affected=["A"],
                    )
                ]
                if bad
                else []
            )
            market = dict(
                release="r",
                connection="old" if bad else "new",
                active=True,
                ok=not bad,
                valid=[] if bad else ["A"],
                covered=[],
            )
            probe.query.status.return_value = dict(
                health=dict(active_issues=faults, market=market),
                execution_gate=dict(state="blocked"),
            )
            probe.tick("demo", now)
            worker.clock = lambda at=now: at + timedelta(seconds=1)
            assert len(worker.tick()) == int(second in (61, 210))
        assert [
            call.args[0].payload.metadata["subtype"]
            for call in channel.send.call_args_list
        ] == ["open", "recovery"]
        return
    tick(0)
    tick(61)
    tick(62)
    worker.store.cancel_deployment("demo")
    if action == "example":
        assert worker.tick() == []
        return
    if action == "timeout":
        channel.send.side_effect = TimeoutError("network")
        assert worker.tick()[0]["result"] == "unknown_timeout"
        tick(600)
        assert worker.tick() == []
        channel.send.assert_called_once()
        with worker.store.connect(readonly=True) as db:
            assert db.execute("SELECT state FROM deliveries").fetchone()[0] == "unknown"
        return
    if action == "stop":
        row["desired_state"] = "stopped"
        tick(65, "stopped")
        assert worker.tick()[0]["result"] == "observation_stopped"
    elif action == "disable":
        write_json(
            directory / "settings.yaml",
            {"enabled": True, "defaults": {"runtime": False}},
        )
        assert worker.tick()[0]["result"] == "subscription_disabled"
    else:
        assert worker.tick()[0]["result"] == "sent"
        assert worker.tick() == []
        tick(70, "verified")
        if action == "missing":
            tick(188, "unknown")
        generation = "two" if action == "restart" else "one"
        tick(189, "verified", generation)
        assert worker.tick() == []
        tick(191, "verified", generation)
        if action in {"restart", "missing"}:
            assert worker.tick() == []
            tick(310, "verified", generation)
        assert worker.tick()[0]["result"] == "sent"
        assert [a.args[0].title for a in channel.send.call_args_list] == [
            "账户观察中断",
            "账户观察已恢复",
        ]
        assert all(a.args[0].alert_tier == "L2" for a in channel.send.call_args_list)
        return
    assert not channel.send.called


def test_observation_service_evidence(monkeypatch):
    """进程成功退出、漏行、启动宽限和冻结身份分别判定。"""
    from qrs.deployment.observation import observation_duty as duty

    now = datetime.now(UTC)
    stamp = now.isoformat()
    spec = SimpleNamespace(
        observation_release="frozen",
        healthcheck=SimpleNamespace(startup_seconds=60, max_age_seconds=30),
    )
    instance = SimpleNamespace(deployment_id="demo")
    row = dict(
        desired_state="running",
        actual_state="stopped",
        started_at=stamp,
        last_health_ok_at=stamp,
        last_exit_code=0,
        last_error_summary=None,
    )
    pairs = {"a": (spec, row), "b": (spec, None)}
    monkeypatch.setattr(duty, "duties", lambda *_: pairs)
    monkeypatch.setattr(duty, "frozen_observer", Mock(return_value="ok"))
    data = Mock(return_value=None)
    monkeypatch.setattr(duty, "snapshot", data)

    def state():
        """对照同一时刻下独立服务的事实。"""
        checks = duty.observations(None, instance, now)
        assert checks["b"]["state"] == "unknown"
        return checks["a"]["state"]

    assert state() == "failed"
    row["actual_state"] = "running"
    assert state() == "pending"
    row["started_at"] = (now - timedelta(seconds=61)).isoformat()
    assert state() == "stale"
    data.return_value = stamp
    assert state() == "verified"
    # 查冻结摘要时观察进程可能刚好发布新快照，现场时钟应在读完证据后取样。
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr(duty, "datetime", clock)

    def publish_during_read(*args, **kwargs):
        """让真实时钟前进一秒，同时保留显式传入的历史查询时刻。"""
        clock.now.return_value = now + timedelta(seconds=1)
        return clock.now.return_value.isoformat()

    data.side_effect = publish_during_read
    assert duty.observations(None, instance)["a"]["state"] == "verified"
    assert state() == "stale"
    data.side_effect = None
    data.return_value = (now + timedelta(seconds=2)).isoformat()
    assert duty.observations(None, instance)["a"]["state"] == "stale"
    duty.frozen_observer.side_effect = ValueError("冲突")
    assert state() == "unknown"
    row["desired_state"] = "stopped"
    assert state() == "stopped"


def test_selective_supervision(tmp_path, monkeypatch):
    """先校验整批服务名，再按清单顺序接管，未选服务不进入启动和退出流程。"""
    import typer
    from typer.testing import CliRunner

    from qrs.cli import ops

    specs = [SimpleNamespace(service_id=k) for k in ("data", "sender", "web")]
    database = tmp_path / "ops.db"
    monkeypatch.setattr(ops, "load_config", lambda _: (specs, database, tmp_path))
    supervisor = Mock(spec=ops.Supervisor)
    create = Mock(return_value=supervisor)
    monkeypatch.setattr(ops, "Supervisor", create)
    app = typer.Typer()
    ops.register_commands(app)
    args = ["ops", "supervise", "--config", str(tmp_path / "services.yaml")]
    runner = CliRunner()
    result = runner.invoke(app, [*args, "--only", "data", "--only", "absent"])
    assert result.exit_code == 2 and "absent" in result.output
    create.assert_not_called()
    result = runner.invoke(app, [*args, "--only", "web", "--only", "data"])
    assert result.exit_code == 0, result.output
    create.assert_called_once_with([specs[0], specs[2]], database, tmp_path)
    supervisor.run.assert_awaited_once_with(False)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    create.assert_called_with(specs, database, tmp_path)


@pytest.mark.parametrize(
    "declared,expected", [(True, "crashed_locked"), (False, "stopped")]
)
def test_persistent_zero_exit(tmp_path, declared, expected):
    """运行安排相同，正常退出的持续观察须锁定，一次性任务保持停止。"""
    import asyncio
    import sys

    from qrs.ops.contracts import ServiceRuntimeRow, ServiceSpec
    from qrs.ops.supervisor import Supervisor

    command = [sys.executable, "-c", "pass"]
    spec = ServiceSpec(
        service_id="watch",
        deployment_id="example",
        observation_release="example-watch" if declared else None,
        tier="trading_stateful",
        command=command,
        cwd=str(tmp_path),
        restart_policy={"mode": "never_auto_restart_armed", "disarm_command": command},
    )
    supervisor = Supervisor([spec], tmp_path / "ops.db", tmp_path)
    supervisor.rows["watch"] = ServiceRuntimeRow(
        "watch", "trading_stateful", desired_state="running"
    )
    asyncio.run(supervisor.watch(spec))
    row = supervisor.store.read(tmp_path / "ops.db")[0]
    assert (row["desired_state"], row["actual_state"], row["last_exit_code"]) == (
        "running",
        expected,
        0,
    )


def test_preopen_observation_instrument_batch(tmp_path):
    """只读核验中断前不发布部分证券，下一完整批次抵达后不重复请求。"""
    from qrs.config import Settings
    from qrs.deployment.observation.observation_duty import verify_instruments
    from qrs.io import read_json, write_json

    settings = Settings(tmp_path, tmp_path / "storage")
    write_json(
        settings.config_root / "deployments/sample.yaml",
        dict(calendar="XNYS", entry_minutes=60, instrument_check_minutes_before=120),
    )
    session = Mock(settings=settings)
    session.manifest = SimpleNamespace(
        deployment_id="sample",
        symbols=tuple("ABCDEFGHI"),
        release_id="watch",
        environment="paper",
        account_digest="a" * 20,
    )
    session._instrument_batch = None
    session.clock.now.return_value = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)
    session.registry.directory.return_value = tmp_path

    def instrument(symbol):
        """每次直接返回请求的标的。"""
        result = Mock()
        result.model_dump.return_value = {"symbol": symbol}
        return result

    session.broker.verify_observation_instrument.side_effect = instrument
    target = tmp_path / "readiness/2026-12-15/instruments-watch.json"
    verify_instruments(session, lambda: 0)
    assert not target.exists()
    verify_instruments(session, lambda: 0)
    verify_instruments(session, lambda: 0)
    assert (
        len(read_json(target)["verified"])
        == session.broker.verify_observation_instrument.call_count
        == 9
    )
    assert read_json(target)["order_submission"] is False


def test_observation_control_scope(tmp_path):
    """控制口不能把独立观察用途附加给范围外或无停单钩子的服务。"""
    from qrs.cli.ops import control_specs

    item = dict(
        service_id="watch",
        tier="trading_stateful",
        deployment_id="sample",
        restart_policy=dict(mode="never_auto_restart_armed", disarm_command=["stop"]),
        command=["run"],
        cwd=str(tmp_path),
    )
    request = dict(specs=[item], observation_releases={"watch": "release"})
    assert control_specs(request)["watch"].observation_release == "release"
    with pytest.raises(ValueError):
        control_specs(request | dict(specs=[]))
    with pytest.raises(ValueError):
        control_specs(request | dict(specs=[item | dict(deployment_id=None)]))


def test_completed_focus_precedes_recent_limit(tmp_path, monkeypatch):
    """八条未完成实验不挤掉更早的已完成结果，旧版无图目录保持可读。"""
    import json

    from qrs.api.queries import overview_query
    from qrs.config import Settings
    from qrs.experiment.definition.index import EXPERIMENT_LIST_VERSION, Registry
    from qrs.experiment.query.research_preview import sample_path

    query = overview_query.OverviewQuery()
    query.settings = Settings(tmp_path, tmp_path / "storage")
    query.settings.ensure_directories()
    query.registry = Registry(query.settings)
    query._strategy_summaries = Mock(return_value=[])
    monkeypatch.setattr(overview_query, "list_factors", lambda _: [])
    with query.registry._connect() as db:
        for n in range(13):
            key = f"run{n:02}"
            mode = "research" if n == 0 else "backtest"
            status = "completed" if n < 5 else "failed" if n == 5 else "running"
            item = dict(
                experiment_id=key,
                strategy_id=None,
                name=key,
                created_at="2024-01-01",
                mode=mode,
                status=status,
                selected_engine="research",
                strategy_name=key,
                hypothesis="test",
            )
            db.execute(
                "INSERT INTO experiments(experiment_id,name,created_at,path,mode,"
                "status,list_json,list_version) VALUES (?,?,?,?,?,?,?,?)",
                (
                    key,
                    key,
                    item["created_at"],
                    "missing",
                    mode,
                    status,
                    json.dumps(item),
                    EXPERIMENT_LIST_VERSION,
                ),
            )
    _, _, _, focus, recent, counts, _ = query._read_index([], ((),), 8)
    assert counts["completed"] == 4
    assert [r["name"] for r in focus["backtest"]] == ["run04", "run03"]
    assert focus["research"][0]["trend"] == []
    assert {r["status"] for r in recent} == {"failed", "running"}
    rows = [{"date": i, "value": i} for i in range(100)]
    rows[9]["value"] = 999
    rows[60]["value"] = None
    points = sample_path(rows, "value")
    assert len(points) <= 24 and points[0] == ("0", 0) and points[-1] == ("99", 99)
    assert ("9", 999) in points and ("60", None) in points


def test_continuous_failure_is_one_alert_and_partial_repair_is_stable():
    """重复失败、相邻交易日和局部补齐使用同一个末日事件。"""
    from qrs.api.queries.alerts import identify
    from qrs.api.queries.overview_query import _data_alerts
    from qrs.data.query.data_operations import _retry

    now = datetime(2026, 12, 20, tzinfo=UTC)
    days = ["2026-12-17", "2026-12-18"]
    later = "2026-12-21T07:30:00+00:00"
    window = dict(target_date=days[1], next_run_at=later)
    rows = [
        dict(
            source_id="example",
            target_date=day,
            first_at=day + "T07:40:00Z",
            error_code="UPSTREAM_DISCONNECTED",
            error_summary="连接失败",
            attempts=6,
            next_retry_at=later,
        )
        for day in days
    ]
    for row in rows:
        row["next_retry_at"] = _retry(row, days[-1], window, now, True)
        assert row["next_retry_at"] is None
    job = dict(
        kind="maintenance",
        enabled=True,
        pipeline_id="cn",
        job_id="test",
        label="看盘",
        dataset_id="sample",
        next_run_at=later,
        failures=rows,
    )
    session = dict(
        target_session=days[1],
        last_published_session="2026-12-16",
        source_id="example",
        dataset_id="sample",
        lagging=True,
        covered_dates=[],
        missing_dates=days,
        previous_dates={days[1]: days[0]},
    )

    def alerts():
        """运行实际归组及事件标识函数。"""
        result = _data_alerts([job], {"cn": session})
        for item in result:
            identify(item)
        return result

    (first,) = alerts()
    assert first["detail"].count("失败 6 次") == 2 and "下次重试" not in first["detail"]
    assert all(day in first["title"] for day in days)
    rows[-1]["attempts"] = 7
    rows[-1]["error_summary"] = "新文案"
    assert alerts()[0]["occurrence"] == first["occurrence"]
    rows[0]["error_code"] = "OTHER"
    assert len(alerts()) == 2
    job["failures"] = rows[1:]
    session.update(missing_dates=days[1:], covered_dates=days[:1])
    (second,) = alerts()
    assert (
        days[0] not in second["title"] and first["occurrence"] == second["occurrence"]
    )
    job["failures"] = []
    session.update(lagging=False, missing_dates=[], covered_dates=days)
    assert not alerts()


def test_observer_process_cannot_claim_another_snapshot(tmp_path, monkeypatch):
    """保留同发布完整时间。旧进程、无进程标记和本进程分别判断。"""
    import json
    import sqlite3

    from qrs.deployment.observation import observation_duty as duty

    now = datetime.now(UTC)
    path = tmp_path / "ledger.sqlite3"
    instance = SimpleNamespace(deployment_id="demo")
    spec = SimpleNamespace(
        observation_release="sample",
        healthcheck=SimpleNamespace(startup_seconds=60, max_age_seconds=30),
    )
    row = dict(
        pid=42,
        desired_state="running",
        actual_state="running",
        started_at=(now - timedelta(seconds=90)).isoformat(),
        last_health_ok_at=now.isoformat(),
    )
    monkeypatch.setattr(duty, "account_database", lambda *_: path)
    monkeypatch.setattr(duty, "duties", lambda *_: {"watch": (spec, row)})
    monkeypatch.setattr(duty, "frozen_observer", lambda *_: "verified")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE broker_observations (at TEXT,body TEXT)")
        for pid, age, expected in [
            (41, 95, "stale"),
            (None, 5, "unknown"),
            (41, 2, "unknown"),
            (42, 1, "verified"),
        ]:
            at = (now - timedelta(seconds=age)).isoformat()
            body = dict(
                release_id="sample",
                observer_pid=pid,
                positions_complete=True,
                open_orders=[],
                positions=[],
                account=dict(observed_at=at),
            )
            db.execute(
                "INSERT INTO broker_observations VALUES (?,?)", (at, json.dumps(body))
            )
            db.commit()
            item = duty.observations(None, instance, now)["watch"]
            assert item["state"] == expected
            assert (item["at"] or item["last_complete_at"]) == at
            assert bool(item["at"]) == (pid == 42)


def test_future_heartbeat_and_service_identity(tmp_path):
    """错误心跳、旧进程、父进程和启动配置改变都不能被投影为正在服务。"""
    import os
    import sqlite3
    import subprocess
    import sys
    from datetime import UTC, datetime, timedelta

    import pytest

    from qrs.ops.contracts import ServiceSpec
    from qrs.ops.query import launch_digest, process_identity, service_rows
    from qrs.ops.supervisor import probe

    db = tmp_path / "heartbeat.db"
    base = dict(
        service_id="probe",
        tier="infra",
        command=[sys.executable, "-c", "import time;time.sleep(20)"],
        cwd=str(tmp_path),
    )
    with pytest.raises(ValueError, match="日志"):
        ServiceSpec(**base, log_rotation={"bytes": 50})
    spec = ServiceSpec(
        **base,
        healthcheck={
            "type": "heartbeat",
            "target": str(db),
            "query": "SELECT at FROM health",
        },
    )
    now = datetime.now(UTC)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE health(at TEXT)")
        conn.execute(
            "INSERT INTO health VALUES (?)",
            ((now + timedelta(minutes=60)).isoformat(),),
        )
    with pytest.raises(RuntimeError, match="未来"):
        probe(spec)
    row = dict(service_id="probe", actual_state="running", pid=os.getpid())

    def current(**values):
        """复用正式查询逻辑，只改变被测证据。"""
        return service_rows([dict(row, **values)], {"probe": spec}, now=now)[0][
            "actual_state"
        ]

    assert current() == "unverified"
    with subprocess.Popen(spec.command) as child:
        try:
            row.update(
                pid=child.pid,
                supervisor_pid=os.getpid(),
                supervisor_instance=process_identity(os.getpid()),
                process_instance=process_identity(child.pid),
                launch_digest=launch_digest(spec),
                last_health_ok_at=now.isoformat(),
                probe_interval="5",
            )
            assert current() == "running"
            for field in (
                "supervisor_instance",
                "process_instance",
                "launch_digest",
                "last_health_ok_at",
            ):
                assert current(**{field: "changed"}) == "unverified"
        finally:
            child.terminate()
    assert current() == "unverified"


def test_service_projection_needs_current_listener(tmp_path):
    """模拟主进程仍活着，网页已经不再监听，旧的健康记录不能通过查询。"""
    import os
    import socket
    import subprocess
    import sys
    from datetime import UTC, datetime

    from qrs.ops.contracts import ServiceSpec
    from qrs.ops.query import launch_digest, process_identity, service_rows

    script = """
import socket,sys
with socket.socket() as server:
    server.bind(("127.0.0.1",0))
    print(server.getsockname()[1],flush=True)
    input()
    server.listen()
    print("ready",flush=True)
    input()
print("closed",flush=True)
input()
"""
    args = [sys.executable, "-c", script]
    with (
        socket.socket() as listener,
        subprocess.Popen(
            args, cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as child,
    ):
        try:
            port = int(child.stdout.readline())
            spec = ServiceSpec(
                service_id="web",
                tier="infra",
                cwd=str(tmp_path),
                command=args,
                healthcheck=dict(type="http", target=f"http://127.0.0.1:{port}"),
            )
            row = dict(
                service_id="web",
                actual_state="running",
                pid=child.pid,
                supervisor_pid=os.getpid(),
                supervisor_instance=process_identity(os.getpid()),
                process_instance=process_identity(child.pid),
                launch_digest=launch_digest(spec),
                probe_interval="5",
                last_health_ok_at=datetime.now(UTC).isoformat(),
            )
            assert service_rows([row], {}) == []
            assert service_rows([row], {"web": None})[0]["actual_state"] == "unverified"
            assert service_rows([row], {"web": spec})[0]["actual_state"] == "unverified"
            print("open", file=child.stdin, flush=True)
            assert child.stdout.readline().strip() == "ready"
            assert service_rows([row], {"web": spec})[0]["actual_state"] == "running"
            print("close", file=child.stdin, flush=True)
            assert child.stdout.readline().strip() == "closed"
            assert service_rows([row], {"web": spec})[0]["actual_state"] == "unverified"
            listener.bind(("127.0.0.1", port))
            listener.listen()
            assert service_rows([row], {"web": spec})[0]["actual_state"] == "unverified"
        finally:
            child.terminate()


@pytest.fixture
def market_probe(tmp_path, monkeypatch):
    """用真实事故文件核对行情代次，只替换外部来源与投递。"""
    config = SimpleNamespace(
        enabled=True,
        display_timezone="Asia/Shanghai",
        subscription=lambda *a, **k: SimpleNamespace(enabled=True),
        link=lambda path: "https://example.org/" + path,
    )
    send = Mock()
    monkeypatch.setattr(hp, "emit_notification", send)
    monkeypatch.setattr(hp, "load_settings", lambda _: config)
    probe = hp.HealthProbe(
        SimpleNamespace(storage_root=tmp_path, config_root=tmp_path), query=Mock()
    )
    instance = SimpleNamespace(
        deployment_id="demo", environment="paper", name="demo", metadata={}
    )
    probe.registry = SimpleNamespace(
        get=lambda _: instance, control=lambda _: dict(state="active")
    )
    probe._service_issues = lambda _: []
    start = datetime(2026, 1, 2, 15, tzinfo=UTC)

    def check(
        second,
        connection="one",
        release="r1",
        *,
        fault=False,
        code="market_quotes",
        active=True,
        covered=True,
        readable=True,
        recent=True,
        session="day",
        lifecycle="active",
        account="paper_a",
    ):
        """每轮明确给出当前交易时段、实际覆盖及检查结果。"""
        instance.account_digest = account
        probe.registry.control = lambda _: dict(state=lifecycle)
        now = start + timedelta(seconds=second)
        hp.atomic_json(
            probe.root / "producer-demo.json",
            dict(updated_at=now.isoformat(), state="healthy"),
        )
        market = dict(
            active=active,
            ok=not fault,
            recent=recent,
            connection=connection,
            release=release,
            session_open=session,
            valid=["A"] if covered else ["B"],
            covered=["A"] if covered else [],
        )
        issues = (
            [
                dict(
                    source="market",
                    code=code,
                    message="报价不足",
                    affected=["A"],
                    observed_at=now.isoformat(),
                    severity="warning",
                )
            ]
            if fault
            else []
        )
        probe.query.status.return_value = dict(
            health=dict(
                market=market, active_issues=issues, observation_readable=readable
            ),
            execution_gate=dict(state="blocked"),
        )
        result = probe.tick("demo", now)
        return result["families"][f"market:{code}:L2"]

    return check, send, probe.root / "market_history" / "demo"


@pytest.mark.parametrize(
    ("connection", "release"),
    [("one", "r1"), ("two", "r1"), ("two", "r2"), ("one", "r2")],
)
def test_market_recovery_uses_one_continuous_scope(market_probe, connection, release):
    """新会话能独立恢复，旧警报原件留存且不能代表缺口已经回补。"""
    tick, send, archive = market_probe
    tick(0, fault=True)
    assert tick(60, fault=True)["state"] == "open"
    assert tick(90, active=False)["verification_interrupted"]
    assert tick(120, connection, release)["state"] == "recovering"
    assert tick(239, connection, release)["state"] == "recovering"
    value = tick(240, connection, release)
    assert value["state"] == "healthy"
    assert tick(360, connection, release)["state"] == "healthy"
    assert [
        call.args[0].payload.metadata["subtype"] for call in send.call_args_list
    ] == ["open", "recovery"]
    if (connection, release) == ("one", "r1"):
        assert not archive.exists()
    else:
        record = hp.read_json(archive / (value["previous_market_record"] + ".json"))
        assert record["previous"]["connection"] == "one"
        assert record["previous"]["issues"][0]["affected"] == ["A"]
        assert not record["historical_gap_resolved"]
        assert "历史" in send.call_args.args[0].payload.summary


@pytest.mark.parametrize(
    "gap",
    [dict(active=False), dict(covered=False), dict(readable=False), dict(recent=False)],
)
@pytest.mark.parametrize("code", ["market_minutes", "market_quotes"])
def test_market_recovery_cannot_bridge_a_gap_or_rotation(market_probe, gap, code):
    """中断、再次换代、退订与休市都打断本轮计时。"""
    tick, send, _ = market_probe
    tick(0, code=code, fault=True)
    tick(60, code=code, fault=True)
    tick(90, "two", code=code)
    assert tick(210, "two", code=code, **gap)["state"] == "open"
    assert tick(211, "two", code=code)["state"] == "recovering"
    assert tick(331, "three", code=code)["state"] == "recovering"
    assert tick(390, "three", code=code, session="next")["state"] == "recovering"
    assert tick(509, "three", code=code, session="next")["state"] == "recovering"
    assert send.call_count == 1
    assert tick(510, "three", code=code, session="next")["state"] == "healthy"
    assert send.call_count == 2


def test_new_market_fault_has_own_confirmation(market_probe):
    """新会话再次缺价时独立确认，旧故障不计为震荡。"""
    tick, send, _ = market_probe
    tick(0, fault=True)
    tick(60, fault=True)
    tick(90, "two")
    assert tick(100, "two", fault=True)["state"] == "suspecting"
    assert tick(159, "two", fault=True)["state"] == "suspecting"
    assert tick(160, "two", fault=True)["incident_seq"] == 2
    assert [
        call.args[0].payload.metadata["subtype"] for call in send.call_args_list
    ] == ["open", "open"]


def test_market_suspect_cannot_emit_unpaired_recovery(market_probe):
    """未确认的旧异常同样等待新会话稳定，不能孤立发出恢复通知。"""
    tick, send, _ = market_probe
    tick(0, fault=True)
    assert tick(12, "two")["state"] == "recovering"
    assert tick(132, "two")["state"] == "healthy"
    send.assert_not_called()


@pytest.mark.parametrize("switch", [dict(lifecycle="ended"), dict(account="paper_b")])
def test_market_responsibility_ends_without_false_recovery(market_probe, switch):
    """责任结束或换户只归档，普通停盘和暂停不能作为恢复证据。"""
    check, send, archive = market_probe
    check(0, fault=True)
    check(60, fault=True)
    assert check(120, active=False, lifecycle="paused")["state"] == "open"
    current = check(240, **switch)
    assert current["state"] == "healthy"
    assert (archive / (current["previous_market_record"] + ".json")).exists()
    assert send.call_count == 1


def test_sender_exit_rebuild_and_overdue_are_one_platform_alert(tmp_path, monkeypatch):
    """重建时缺登记、旧进程残影和积压不重复生成告警，查询不领取旧通知。"""
    import os
    import sqlite3

    from qrs.config import Settings
    from qrs.io import write_json
    from qrs.notifications.query import status
    from qrs.notifications.store import NotificationStore
    from qrs.ops import query

    s = Settings(tmp_path, tmp_path / "storage")
    config = SimpleNamespace(
        enabled=True, subscription=lambda *a, **k: SimpleNamespace(enabled=True)
    )
    monkeypatch.setattr(status, "load_settings", lambda _: config)
    specs = {"notification_sender": None}
    missing = query.service_rows([], specs)
    assert missing[0]["actual_state"] == "unverified"
    monkeypatch.setattr(query, "ops_status", lambda _: missing)
    now = datetime.now(UTC)
    path = s.runtime_root / "services/notification-worker.json"
    write_json(
        path,
        dict(
            state="healthy",
            pid=os.getpid(),
            process_instance="obsolete",
            updated_at=now.isoformat(),
        ),
    )
    assert status.pipeline_status(s)["sender"]["state"] == "unverified"
    assert {a["source"] for a in query.ops_alerts(s)} == {
        "ops:notification_sender",
        "notifications:activation",
        "notifications:producers",
        "notifications:data",
        "notifications:platform",
        "notifications:service",
    }
    for name in ("service", "data", "platform"):
        write_json(
            s.storage_root / f"health_probes/{name}.json",
            dict(state="healthy", updated_at=now.isoformat()),
        )
    monkeypatch.setattr(query, "ops_status", lambda _: [])
    write_json(
        path,
        dict(
            state="healthy",
            pid=os.getpid(),
            process_instance=query.process_identity(os.getpid()),
            updated_at=now.isoformat(),
        ),
    )
    assert query.ops_alerts(s)[0]["source"] == "notifications:producers"
    write_json(
        s.storage_root / "health_probes/producers.json",
        dict(
            state="healthy", updated_at=now.isoformat(), activation_at=now.isoformat()
        ),
    )
    write_json(
        s.storage_root / "health_probes/activation.json",
        dict(activation_at=now.isoformat()),
    )
    assert query.ops_alerts(s) == []
    db_path = s.storage_root / "notifications.db"
    NotificationStore(db_path)
    with sqlite3.connect(db_path) as db:
        for state in ("sending", "pending", "unknown"):
            db.execute(
                "INSERT INTO events VALUES(?,NULL,"
                "'paper','order','info','t',?,'{}',?,?)",
                (
                    state,
                    state,
                    now.isoformat(),
                    (now - timedelta(seconds=1)).isoformat(),
                ),
            )
            db.execute(
                "INSERT INTO deliveries(delivery_id,event_id,channel_id,"
                "dedupe_key,state,updated_at) VALUES(?,?,'demo',?,?,?)",
                (state, state, state, state, now.isoformat()),
            )
        db.commit()
        (alert,) = query.ops_alerts(s)
        assert alert["code"] == "sender_unhealthy" and "2 条" in alert["detail"]
        assert sorted(x[0] for x in db.execute("SELECT state FROM deliveries")) == [
            "pending",
            "sending",
            "unknown",
        ]


def test_duplicate_sender_cannot_claim(tmp_path, monkeypatch):
    """同一个工作区只容许一个真实发送入口，第二次启动不能打开渠道。"""
    from typer.testing import CliRunner

    from qrs.cli.app import app
    from qrs.storage.locking import ResourceBusy, exclusive_lock

    monkeypatch.setenv("QRS_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "store"))
    start = Mock(side_effect=AssertionError("duplicate worker started"))
    monkeypatch.setattr("qrs.cli.notification_events.build_worker", start)
    with exclusive_lock(tmp_path / "services/notification-worker.lock"):
        result = CliRunner().invoke(app, ["notifications", "serve", "--once"])
    assert isinstance(result.exception, ResourceBusy)
    start.assert_not_called()
    monkeypatch.setenv("QRS_RUNTIME_ROOT", str(tmp_path / "new"))
    with exclusive_lock(tmp_path / "store/notification-worker.lock"):
        result = CliRunner().invoke(app, ["notifications", "serve", "--once"])
    assert isinstance(result.exception, ResourceBusy)
    start.assert_not_called()
