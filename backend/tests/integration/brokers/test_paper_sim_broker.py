"""逐项核对模拟成交金额、委托状态、进程重启和权威流水恒等式。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import yaml
from fastapi.testclient import TestClient
from support.broker_fixtures import registered_manifest, symbol_spec
from typer.testing import CliRunner

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerOrderRequest, BrokerQuote
from qrs.deployment.controls.account_owner import change_owner, recipient_id
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession


def test_paper_full_lifecycle_and_recovery(tmp_path):
    """部分市价成交、限价保护、手续费滑点和重启状态逐项核对。"""
    parameters = dict(
        database=tmp_path / "paper.db",
        symbols={"TEST": symbol_spec()},
        initial_cash="1000",
        commission_bps="10",
        slippage_bps="10",
    )
    broker = PaperSimBroker(**parameters)
    broker.connect()
    now = datetime.now(UTC)
    broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=now, available_volume=2)
    )
    request = BrokerOrderRequest(
        client_order_id="buy-1",
        symbol="TEST",
        side="buy",
        quantity=3,
        order_type="market",
    )
    order = broker.submit_order(request)
    assert order.state == "partially_filled" and order.filled_quantity == 2
    assert order.average_price == Decimal("100.1")
    assert broker.account_snapshot().cash == Decimal("799.5998")
    assert broker.submit_order(request) == order
    broker.disconnect()
    broker = PaperSimBroker(**parameters)
    broker.connect()
    assert broker.open_orders()[0] == order
    broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=now, available_volume=2)
    )
    assert broker.positions()[0].quantity == 2
    broker.process_quote(
        BrokerQuote(
            symbol="TEST",
            bid=99,
            ask=100,
            observed_at=now + timedelta(seconds=1),
            available_volume=1,
        )
    )
    assert broker.open_orders() == []
    assert broker.positions()[0].quantity == 3
    assert broker.account_snapshot().cash == Decimal("699.3997")
    assert broker.account_snapshot().equity == Decimal("996.3997")
    limit = BrokerOrderRequest(
        client_order_id="sell-1",
        symbol="TEST",
        side="sell",
        quantity=1,
        order_type="limit",
        limit_price="110",
    )
    assert broker.submit_order(limit).state == "open"
    broker.process_quote(
        BrokerQuote(
            symbol="TEST", bid=111, ask=112, observed_at=now + timedelta(seconds=2)
        )
    )
    assert broker.positions()[0].quantity == 2
    assert broker.account_snapshot().cash == Decimal("810.177811")
    entries = broker.fetch_statement_entries(now, now + timedelta(seconds=3))
    assert len(entries) == 3
    assert sum(r.cash_amount for r in entries) + 1000 == broker.account_snapshot().cash
    assert sum(r.quantity for r in entries) == 2
    assert entries[-1].price == Decimal("110.889")
    broker.save_daily_snapshot()
    with sqlite3.connect(parameters["database"]) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM paper_fills").fetchone()[0] == 3
        assert (
            db.execute("SELECT count(*) FROM paper_daily_snapshots").fetchone()[0] == 1
        )
    with pytest.raises(ValueError, match="配置不符"):
        PaperSimBroker(**{**parameters, "initial_cash": "999"})


def test_paper_cancel_insufficient_funds_and_identity(tmp_path):
    """撤单保留历史；不可成交和身份冲突不改变现金。"""
    broker = PaperSimBroker(
        tmp_path / "paper.db", {"TEST": symbol_spec()}, initial_cash="100"
    )
    broker.connect()
    broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=datetime.now(UTC))
    )
    order = BrokerOrderRequest(
        client_order_id="limit",
        symbol="TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=90,
    )
    result = broker.submit_order(order)
    broker.cancel_order(result.order_id)
    assert broker.open_orders() == []
    with pytest.raises(ValueError, match="内容不符"):
        broker.submit_order(order.model_copy(update={"limit_price": Decimal(80)}))
    assert (
        broker.submit_order(
            BrokerOrderRequest(
                client_order_id="short",
                symbol="TEST",
                side="sell",
                quantity=1,
                order_type="market",
            )
        ).state
        == "rejected"
    )
    assert broker.account_snapshot().cash == 100


def test_zero_account_deployment_session_restart_and_halt(tmp_path):
    """正式部署登记、通用风控、持久停单及模拟成交可在零外部密钥下贯通。"""
    settings, manifest = registered_manifest(tmp_path)
    session = BrokerDeploymentSession(settings, manifest)
    session.connect()
    change_owner(session, "claim", None)
    session.arm(confirm=True)
    session.broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=datetime.now(UTC))
    )
    request = BrokerOrderRequest(
        client_order_id="session-buy",
        symbol="TEST",
        side="buy",
        quantity=1,
        order_type="market",
    )
    assert session.submit_order(request).state == "filled"
    deployment_kill_switch(settings, manifest.deployment_id).halt(
        "人工停单", operator="test"
    )
    with pytest.raises(PermissionError, match="kill_switch_halted"):
        session.submit_order(request.model_copy(update={"client_order_id": "blocked"}))
    session.disconnect()
    restored = BrokerDeploymentSession(settings, manifest)
    restored.connect()
    assert restored.broker.positions()[0].quantity == 1
    assert not restored.armed
    with pytest.raises(PermissionError):
        restored.arm(confirm=True)
    switch = deployment_kill_switch(settings, manifest.deployment_id)
    switch.resume(confirm=True, operator="test")
    restored.arm(confirm=True)
    report = restored.observe(
        statement_start=datetime.now(UTC) - timedelta(minutes=1),
        statement_end=datetime.now(UTC) + timedelta(minutes=1),
    )
    assert report["account"]["cash"] == "900"


def test_account_handover_only_accepts_named_host(tmp_path, monkeypatch):
    """同一账本与交接文件在未指定的主机登记处无法取得发送权。"""
    settings, manifest = registered_manifest(tmp_path)
    session = BrokerDeploymentSession(settings, manifest)
    session.connect()
    try:
        change_owner(session, "claim", None)
        with monkeypatch.context() as target:
            target.setenv("XDG_STATE_HOME", str(tmp_path / "recipient"))
            destination = recipient_id()
        ticket = tmp_path / "handover"
        change_owner(session, "release", ticket, recipient=destination)
        with monkeypatch.context() as other:
            other.setenv("XDG_STATE_HOME", str(tmp_path / "other-host"))
            with pytest.raises(PermissionError, match="接收节点"):
                change_owner(session, "claim", ticket)
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "recipient"))
        assert change_owner(session, "claim", ticket)["status"] == "owned"
        session.arm(confirm=True)
    finally:
        session.disconnect()


def test_unknown_submission_survives_restart_without_resend(tmp_path, monkeypatch):
    """模拟券商已成交但回包丢失；重启后不能用同一客户身份再次发送。"""
    settings, manifest = registered_manifest(tmp_path)
    session = BrokerDeploymentSession(settings, manifest)
    session.connect()
    change_owner(session, "claim", None)
    session.arm(confirm=True)
    session.broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=datetime.now(UTC))
    )
    original = session.broker.submit_order

    def lost_reply(request):
        """写入真实模拟成交后抛出连接超时。"""
        receipt.append(original(request))
        raise TimeoutError("reply_lost")

    receipt = []
    monkeypatch.setattr(session.broker, "submit_order", lost_reply)
    request = BrokerOrderRequest(
        client_order_id="lost",
        symbol="TEST",
        side="buy",
        quantity=1,
        order_type="market",
    )
    with pytest.raises(TimeoutError):
        session.submit_order(request)
    assert session.kill_switch.status().state == "halted"
    restored = BrokerDeploymentSession(settings, manifest)
    restored.connect()
    assert restored.broker.positions()[0].quantity == 1
    with pytest.raises(PermissionError, match="outcome_unknown"):
        restored.submit_order(request)
    assert restored.broker.account_snapshot().cash == 900

    from qrs.brokers.contracts import HistoryClockGap
    from qrs.deployment.query.readiness import _submission_checks

    calls = []

    def lookup(order, start, end):
        """依次返回时间缺口、空查询和迟到的唯一成交。"""
        calls.append(start)
        assert order == receipt[0].request and calls[0] == start
        if len(calls) == 1:
            raise HistoryClockGap(start, end, start - timedelta(days=1), start)
        if len(calls) == 2:
            return None
        if len(calls) == 3:
            wrong = order.model_copy(update={"client_order_id": "other"})
            return receipt[0].model_copy(update={"request": wrong})
        if len(calls) == 4:
            return {}
        return receipt[0]

    monkeypatch.setattr(restored.broker, "lookup_submission", lookup, raising=False)
    assert _submission_checks(restored.database)[0]["state"] == "missing"
    with pytest.raises(HistoryClockGap):
        restored.reconcile_submission("lost")
    checks = _submission_checks(restored.database)
    assert [item["name"] for item in checks] == ["lookup", "clock", "gap"]
    assert checks[-1]["start"] == calls[0].isoformat()
    with pytest.raises(ValueError, match="仍未知"):
        restored.reconcile_submission("lost")
    assert _submission_checks(restored.database)[-1]["name"] == "unmatched"
    for count in (3, 4):
        with pytest.raises(ValueError):
            restored.reconcile_submission("lost")
        (recent,) = _submission_checks(restored.database)
        assert recent["state"] == "failed"
        with sqlite3.connect(restored.database) as db:
            assert (
                db.execute("SELECT count(*) FROM broker_submission_checks").fetchone()[
                    0
                ]
                == count
            )
            assert db.execute("SELECT result FROM broker_submissions").fetchone() == (
                None,
            )
        assert restored.kill_switch.status().state == "halted"
    for _ in range(2):
        assert restored.reconcile_submission("lost") == receipt[0]
    assert len(calls) == 5 and not _submission_checks(restored.database)
    assert restored.kill_switch.status().state == "halted"
    assert restored.broker.account_snapshot().cash == 900


def test_day_orders_expire_and_gtc_orders_remain(tmp_path):
    """交易日推进后 DAY 委托到期，GTC 委托仍可成交。"""
    from qrs.data.instruments.clock import SimulationClock

    now = datetime(2026, 1, 2, 12, tzinfo=UTC)
    broker = PaperSimBroker(
        tmp_path / "paper.db", {"TEST": symbol_spec()}, clock=SimulationClock(now)
    )
    broker.connect()
    broker.process_quote(BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=now))
    request = BrokerOrderRequest(
        client_order_id="day",
        symbol="TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=90,
    )
    day = broker.submit_order(request)
    gtc = broker.submit_order(
        request.model_copy(update={"client_order_id": "gtc", "time_in_force": "gtc"})
    )
    broker.clock.advance(now + timedelta(days=1))
    broker.process_quote(
        BrokerQuote(symbol="TEST", bid=89, ask=90, observed_at=now + timedelta(days=1))
    )
    assert broker.open_orders() == []
    assert broker.submit_order(request).order_id == day.order_id
    assert broker.submit_order(request).state == "canceled"
    assert (
        broker.submit_order(
            request.model_copy(
                update={"client_order_id": "gtc", "time_in_force": "gtc"}
            )
        ).order_id
        == gtc.order_id
    )
    assert broker.positions()[0].quantity == 1


def _registered_web_session(tmp_path, monkeypatch):
    """通过登记命令保留网页验收所需的真实期初快照。"""
    from qrs.cli.app import app
    from qrs.config import get_settings
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.definition.manifest import load_deployment_manifest

    _, template = registered_manifest(tmp_path / "template")
    raw = template.model_dump(mode="json")
    raw["broker"]["parameters"]["database"] = str(tmp_path / "web-paper.db")
    path = tmp_path / "deployment.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "web-storage"))
    runner = CliRunner()
    registered = runner.invoke(
        app, ["deployment", "register-manifest", str(path), "--name", "网页模拟验收"]
    )
    assert registered.exit_code == 0, registered.output
    settings = get_settings()
    manifest = load_deployment_manifest(path)
    registry = Deployments(settings)
    registry.transition(manifest.deployment_id, "active", "隔离网页验收")
    session = BrokerDeploymentSession(settings, manifest)
    session.connect()
    change_owner(session, "claim", None)
    session.arm(confirm=True)
    return settings, manifest, session


def test_paper_manifest_reaches_existing_web_queries(tmp_path, monkeypatch):
    """从真实账户期初登记，经成交、历史发布到现有网页接口核对同一资金事实。"""
    from qrs.api.app import create_app
    from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

    settings, manifest, session = _registered_web_session(tmp_path, monkeypatch)
    now = datetime.now(UTC)
    session.broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=now)
    )
    session.submit_order(
        BrokerOrderRequest(
            client_order_id="web-fill",
            symbol="TEST",
            side="buy",
            quantity=1,
            order_type="market",
        )
    )
    session.observe(
        statement_start=now - timedelta(seconds=1),
        statement_end=datetime.now(UTC) + timedelta(seconds=1),
        publish=True,
    )
    history = DeploymentHistoryQuery(settings)
    assert len(history.snapshots(manifest.deployment_id)) >= 2
    assert history.status(manifest.deployment_id)["execution_gate"]["state"] == "armed"
    view = history.view(manifest.deployment_id, include_report=True)
    assert view.report is not None
    assert view.account["cash"] == 900 and view.account["equity"] == 999
    assert view.positions[0]["instrument_id"] == "TEST"
    assert view.positions[0]["market_value"] == 99
    assert len(view.executions) == 1
    performance = history.performance(manifest.deployment_id)
    assert performance["initial_equity"] == 1000 and performance["equity"] == 999
    client = TestClient(create_app(settings))
    result = client.get(f"/api/deployments/{manifest.deployment_id}")
    assert result.status_code == 200, result.text
    assert result.json()["account"]["cash"] == 900
    deployment_kill_switch(settings, manifest.deployment_id).halt(
        "隔离账户人工停单", operator="test"
    )
    status = history.status(manifest.deployment_id)
    assert status["execution_gate"]["state"] == "blocked"
    assert "account_halted" in [
        r["code"] for r in status["execution_gate"]["block_reasons"]
    ]
    assert status["health"]["active_issues"] == []
    assert (
        client.get(f"/api/deployments/{manifest.deployment_id}/status").json()[
            "execution_gate"
        ]
        == status["execution_gate"]
    )
    session.disconnect()


def test_reset_observation_continues_versions_and_expires_old_pages(
    tmp_path, monkeypatch
):
    """同一账户在空目录首发沿用已归档版本。旧分页即使遇到新数据也不能复用。"""
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.observation.broker_observation import publish_broker_observation
    from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

    settings, manifest, session = _registered_web_session(tmp_path, monkeypatch)
    name = manifest.deployment_id
    session.observe(publish=True)
    session.disconnect()
    registry = Deployments(settings)
    history = DeploymentHistoryQuery(settings)
    old = history.published(name)
    directory = settings.storage_root / "deployment_views" / name
    prior = directory.rename(tmp_path / "archived")
    with pytest.raises(ValueError, match="已暂停"):
        publish_broker_observation(settings, name, reset_from=prior)
    registry.transition(name, "paused", "隔离重建")
    new = publish_broker_observation(settings, name, reset_from=prior)
    assert new["revision"] == old["revision"] + 1
    assert new["history_revision"] == old["history_revision"] + 1
    with pytest.raises(ValueError, match="重新分页"):
        history.history(name, "snapshots", revision=old["revision"])
    assert history.history(name, "snapshots", revision=new["revision"])["total"] > 0
    with pytest.raises(ValueError, match="首发"):
        publish_broker_observation(settings, name, reset_from=prior)
    assert registry.control(name)["state"] == "paused"
