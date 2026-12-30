"""用合成登记、独立套接字和无业务子进程验收换容器接管及只读站外探测。"""

import asyncio
import os
import socket
import sqlite3
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from qrs.cli.ops import control
from qrs.config import Settings
from qrs.io import read_json, write_json
from qrs.ops.contracts import ServiceRuntimeRow
from qrs.ops.notification_maintenance import _check
from qrs.ops.notifications import _incident_cursor
from qrs.ops.recovery import inventory, recover_services, supervisor_owner
from qrs.ops.store import OpsStore
from qrs.ops.supervisor import Supervisor
from qrs.storage.locking import ResourceBusy


def test_two_callers_one_owner(tmp_path, monkeypatch):
    """残留套接字可接续，两次并发补齐保留进程、原预算、停用和故障锁。"""
    with TemporaryDirectory() as folder:
        runtime = Path(folder)
        settings = Settings(tmp_path, tmp_path / "storage", tmp_path, runtime)
        monkeypatch.setattr("qrs.cli.ops.get_settings", lambda **_: settings)
        with pytest.raises(ValueError, match="登记库"):
            inventory(settings)
        assert not settings.storage_root.exists()
        settings.registry_path.parent.mkdir(parents=True)
        with sqlite3.connect(settings.registry_path) as db:
            db.execute("CREATE TABLE experiments AS SELECT 1")
        store = OpsStore(settings.storage_root / "ops.db")
        specs = []
        for key in ("one", "two", "off", "locked", "bad", "reused", "interrupted"):
            state = {"locked": "circuit_open", "interrupted": "starting"}.get(
                key, "stopped"
            )
            store.write(
                ServiceRuntimeRow(
                    key,
                    "infra",
                    actual_state=state,
                    pid=os.getpid() if key == "reused" else None,
                    desired_state="stopped" if key == "off" else "running",
                    restart_count_window=1,
                    updated_at=datetime.now(UTC).isoformat(),
                )
            )
            specs.append(
                dict(
                    service_id=key,
                    tier="infra",
                    cwd=str(tmp_path),
                    command=[
                        "/nonexistent" if key == "bad" else sys.executable,
                        "-c",
                        "import time;time.sleep(60)",
                    ],
                    healthcheck=dict(interval_seconds=0.1),
                )
            )
        write_json(
            settings.config_root / "ops/services.yaml",
            dict(
                root=str(tmp_path),
                database="{storage}/ops.db",
                runtime="{runtime}",
                services=specs,
            ),
        )
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(runtime / "ops.sock"))

        async def exercise():
            """两个客户端走真实控制口，另一运行目录不能另启管家。"""
            supervisor = Supervisor([], store.path, runtime)
            supervisor.on_control = partial(control, supervisor)
            task = asyncio.create_task(supervisor.run())
            try:
                async with asyncio.timeout(12):
                    while (await supervisor_owner(store.path, runtime))[
                        0
                    ] != "verified":
                        if task.done():
                            await task
                        await asyncio.sleep(0.02)
                    other = runtime / "another"
                    assert (await supervisor_owner(store.path, other))[0] == "remote"
                    with pytest.raises(ResourceBusy):
                        await Supervisor([], store.path, other).run()
                    first = await recover_services(settings, ["one"], [], False, True)
                    assert not first["partial"]
                    pid = supervisor.rows["one"].pid
                    results = await asyncio.gather(
                        *(
                            recover_services(settings, [], [], False, True)
                            for _ in range(2)
                        )
                    )
                    for report in results:
                        states = {k: v["state"] for k, v in report["services"].items()}
                        assert report["partial"] and states == dict(
                            one="healthy",
                            two="healthy",
                            off="disabled",
                            locked="blocked",
                            bad="blocked",
                            reused="blocked",
                            interrupted="blocked",
                        )
                    assert supervisor.rows["one"].pid == pid
                    assert supervisor.rows["one"].restart_count_window == 1
                    assert set(supervisor.tasks) == {"one", "two"}
            finally:
                supervisor.stopping.set()
                await task

        asyncio.run(exercise())


def test_relocated_cursor_and_missing_history(tmp_path):
    """保留待入箱事件、原历史和游标，丢失迁移记录时不从零重放。"""
    s = Settings(tmp_path, tmp_path / "store")
    store = OpsStore(s.storage_root / "ops.db")
    store.write(ServiceRuntimeRow("one", "infra"))
    old = tmp_path / "old"
    other = tmp_path / "new"
    prior = dict(
        state="open",
        seq=1,
        pending=[dict(event_id="event")],
        history=[dict(state="closed")],
    )
    write_json(old / "notification-incidents/one.json", prior)
    assert _incident_cursor(s, old, store.path, "one") == 1
    stable = s.storage_root / "notification-incidents/one.json"
    assert read_json(stable) == prior
    assert _incident_cursor(s, other, store.path, "one") == 1
    stable.unlink()
    with pytest.raises(FileNotFoundError):
        _incident_cursor(s, old, store.path, "one")


def test_last_completed_not_last_success(tmp_path, monkeypatch):
    """失败持续更新完成时间，保留最近成功。"""
    s = Settings(tmp_path, tmp_path / "store")
    monkeypatch.setattr("qrs.ops.notifications.check_services", lambda _: [])
    good = _check(s, "platform")
    monkeypatch.setattr("qrs.ops.notifications.check_services", lambda _: ["failure"])
    bad = _check(s, "platform")
    assert bad["state"] == "failed"
    assert good["updated_at"] == bad["last_success_at"] < bad["updated_at"]


@pytest.mark.parametrize("fault", ["stale", "sender", "target", "tunnel", "host"])
def test_external_signal_drill(fault, tmp_path, monkeypatch):
    """用独立分钟时钟与隔离收件箱模拟两次失败确认、主机抑制与恢复。"""
    from qrs.notifications.query import status
    from qrs.ops import configuration, query
    from qrs.ops.contracts import ServiceSpec
    from qrs.ops.query import available

    s = Settings(tmp_path, tmp_path / "store")
    specs = [
        ServiceSpec(
            service_id=k,
            tier="infra",
            cwd=str(tmp_path),
            command=["qrs", "notifications", operation],
        )
        for k, operation in [("custom_probe", "sources"), ("delivery", "serve")]
    ]
    monkeypatch.setattr(
        configuration,
        "load_config",
        lambda *a, **kw: (specs, tmp_path / "ops.db", tmp_path),
    )
    inbox = []
    failures = 0
    for minute in range(7):
        broken = 1 <= minute <= 4
        cause = fault if broken else None
        source = dict(
            state="healthy",
            activation_at="start",
            updated_at="now",
            checks=dict(
                data=dict(
                    state="stale" if cause == "stale" else "healthy", updated_at="now"
                )
            ),
        )
        sender = dict(
            state="healthy",
            channels=dict(
                first={},
                second=dict(
                    unverified_tiers={"L2": "now"} if cause == "target" else {}
                ),
            ),
        )
        pipeline = dict(
            enabled=True,
            source=source,
            sender=sender,
            configuration_error=None,
            disposition_counts={},
        )
        rows = [
            dict(
                service_id=x.service_id, desired_state="running", actual_state="running"
            )
            for x in specs
            if x.service_id != "delivery" or cause != "sender"
        ]
        monkeypatch.setattr(query, "service_rows", lambda *a, rows=rows: rows)
        monkeypatch.setattr(status, "pipeline_status", lambda _, p=pipeline: p)
        signals = (
            {"host": False}
            if cause == "host"
            else dict(
                sources=available(s, "sources"),
                sender=available(s, "sender"),
                tunnel=cause != "tunnel",
            )
        )
        failed = [k for k, v in signals.items() if not v]
        expected = {"stale": "sources", "target": "sender"}.get(cause, cause)
        assert failed == ([expected] if broken else [])
        if failed:
            failures += 1
            if failures == 2:
                inbox.append((minute, "down"))
        else:
            if failures >= 2:
                inbox.append((minute, "up"))
            failures = 0
    assert inbox == [(2, "down"), (5, "up")]
