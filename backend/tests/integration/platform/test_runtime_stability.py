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
    send = Mock()
    monkeypatch.setattr(worker, "emit_notification", send)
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
        return worker.execute_pipeline(settings, identity)

    old, new = "2026-12-11", "2026-12-14"
    assert run("first", old) == 1 and send.call_count == 1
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
    assert send.call_count == 2 and store.run("first")["state"] == "failed"
    frames["b"].loc[1, "provider_used"] = "eastmoney"
    assert run("third", new) == run("fourth", new) == 0
    assert store.run("first")["state"] == "superseded"
    assert [c.args[0].payload.metadata["subtype"] for c in send.call_args_list] == [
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
    first, second = out["alerts"]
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
    session = SimpleNamespace(
        armed=True,
        registry=Mock(),
        manifest=SimpleNamespace(
            deployment_id="demo",
            execution_policy=SimpleNamespace(authorization_expires_at=now),
        ),
    )
    with pytest.raises(PermissionError, match="execution_authorization_expired"):
        BrokerDeploymentSession._authorize_order(
            session, SimpleNamespace(reduce_only=False), now
        )


def test_request_limit_and_error_classification(tmp_path, monkeypatch):
    """适配器可收紧请求上限，网址中的日期不能冒充状态码。"""
    from qrs.data.quality.error_classifier import classify_data_error
    from qrs.data.sources.yahoo.daily import request_json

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
    write_json(source, dict(state="healthy", updated_at=start.isoformat()))
    later = start + timedelta(seconds=1)
    write_json(sender, dict(state="healthy", updated_at=later.isoformat()))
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
    manifest = dict(symbols=["demo"], upstream_source_id="demo")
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


@pytest.mark.parametrize(
    "action", ["recover", "stop", "disable", "missing", "restart", "example"]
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

    tick(0)
    tick(61)
    tick(62)
    worker.store.cancel_deployment("demo")
    if action == "example":
        assert worker.tick() == []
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
    from qrs.api.queries.overview_query import _data_alerts, _identify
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
            _identify(item)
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
