"""用正式发布、独立模拟撮合和真实存储复核账户强杀、未决责任及回报消费。"""

import json
import runpy
import signal
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest

from qrs.execution.cli import request
from qrs.execution.journal import Journal
from qrs.execution.ledger import Ledger
from qrs.execution.paper import PaperSim
from qrs.execution.release import Deployment, resolve

pytest.importorskip("vnpy_portfoliostrategy", reason="进程样本要求真实 VN.py 引擎")

HERE = Path(__file__).resolve()
EXAMPLE = HERE.parents[4] / "workspaces/examples/protected_equity/run.py"


def prepared(tmp_path, monkeypatch):
    """复用公开匿名策略、正式配置解析与冻结入口。"""
    example = runpy.run_path(str(EXAMPLE))
    case = example["Case"](tmp_path / "new")
    for key in ("QRS_WORKSPACE", "QRS_STORAGE_ROOT", "QRS_RUNTIME_ROOT"):
        monkeypatch.setenv(key, case.env[key])
    case.version = case.freeze("sample")
    plan = Deployment.model_validate_json((case.root / "sample.json").read_bytes())
    return case, plan, resolve(plan, case.root, None), example["observation"]


def disconnected(plan, resources):
    """无账户进程时，分别读取交易对侧和本地已提交的原件。"""
    venue = Journal(resources.venue, readonly=True)
    local = Journal(resources.ledger, readonly=True)
    try:
        sim = PaperSim(
            venue, plan.scope.account, plan.simulation.cash, plan.simulation.fee
        )
        snap = sim.snapshot(sim.at)
        cold = Ledger(local)
        return (
            len(sim.actions),
            snap.positions,
            sum(
                r.quantity - r.filled for r in sim.working.values() if r.kind == "stop"
            ),
            cold.net(),
            sum(o.pending is not None for o in cold.working()),
            cold.feedback[plan.scope.strategy].cursor,
        )
    finally:
        venue.close()
        local.close()


def clock_case(tmp_path, monkeypatch):
    """为无订阅的模拟时钟登记同一策略和实际交易窗口。"""
    case, plan, resources, observation = prepared(tmp_path, monkeypatch)
    descriptor = json.loads((case.root / "qrs-workspace.json").read_bytes())
    source = "deployments/clock.py"
    (case.root / source).write_bytes(EXAMPLE.with_name("clock.py").read_bytes())
    descriptor["entries"]["hook"] = {"minute": {"source": source}}
    case.save("qrs-workspace.json", descriptor)
    sample = plan.model_dump(mode="json")
    sample["hook"] = "minute"
    sample["parameters"]["window"] = [
        sample["scope"][k] for k in ("start", "stop_entry", "exit_only", "end")
    ]
    path = case.save("clock.json", sample)
    case.call("register", path, bound=False)
    case.version = Path(case.call("freeze", path, bound=False)["directory"])
    return case, plan, resources, observation


def test_paper_clock_discards_queued_tick_when_permission_changes(
    tmp_path, monkeypatch
):
    """策略阻塞时先收两帧再停启。原授权期的时钟需求不得在恢复后生成买单。"""
    import os

    case, _, resources, observation = clock_case(tmp_path, monkeypatch)

    def send(op, **args):
        """使用真实控制连接，发出指令时不等待被挂起的子进程。"""
        return request(resources, case.version.name, op, **args)

    try:
        case.start()
        active = case.change("--mode", "ACTIVE", "--no-paused")
        pid = active["strategy_pid"]
        os.kill(pid, signal.SIGSTOP)
        try:
            for second in (0, 60):
                frame = observation(second)
                frame["quotes"][0]["bid"] = "99.95"
                assert send("feed", **frame)["busy"]
            revision = active["revision"]
            for mode in ("HALTED", "ACTIVE"):
                reply = send(
                    "control",
                    mode=mode,
                    paused=mode == "HALTED",
                    operator="desk",
                    expected=revision,
                    reason="test",
                )
                revision = reply["revision"]
        finally:
            os.kill(pid, signal.SIGCONT)
        end = case.ready()
        assert not end["written"] and end["feedback"][end["strategy"]]["input"] is None
        next_row = case.feed(observation(120, symbols=()))
        assert next_row["feedback"][end["strategy"]]["input"] is not None
        assert not next_row["pending"]
        case.finish()
    finally:
        if case.proc and case.proc.poll() is None:
            case.proc.terminate()
            case.proc.wait(timeout=15)


def test_paper_clock_waits_for_first_frame(tmp_path, monkeypatch):
    """模拟时钟只跟随显式帧。首次激活和重连都不能提前消耗下一次观察。"""
    case, plan, _, observation = clock_case(tmp_path, monkeypatch)
    key = f"sample-{int(plan.scope.start.timestamp()) // 60}"
    try:
        case.start()
        case.change("--mode", "ACTIVE", "--no-paused")
        time.sleep(0.35)
        initial = case.ready()
        assert initial["feedback"][initial["strategy"]]["input"] is None
        assert not initial["written"]

        frame = observation(0)
        frame["quotes"][0]["bid"] = "99.95"
        after = case.feed(frame)
        assert after["feedback"][after["strategy"]]["input"] == key
        assert after["written"] == 1 and len(after["pending"]) == 1
        assert not after["positions"]
        end = case.feed(observation(31, symbols=()))
        assert not end["pending"] and not end["positions"] and end["written"] == 2
        case.finish()
        case.start("resume")
        case.change("--mode", "ACTIVE", "--no-paused")
        time.sleep(0.35)
        assert case.ready()["written"] == 2
        last = case.feed(observation(60, symbols=()))
        assert last["feedback"][last["strategy"]]["input"] != key
        assert not last["pending"] and last["written"] == 2
        case.finish()
        replay = case.call("replay")
        assert replay["counts"]["Context"] == 2
        assert len(replay["events"][0]["actions"]) == 1
        assert replay["events"][-1]["actions"] == []
    finally:
        if case.proc and case.proc.poll() is None:
            case.proc.terminate()
            case.proc.wait(timeout=15)


def test_control_when_strategy_unavailable(tmp_path, monkeypatch):
    """已启动的账户能独立停单。缺少策略原件仍禁止解除限制或新建发送者。"""
    case, _, r, _ = prepared(tmp_path, monkeypatch)
    try:
        case.start()
        active = case.change("--mode", "ACTIVE", "--no-paused")
        source = case.version / "platform/qrs/execution/worker.py"
        held = tmp_path / "worker.py"
        source.rename(held)
        try:
            stopped = case.change("--mode", "HALTED", "--paused", "--all-stopped")
            assert stopped["pid"] == active["pid"] and stopped["all_stopped"]
            assert stopped["mode"] == "HALTED" and stopped["paused"]
            assert stopped["revision"] == active["revision"] + 1
            assert case.call("audit")["snapshot"]["all_stopped"]
            with pytest.raises(subprocess.CalledProcessError):
                case.change("--mode", "ACTIVE", "--no-paused", "--no-all-stopped")
            assert request(r, case.version.name, "status")["all_stopped"]
            manifest = case.version / "release.json"
            saved = manifest.read_bytes()
            try:
                data = json.loads(saved)
                data["resources"]["account"] = str(tmp_path / "other")
                manifest.write_text(json.dumps(data))
                with pytest.raises(subprocess.CalledProcessError):
                    case.call("control", stopped["revision"], "refuse", "--paused")
            finally:
                manifest.write_bytes(saved)
            assert case.call("status")["revision"] == stopped["revision"]
        finally:
            held.rename(source)
        case.finish()
    finally:
        if case.proc and case.proc.poll() is None:
            case.proc.terminate()
            case.proc.wait(timeout=15)


def test_switch_while_strategy_frozen(tmp_path, monkeypatch):
    """不可读候选保留原策略，随后换版不因原策略被挂起而阻塞人工控制。"""
    import os

    from typer import BadParameter

    case, _, r, _ = prepared(tmp_path, monkeypatch)
    target = case.freeze("next", day=1)
    try:
        row = case.start()
        assert row["paused"] and row["mode"] == "HALTED"
        send = dict(expected=row["revision"], operator="test")
        with pytest.raises(BadParameter, match="换版发布不可读"):
            request(r, case.version.name, "switch", release_target="f" * 64, **send)
        check = request(r, case.version.name, "status")
        assert check["strategy_pid"] == row["strategy_pid"]
        assert check["revision"] == row["revision"]
        os.kill(row["strategy_pid"], signal.SIGSTOP)
        before = time.monotonic()
        result = request(
            r, case.version.name, "switch", release_target=target.name, **send
        )
        wait = time.monotonic() - before
        case.version = target
        current = request(r, target.name, "status")
        assert current["pid"] == result["pid"] == row["pid"]
        assert current["paused"] and current["mode"] == "HALTED"
        assert current["strategy_pid"] != row["strategy_pid"]
        assert current["revision"] == row["revision"] + 1
        assert wait < 1.5
        case.ready()
        case.call("shutdown")
        assert case.proc.wait(timeout=15) == 0
    finally:
        if case.proc and case.proc.poll() is None:
            case.proc.terminate()
            case.proc.wait(timeout=20)


def test_opening_inventory_and_decision_state(tmp_path, monkeypatch):
    """从已知底仓与上次已确认的决策状态开始，重连后逐项核对原生仓位与计数。"""
    from qrs.execution.journal import as_bytes

    case, plan, _, frame = prepared(tmp_path, monkeypatch)
    raw = plan.model_dump(mode="json")
    raw["scope"]["base_symbols"] = ["ABC"]
    raw["scope"]["allow_stop_raise"] = True
    raw["simulation"]["inventory"] = {"ABC": [2, "101.25"]}
    raw["adopted"] = [
        dict(owner=plan.scope.strategy, symbol="ABC", role="base", quantity=2)
    ]
    with pytest.raises(ValueError, match="规则检查点"):
        Deployment.model_validate(raw)
    example = runpy.run_path(str(EXAMPLE.with_name("strategy.py")))
    raw["opening_rule"] = dict(example["Rule"]().dump_state(), decisions=7, nights=4)
    with pytest.raises(ValueError, match="逐仓归属"):
        Deployment.model_validate(dict(raw, adopted=[]))
    path = case.save("opening.json", raw)
    frozen = case.call("freeze", path, bound=False)
    case.version = Path(frozen["directory"])
    signals = (
        frame(1, "hold"),
        frame(2, "buy"),
        frame(3),
        frame(4),
        frame(5, "raise"),
        frame(6, "sell"),
        frame(7),
        frame(8),
        frame(9, "hold"),
    )
    signals[4]["input"]["decision"]["features"]["price"] = "96.00"
    source = case.root / "inputs.jsonl"
    source.write_bytes(b"".join(as_bytes(v) + b"\n" for v in signals))
    history = case.call("history", source)
    try:
        start = case.start()
        assert start["matched"] and start["mode"] == "HALTED"
        assert start["positions"] == {"ABC": 2} and Decimal(start["equity"]) == Decimal(
            "10202.50"
        )
        assert not start["written"]
        case.change("--mode", "ACTIVE", "--no-paused")
        actual = [case.feed(signals[0])]
        prior = case.change("--mode", "HALTED", "--paused")
        case.call("shutdown")
        assert case.proc.wait(timeout=15) == 0
        current = case.start("resume")
        assert prior["pid"] != current["pid"] and current["paused"]
        for key in ("holdings", "cash", "budget", "feedback", "positions"):
            assert prior[key] == current[key]
        case.change("--mode", "ACTIVE", "--no-paused")
        actual.extend(case.feed(row) for row in signals[1:])
        last = case.change("--mode", "HALTED", "--paused")
        case.call("shutdown")
        assert case.proc.wait(timeout=15) == 0
    finally:
        if case.proc and case.proc.poll() is None:
            case.proc.terminate()
            case.proc.wait(timeout=20)
    replay = case.call("replay")
    assert last["positions"] == {"ABC": 2} and not last["pending"]
    assert Decimal(last["cash"]) == Decimal("9997.96")
    assert Decimal(last["equity"]) == Decimal("10200.46")
    for frozen, live in zip(history["frames"], actual, strict=True):
        for key in (
            "cash",
            "equity",
            "budget",
            "positions",
            "fills",
            "fees",
            "feedback",
            "holdings",
        ):
            assert frozen["account"][key] == live[key], key
    callbacks = [x for step in history["frames"] for x in step["events"]]
    for left, right in zip(callbacks, replay["events"], strict=True):
        assert left["kind"] == right["kind"] and left["actions"] == right["actions"]
        assert left["state"]["rule"] == right["state"]["rule"]
        assert (
            left["state"]["positions"]["ABC.SMART"]
            == right["state"]["positions"]["ABC.SMART"]
            == 2
        )
    assert callbacks[-1]["state"]["rule"]["nights"] == 4
    assert callbacks[-1]["state"]["rule"]["decisions"] == 12
    assert any(item["state"]["rule"]["stop"] == "96.00" for item in callbacks)
    for row in (history["frames"][4]["account"], actual[4]):
        assert (
            len(row["pending"]) == 1
            and Decimal(row["pending"][0]["report"]["price"]) == 96
        )


@pytest.mark.parametrize(
    "stage, writes, held, protected, posted, unknown, cursor",
    [
        ("before_commit", 0, 0, 0, 0, 0, 0),
        ("before_wire", 0, 0, 0, 0, 1, 0),
        ("accepted", 1, 0, 0, 0, 1, 0),
        ("filled", 1, 1, 0, 0, 0, 1),
        ("protected", 2, 1, 1, 1, 1, 1),
        ("consumed", 2, 1, 1, 1, 0, 2),
        ("expiry", 1, 0, 0, 0, 0, 1),
    ],
)
def test_killed_account(
    tmp_path, monkeypatch, stage, writes, held, protected, posted, unknown, cursor
):
    """各处强杀都须先核清对侧，恢复后按原票补足保护，只推进一次策略。"""
    case, plan, r, frame = prepared(tmp_path, monkeypatch)

    def call(op="status", **params):
        """直接使用与命令行相同的本地协议。"""
        return request(r, case.version.name, op, **params)

    def wait():
        """以已加载及反馈水位为准。"""
        end = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < end:
            try:
                info = call()
            except ConnectionRefusedError:
                time.sleep(0.03)
                continue
            if (
                info["ready"]
                and not info["busy"]
                and all(f["total"] == f["consumed"] for f in info["feedback"].values())
            ):
                return info
            time.sleep(0.01)
        pytest.fail(log.read_text())

    log = tmp_path / "before.log"
    with (
        log.open("w") as stream,
        subprocess.Popen(
            [
                sys.executable,
                "-IB",
                HERE.with_name("kill_account.py"),
                case.root,
                case.version,
                stage,
            ],
            env=case.env,
            cwd=case.root,
            stdout=stream,
            stderr=stream,
        ) as proc,
    ):
        try:
            info = wait()
            call(
                "control",
                mode="ACTIVE",
                paused=False,
                reason="test",
                operator="sample",
                expected=info["revision"],
            )
            try:
                call("feed", **frame(1, "buy"))
                if held:
                    assert wait()["written"] == 1
                    call("feed", **frame(2))
                if stage == "expiry":
                    assert wait()["written"] == 1
                    for second, count in [(31, 1), (32, 1), (33, 2), (36, 2), (37, 3)]:
                        call("feed", at=frame(second)["at"], quotes=[])
                        info = wait()
                        assert info["pending"][0]["expiry_failures"] == count
                        assert info["written"] == 1 and info["mode"] == "ACTIVE"
            except (EOFError, ConnectionResetError):
                pass
            assert (
                proc.wait(timeout=15) == -signal.SIGKILL
                and "BOUNDARY " + stage in log.read_text()
            )
        finally:
            if proc.poll() is None:
                proc.kill()
    assert disconnected(plan, r) == (
        writes,
        {"XYZ": 1} if held else {},
        protected,
        {"XYZ": 1} if posted else {},
        unknown,
        cursor,
    )
    log = tmp_path / "after.log"
    with (
        log.open("w") as stream,
        subprocess.Popen(
            [
                *case.entry,
                "start",
                case.version,
                case.version.name,
                "resume",
                "--sandbox",
                case.root,
            ],
            env=case.env,
            cwd=case.root,
            stdout=stream,
            stderr=stream,
        ) as proc,
    ):
        try:
            info = wait()
            assert info["matched"] and all(not o["unknown"] for o in info["pending"])
            assert info["fills"] == info["fees"] == held
            if held:
                assert (
                    info["holdings"][0]["confirmed"] == 1 and len(info["pending"]) == 2
                )
            else:
                assert not info["positions"] and len(info["pending"]) == writes
                assert Decimal(info["budget"]["reserved"]) == 201 * writes
            restored = Journal(r.ledger, readonly=True)
            try:
                after = Ledger(restored)
                assert (
                    after.feedback[plan.scope.strategy].state["rule"]["receipts"]
                    == held
                )
                assert (
                    sum(o.initial.kind == "stop" for o in after.orders.values()) == held
                )
                assert len(after.inputs) == int(stage != "before_commit")
            finally:
                restored.close()
            (tmp_path / "after.json").write_text(json.dumps(info))
            if stage == "expiry":
                assert info["mode"] == "HALTED" and info["written"] == 1
                order = info["pending"][0]
                assert (
                    order["expiry_failures"] == 3 and order["retry_cancel_at"] is None
                )
                call("feed", at=frame(80)["at"], quotes=[])
                assert wait()["written"] == 1
                call(
                    "cancel",
                    ref=order["ref"],
                    operator="desk",
                    expected=info["revision"],
                    expires_at=frame(95)["at"],
                    action="resolved",
                )
                info = wait()
                assert (
                    info["mode"] == "HALTED"
                    and not info["pending"]
                    and info["written"] == 2
                )
                assert info["fills"] == 0 and Decimal(info["budget"]["reserved"]) == 0
            call(
                "control",
                mode="HALTED",
                paused=True,
                all_stopped=True,
                reason="end",
                operator="sample",
                expected=info["revision"],
            )
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(10)
    assert proc.returncode == 0, log.read_text()
