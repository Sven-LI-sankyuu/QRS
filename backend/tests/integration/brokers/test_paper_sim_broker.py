"""逐项核对模拟成交金额、委托状态、进程重启和权威流水恒等式。"""

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import yaml
from fastapi.testclient import TestClient
from support.broker_fixtures import registered_manifest, symbol_spec
from typer.testing import CliRunner

from qrs.brokers.accounts.ownership import recipient_id
from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.brokers.contracts import BrokerOrderRequest, BrokerQuote
from qrs.deployment.controls.account_owner import change_owner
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
    )
    from qrs.deployment.observation.broker_schedule import publish_pending

    publish_pending(settings, manifest.deployment_id)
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
    session.observe()
    session.disconnect()
    registry = Deployments(settings)
    from qrs.deployment.observation.broker_schedule import publish_pending

    publish_pending(settings, manifest.deployment_id)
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


@pytest.mark.parametrize(
    "interrupt",
    ["halt", "changed", "expired", "authorization", "disconnect", "signal", "fill"],
)
def test_final_preflight_has_no_unknown_when_never_written(
    tmp_path, monkeypatch, interrupt
):
    """落意图后注入停单、持仓变化、到期、断线和买点消失，检查模拟券商零写出。"""
    from qrs.brokers.contracts import EntryCondition
    from qrs.data.instruments.clock import SimulationClock

    settings, manifest = registered_manifest(tmp_path)
    at = datetime.now(UTC)
    if interrupt == "authorization":
        manifest = manifest.model_copy(
            update={
                "execution_policy": manifest.execution_policy.model_copy(
                    update={"authorization_expires_at": at + timedelta(seconds=2)}
                )
            }
        )
    clock = SimulationClock(at)
    session = BrokerDeploymentSession(settings, manifest, clock=clock)
    session.connect()
    change_owner(session, "claim", None)
    session.arm(confirm=True)
    broker = session.broker
    broker.process_quote(BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=at))
    deadline = at + timedelta(seconds=3)
    request = BrokerOrderRequest(
        symbol="TEST",
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=100,
        client_order_id="race",
        submit_before=deadline,
        condition=EntryCondition(
            identity="check",
            symbol="TEST",
            eligible_at=at,
            expires_at=deadline,
            minimum_ask=100,
            protective_stop=98,
        ),
    )
    if interrupt == "fill":

        def guard():
            """模拟组合在提交前被另一笔已到达的成交改变。"""
            prior = broker.positions()

            def verify():
                """只允许使用风控所见持仓。"""
                if broker.positions() != prior:
                    raise RuntimeError("positions_changed")

            return verify

        monkeypatch.setattr(broker, "submission_guard", guard, raising=False)
    writes = []

    def checked(req, ready):
        """在适配器准备完成后注入故障。"""
        if interrupt == "halt":
            session.kill_switch.halt("manual", operator="user")
        elif interrupt == "authorization":
            clock.advance(at + timedelta(seconds=2))
        elif interrupt == "expired":
            clock.advance(deadline)
        elif interrupt == "fill":
            other = request.model_copy(
                update={"client_order_id": "prior", "condition": None}
            )
            assert broker.submit_order(other).state == "filled"
        elif interrupt == "disconnect":

            def failed(symbol):
                """在准备发送前行情连接中断。"""
                raise ConnectionError("lost")

            monkeypatch.setattr(broker, "latest_quote", failed)
        else:
            clock.advance(at + timedelta(seconds=1))
            price = 101 if interrupt == "changed" else 99
            broker.process_quote(
                BrokerQuote(
                    symbol="TEST", bid=price - 1, ask=price, observed_at=clock.now()
                )
            )
        if ready():
            writes.append(req)
            return broker.submit_order(req)
        from qrs.brokers.contracts import BrokerOrderStatus

        return BrokerOrderStatus(
            order_id="retired:race",
            state="canceled",
            request=req,
            broker_status="condition_unavailable",
        )

    monkeypatch.setattr(broker, "submit_checked", checked, raising=False)
    try:
        if interrupt == "fill":
            with pytest.raises(RuntimeError, match="positions_changed"):
                session.submit_order(request)
            assert session.submission_phase("race") == "retired_before_send"
            assert session.kill_switch.status().state == "halted"
            assert not writes and len(broker.order_history()) == 1
            assert broker.order_history()[0].request.client_order_id == "prior"
            assert broker.positions()[0].quantity == 1
            session.require_known_outcomes()
            return
        if interrupt in {"halt", "authorization", "disconnect"}:
            with pytest.raises(
                PermissionError if interrupt != "disconnect" else ConnectionError
            ):
                session.submit_order(request)
            assert session.submission_phase("race") == "retired_before_send"
            assert session.kill_switch.status().state == "halted"
        else:
            assert session.submit_order(request).state == "canceled"
        assert session.recorded_submission("race").state == "canceled"
        assert not writes and not broker.order_history() and not broker.positions()
        session.require_known_outcomes()
    finally:
        session.disconnect()


@pytest.mark.parametrize(
    "mode",
    [
        "normal",
        "off",
        "observer.lock",
        "generation.lock",
        "restart",
        "readers",
        "review",
        "notification",
    ],
)
def test_trading_and_shutdown_do_not_wait_for_display(tmp_path, monkeypatch, mode):
    """相同的入场、撤单、保护与停单在展示故障下仍按相同顺序完成。"""
    import os
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack

    from qrs.api.app import create_app
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.observation.broker_schedule import (
        BrokerSchedule,
        pending,
        publish_pending,
    )
    from qrs.deployment.observation.observation_contracts import (
        generation_access,
        read_generation,
    )
    from qrs.deployment.observation.review_schedule import ReviewSchedule
    from qrs.ops.notification_maintenance import tick_notifications
    from qrs.storage.locking import exclusive_lock

    settings, manifest, session = _registered_web_session(tmp_path, monkeypatch)
    key = manifest.deployment_id
    instance = Deployments(settings).get(key)
    directory = settings.storage_root / "deployment_views" / key
    session.observe()
    publish_pending(settings, key)
    mark = read_generation(directory, private=True)["snapshots"]
    assert not pending(settings, instance, scheduled=True)
    session.observe()
    schedule = BrokerSchedule(settings)
    reviews = ReviewSchedule(settings)

    def progress():
        """按同一报价和持仓生成隔离样本的决策，逐票核对真实模拟券商回报。"""
        broker = session.broker
        start = datetime.now(UTC)
        quote = BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=start)
        broker.process_quote(quote)
        trace = []
        if not broker.positions() and quote.ask <= 100:
            entry = BrokerOrderRequest(
                client_order_id="enter",
                symbol="TEST",
                side="buy",
                quantity=1,
                order_type="market",
            )
            trace.append(("enter", session.submit_order(entry).state))
        rest = entry.model_copy(
            update=dict(
                client_order_id="rest", order_type="limit", limit_price=Decimal("90")
            )
        )
        working = session.submit_order(rest)
        trace.append(("rest", working.state))
        session.cancel_order(working.order_id, request=rest)
        trace.append(("cancel", session.order_status(working.order_id, rest).state))
        protect = BrokerOrderRequest(
            client_order_id="protect",
            symbol="TEST",
            side="sell",
            quantity=broker.positions()[0].quantity,
            order_type="stop",
            stop_price=98,
            reduce_only=True,
            time_in_force="gtc",
        )
        stop = session.submit_order(protect)
        trace.append(("protect", stop.state))
        session.kill_switch.halt("test", operator="test")
        with pytest.raises(PermissionError, match="kill_switch_halted"):
            session.submit_order(
                entry.model_copy(update={"client_order_id": "forbidden"})
            )
        broker.process_quote(
            BrokerQuote(symbol="TEST", bid=97, ask=98, observed_at=datetime.now(UTC))
        )
        trace.append(("exit", session.order_status(stop.order_id, protect).state))
        session.observe(
            statement_start=start - timedelta(seconds=1),
            statement_end=datetime.now(UTC) + timedelta(seconds=1),
        )
        session.require_known_outcomes()
        assert not broker.open_orders() and not broker.positions()
        assert broker.account_snapshot().cash == 997
        assert len(broker.order_history()) == 3
        session.disconnect()
        assert session.kill_switch.status().state == "halted"
        return trace

    def fail(*_):
        """通知生产与巡检均不可用。"""
        raise OSError("notification unavailable")

    with ThreadPoolExecutor(4) as pool, ExitStack() as stack:
        stack.callback(schedule.close)
        stack.callback(reviews.close)
        readers = []
        if mode in ("observer.lock", "restart"):
            stack.enter_context(exclusive_lock(directory / "observer.lock"))
        if mode == "generation.lock":
            stack.enter_context(generation_access(directory))
        started = time.monotonic()
        if mode in ("normal", "observer.lock", "generation.lock", "restart"):
            assert schedule.tick()
            if mode == "restart":
                old_worker = schedule.running[key][0]
                schedule.close()
                assert old_worker.poll() is not None
                assert pending(settings, instance, scheduled=True)
        if mode == "readers":
            client = TestClient(create_app(settings))
            readers = [
                pool.submit(client.get, f"/api/deployments/{key}") for _ in range(3)
            ]
        if mode == "review":
            stack.enter_context(exclusive_lock(directory / "review/build.lock"))
            assert reviews.tick() and reviews.tick()
        if mode == "notification":
            for name in ("HealthProbe", "DeploymentEventProducer"):
                monkeypatch.setattr("qrs.ops.notification_maintenance." + name, fail)
            assert all(
                row["state"] == "failed"
                for row in tick_notifications(settings).values()
            )
        assert pool.submit(progress).result(timeout=3) == [
            ("enter", "filled"),
            ("rest", "open"),
            ("cancel", "canceled"),
            ("protect", "open"),
            ("exit", "filled"),
        ]
        assert all(call.result(timeout=5).status_code == 200 for call in readers)
        if mode.endswith(".lock"):
            duration = float(os.environ.get("QRS_TEST_DISPLAY_LOCK_SECONDS", "0"))
            time.sleep(max(0, duration - (time.monotonic() - started)))
            assert schedule.running[key][0].poll() is None
            assert read_generation(directory, private=True)["snapshots"] == mark
            assert pending(settings, instance, scheduled=True)
    if mode == "restart":
        from qrs.io import read_json

        resumed = BrokerSchedule(settings)
        try:
            assert resumed.tick()
            assert resumed.running[key][0].wait(timeout=15) == 0
            assert not resumed.tick()
            assert read_json(directory / "publication.json")["state"] == "checked"
        finally:
            resumed.close()
    else:
        publish_pending(settings, key)
    assert read_generation(directory, private=True)["snapshots"] > mark
    assert not pending(settings, instance, scheduled=True)


def test_observation_handoff_and_warm_query(tmp_path, monkeypatch):
    """同一查询进程跨交接、游标丢失与索引完成，外部模式只核对原代。"""
    from qrs.deployment.observation.broker_schedule import pending, publish_pending
    from qrs.deployment.observation.review_index import build_review_index
    from qrs.deployment.query.deployment_history import DeploymentHistoryQuery
    from qrs.io import read_json

    settings, manifest, session = _registered_web_session(tmp_path, monkeypatch)
    key = manifest.deployment_id
    folder = settings.storage_root / "deployment_views" / key
    query = DeploymentHistoryQuery(settings)
    session.observe()
    publish_pending(settings, key)
    first = query.published(key)
    assert query.view(key).market_revision is None
    build_review_index(query, key, first)
    assert query.view(key).market_revision == first["revision"]
    session.observe()
    session.disconnect()
    instance = query.registry.get(key)
    assert pending(settings, instance, scheduled=True)
    pointer = (folder / "latest.json").read_bytes()
    cursor = folder / "broker_cursor.json"
    cursor.unlink()
    publish_pending(settings, key, external=True)
    assert (folder / "latest.json").read_bytes() == pointer
    assert pending(settings, instance, scheduled=True)
    publish_pending(settings, key)
    published = query.published(key)
    assert query.view(key).source_sequence == published["revision"] > first["revision"]
    assert query.view(key).market_revision == first["revision"]
    cursor.unlink()
    assert pending(settings, instance, scheduled=True)
    publish_pending(settings, key)
    assert read_json(cursor)["revision"] == published["revision"]
    assert not pending(settings, instance, scheduled=True)
    build_review_index(query, key, published)
    assert query.view(key).market_revision == published["revision"]


def test_fee_watermark_waits_for_its_own_batch(tmp_path):
    """升级旧游标及两种费用到达顺序均不提前确认清算。"""
    import json

    from qrs.deployment.observation.broker_observation import _pending_fees

    path = tmp_path / "fees.db"
    state = {"statements": 1}

    def fill(key):
        """无费用的成交。"""
        return json.dumps(dict(kind="fill", entry_id=key, commission=None))

    def fee(key):
        """单列的后续费用。"""
        return json.dumps(dict(kind="fee", linked_entry_id=key, commission=1))

    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE broker_statement_entries(body TEXT)")
        db.executemany(
            "INSERT INTO broker_statement_entries VALUES(?)",
            [(fill("a"),), (fee("a"),)],
        )
    assert _pending_fees(path, state, []) == 1
    assert _pending_fees(path, state, [(2, fee("a")), (3, fee("b"))]) == 0
    assert _pending_fees(path, state, [(4, fill("b")), (5, fill("c"))]) == 1
    assert state["pending_fees"] == ["c"]


@pytest.mark.parametrize("stage", ["intent", "receipt"])
def test_trading_ledger_failure_is_not_a_display_failure(tmp_path, monkeypatch, stage):
    """意图写失败禁止发单，成交回执写失败保留未知责任，重试不能再买。"""
    _, _, session = _registered_web_session(tmp_path, monkeypatch)
    request = BrokerOrderRequest(
        client_order_id="ledger",
        symbol="TEST",
        side="buy",
        quantity=1,
        order_type="market",
    )
    session.broker.process_quote(
        BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=datetime.now(UTC))
    )
    event = "INSERT" if stage == "intent" else "UPDATE OF result"
    with sqlite3.connect(session.database) as db:
        db.execute(
            f"CREATE TRIGGER disk_failure BEFORE {event} ON broker_submissions "
            "BEGIN SELECT RAISE(ABORT,'disk failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="disk failure"):
        session.submit_order(request)
    if stage == "intent":
        assert session.submission_phase("ledger") == "not_submitted"
        assert not session.broker.order_history()
    else:
        assert session.submission_phase("ledger") == "unknown"
        with pytest.raises(PermissionError, match="unknown"):
            session.require_known_outcomes()
        with pytest.raises(PermissionError, match="unknown"):
            session.submit_order(request)
        assert len(session.broker.order_history()) == 1
    session.disconnect()
