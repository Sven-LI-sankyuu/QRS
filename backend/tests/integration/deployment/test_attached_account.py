"""真实冻结命令和跨进程模拟。人工入口与原生组合共用账户，不依赖任何网页或外部服务。"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Thread

import pytest
from support.broker_fixtures import registered_manifest
from support.paths import BACKEND_ROOT

from qrs.brokers.accounts.control import Handler, Server, call, endpoint
from qrs.brokers.accounts.direct import AccountProfile, DirectAccount
from qrs.brokers.orders.manual import ManualControl
from qrs.config import Settings
from qrs.deployment.releases.releases import prepare_release
from qrs.deployment.runtime.attached import attach
from qrs.storage.event_journal import EventJournal


def test_attached_release(tmp_path):
    """暂停时输入记为跳过。复用原进程恢复，自动买入两股后人工买一股并全部退出。"""
    pytest.importorskip("vnpy_sqlite")
    local, m = registered_manifest(tmp_path)
    settings = Settings(BACKEND_ROOT, local.storage_root)
    params = dict(
        capital=1000,
        gross_exposure=0.25,
        momentum_window=2,
        volatility_window=3,
        trend_window=2,
        rebalance_interval=1,
    )
    m = m.model_copy(update=dict(strategy_parameters=params, symbols=("TEST",)))
    path = tmp_path / "manifest.json"
    path.write_text(m.model_dump_json())
    release = prepare_release(settings, path, tmp_path / "release")
    now = datetime.now(UTC)
    deadline = now + timedelta(minutes=3)
    account = DirectAccount(
        settings,
        AccountProfile(
            environment=m.environment,
            operator="test",
            writable=True,
            account_digest=m.account_digest,
            history_start=now - timedelta(minutes=1),
            expires_at=deadline,
            quantity_limit=10,
            symbols=m.symbols,
            risk_limits=m.risk_limits,
            broker=m.broker,
        ),
    )
    key = "paper-" + m.account_digest

    def request(action, **args):
        """复用本机命令协议。"""
        if "id" in args:
            args["deadline"] = deadline.isoformat()
        result = call(key, dict(action=action, **args))
        assert result["ok"], result
        return result["result"]

    def wait_for(check):
        """每个断言都有明确的最长等待时间。"""
        until = time.monotonic() + 15
        while time.monotonic() < until:
            if check():
                return
            assert worker.poll() is None
            time.sleep(0.03)
        pytest.fail("策略未在期限内完成")

    address = endpoint(key)
    with account.connected(claim=True), Server(address, Handler) as server:
        server.control = ManualControl(account)
        server.attach = attach
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        args = [
            sys.executable,
            "-P",
            "-m",
            "qrs.cli.app",
            "deployment",
            "run-release",
            release["directory"],
            release["sha256"],
            "--confirm",
            "--via-account",
        ]
        env = dict(
            os.environ,
            PYTHONPATH=str(BACKEND_ROOT / "src"),
            QRS_STORAGE_ROOT=str(settings.storage_root),
            QRS_RUNTIME_ROOT=str(tmp_path / "run"),
            OPENBLAS_NUM_THREADS="1",
        )
        try:
            request("enable", id="allow", sequence=request("status")["sequence"])
            worker = subprocess.Popen(
                args, env=env, cwd=tmp_path, stdin=subprocess.PIPE, text=True
            )
            try:
                wait_for(lambda: getattr(server.control, "link", None))
                # 观察线程独立读取日志，避免和账户线程并发更新同一索引。
                owner_journal = server.control.link.journal
                journal = EventJournal(
                    owner_journal.config, owner_journal.run_directory, readonly=True
                )
                paused = request("pause", id="pause")
                worker.stdin.write(json.dumps(dict(event_id="paused")) + "\n")
                worker.stdin.flush()
                wait_for(lambda: journal.event("complete:paused"))
                assert journal.event("complete:paused").payload["paused"]
                request("continue", id="resume", sequence=paused["revision"])
                for i, price in enumerate([94, 97, 95, 100]):
                    at = (now - timedelta(days=3 - i)).isoformat()
                    bar = dict(
                        open=price, high=price, low=price, close=price, volume=1000
                    )
                    decision = dict(
                        signal_at=at,
                        available_at=at,
                        input_version="v1",
                        features={"bars": {"TEST": bar}},
                    )
                    quote = dict(
                        symbol="TEST", bid=99, ask=100, observed_at=now.isoformat()
                    )
                    event = dict(
                        event_id=str(i),
                        quotes=[quote] if not i else [],
                        decision=decision,
                    )
                    worker.stdin.write(json.dumps(event) + "\n")
                worker.stdin.flush()
                wait_for(lambda: journal.event("complete:3"))
                assert request("inventory")["positions"] == {"TEST": "2"}
                assert (
                    request(
                        "buy", id="manual", symbol="TEST", quantity="1", price="100"
                    )["state"]
                    == "filled"
                )
                assert request("inventory")["positions"] == {"TEST": "3"}
                worker.stdin.close()
                assert worker.wait(10) == 0
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.wait(5)
            assert not request("status")["halted"]
            assert (
                request("flatten", id="exit", prices={"TEST": 99})["state"]
                == "completed"
            )
            assert request("inventory")["positions"] == {}
            with closing(sqlite3.connect(account.database)) as db:
                assert (
                    db.execute("SELECT COUNT(*) FROM broker_submissions").fetchone()[0]
                    == 3
                )
                assert (
                    db.execute("SELECT COUNT(*) FROM broker_manual_actions").fetchone()[
                        0
                    ]
                    == 2
                )
            assert (
                sum(event.kind == "vnpy_submission" for event in journal.iter_events())
                == 1
            )
        finally:
            server.shutdown()
            thread.join(5)
            os.unlink(address)


@pytest.mark.parametrize("intervene", ["restart", "pause", "exit"])
def test_attached_delayed_protection(tmp_path, intervene):
    """跨输入生效的保护只能在原干预代内提交，同版重连逐票核验。"""
    from qrs.brokers.contracts import BrokerQuote
    from qrs.brokers.orders.intent import OrderIntent
    from qrs.brokers.orders.manual import Command

    local, m = registered_manifest(tmp_path)
    settings = Settings(BACKEND_ROOT, local.storage_root)
    m = m.model_copy(
        update={
            "symbols": ("TEST",),
            "strategy_parameters": dict(capital=1000, gross_exposure=0.25),
        }
    )
    path = tmp_path / "manifest.json"
    path.write_text(m.model_dump_json())
    release = prepare_release(settings, path, tmp_path / "release")
    header = dict(
        action="attach", directory=release["directory"], sha256=release["sha256"]
    )
    now = datetime.now(UTC)
    end = now + timedelta(minutes=2)
    owner = DirectAccount(
        settings,
        AccountProfile(
            environment="paper",
            operator="test",
            writable=True,
            account_digest=m.account_digest,
            history_start=now - timedelta(minutes=1),
            expires_at=end,
            quantity_limit=5,
            symbols=m.symbols,
            risk_limits=m.risk_limits,
            broker=m.broker,
        ),
    )
    with owner.connected(claim=True):
        owner.broker.process_quote(
            BrokerQuote(symbol="TEST", bid=99, ask=100, observed_at=now)
        )
        owner.enable(owner.kill_switch.sequence())
        control = ManualControl(owner)
        link = attach(control, header)
        j = link.journal

        def begin(key):
            """绑定本次输入与账户控制版本。"""
            j.append("deployment_input", dict(event_id=key), "input:" + key)
            return link.snapshot()["token"]

        def stage(intent):
            """保存实际规则生成的动作及依赖决策。"""
            key = intent.client_order_id
            j.append(
                "decision_record", dict(release_id=m.release_id), "decision:" + key
            )
            j.append(
                "vnpy_action",
                dict(
                    decision_id=key,
                    client_id=key,
                    action=intent.model_dump(mode="json"),
                ),
                "action:" + key,
            )

        def send(intent, token):
            """提交原始动作，账户端必须另行核实来源。"""
            req = intent.to_broker_request(datetime.now(UTC)).model_dump(mode="json")
            key = intent.client_order_id
            j.append(
                "vnpy_submission",
                dict(
                    release_id=m.release_id, client_id=key, decision_id=key, request=req
                ),
                "vnpy-send:" + key,
            )
            return link._intent(dict(token=token, request=req))["order"]

        common = dict(symbol="TEST", quantity=2, effective_at=now, expires_at=end)
        token = begin("first")
        buy = OrderIntent(
            **common,
            client_order_id="entry",
            side="buy",
            order_type="limit",
            limit_price=100,
        )
        stage(buy)
        fill = send(buy, token)
        assert fill["state"] == "filled"
        stop = OrderIntent(
            **common,
            client_order_id="protect",
            side="sell",
            order_type="stop",
            stop_price=95,
            reduce_only=True,
            time_in_force="gtc",
        )
        stage(stop)
        j.append("deployment_complete", dict(event_id="first"), "complete:first")
        if intervene == "pause":
            from unittest.mock import patch

            reconcile = owner.reconcile

            def during_read():
                """人工暂停发生在账户核对完成与发放本批凭据之间。"""
                current = reconcile()
                control.execute(Command(id="pause", action="pause", deadline=end))
                return current

            with patch.object(owner, "reconcile", during_read):
                assert link.snapshot(allow_skip=True) == dict(
                    token=None, reason="manual_intervention"
                )
            assert link.token is None
            control.execute(
                Command(
                    id="go", action="continue", sequence=control.revision, deadline=end
                )
            )
            with pytest.raises(PermissionError):
                send(stop, begin("second"))
            assert not owner.broker.open_orders()
            link.close()
            return
        protected = send(stop, begin("second"))
        from qrs.deployment.runtime.attached import query

        cancel = dict(
            action="cancel",
            ticket=protected["order_id"],
            client="protect",
            token=link.token,
        )
        with pytest.raises(PermissionError, match="保护"):
            query(link, cancel)
        assert owner.broker.open_orders()[0].order_id == protected["order_id"]
        if intervene == "exit":
            remove = stop.model_copy(
                update=dict(
                    client_order_id="remove",
                    action="cancel",
                    target_client_order_id="protect",
                )
            )
            stage(remove)
            exit_order = OrderIntent(
                **common,
                side="sell",
                order_type="limit",
                limit_price=99,
                reduce_only=True,
                client_order_id="exit",
                after_client_order_ids=("remove",),
            )
            stage(exit_order)
            with pytest.raises(PermissionError, match="保护"):
                query(link, dict(cancel, token="stale"))
            assert query(link, cancel)["state"] == "canceled"
            assert send(exit_order, link.token)["state"] == "filled"
            assert not owner.broker.positions() and not owner.broker.open_orders()
            link.close()
            return
        j.append(
            "vnpy_checkpoint",
            dict(
                release=m.release_id,
                tickets={o["order_id"]: o for o in [fill, protected]},
            ),
        )
        j.append("deployment_complete", dict(event_id="second"), "complete:second")
        j.append("vnpy_shutdown", {"state": "detached"})
        link.close()
        assert owner.broker.open_orders()[0].order_id == protected["order_id"]
    owner = DirectAccount(settings, owner.manifest)
    with owner.connected():
        control = ManualControl(owner)
        assert control.state()["halted"]
        with pytest.raises(PermissionError):
            attach(control, header)
        control.execute(
            Command(
                id="restart",
                action="enable",
                sequence=control.state()["sequence"],
                deadline=end,
            )
        )
        new = attach(control, header)
        assert new.members == {"entry", "protect"}
        new.close()
        assert len(owner.broker.open_orders()) == 1
        owner.broker.process_quote(
            BrokerQuote(symbol="TEST", bid=93, ask=94, observed_at=datetime.now(UTC))
        )
        with pytest.raises(PermissionError, match="保护"):
            attach(control, header)
        assert not owner.broker.positions() and not owner.broker.open_orders()
