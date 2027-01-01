"""验证换日、强杀、人工交易和留仓换策略。仅操作本次启动的隔离账户及其直接子进程。"""

import os
import signal
from decimal import Decimal
from pathlib import Path

from run import FIRST, SECOND, exit_one, observation


def terminate_strategy(c):
    """从本次账户回执读取策略进程，再按内核进程句柄和实际父进程核验身份。"""
    pid = c.state["strategy_pid"]
    fd = os.pidfd_open(pid)
    try:
        assert c.proc.poll() is None and c.proc.pid == c.state["pid"]
        fields = Path(f"/proc/{pid}/status").read_text().splitlines()
        assert (
            int(next(row.split()[1] for row in fields if row.startswith("PPid:")))
            == c.proc.pid
        )
        signal.pidfd_send_signal(fd, signal.SIGKILL)
    finally:
        os.close(fd)
    return pid


def positions(row):
    """以明确归属和已确认原票验收，不把待处理的修改算成有效保护。"""
    return {
        (p["owner"], p["symbol"]): (p["quantity"], p["confirmed"], p["gap"])
        for p in row["holdings"]
    }


def continuity(c):
    """先中断一次策略和一次账户，保留两份不同归属的仓位跨日，最后人工全部退出。"""
    original = c.freeze("first")
    other = c.freeze("other", SECOND, symbol="ABC")
    tomorrow = c.freeze("next_day", day=1)
    later = c.freeze("late_receipts", SECOND, day=1, symbol="ABC")
    c.version = original
    c.start()
    c.change("--mode", "ACTIVE", "--no-paused")
    d = c.feed(observation(1, "buy"))
    assert Decimal(d["budget"]["reserved"]) == 201 and d["written"] == 1
    stopped = terminate_strategy(c)
    d = c.feed(observation(2))
    primary = (FIRST, "XYZ")
    second = (SECOND, "ABC")
    assert d["strategy_pid"] != stopped and d["written"] == 2
    assert positions(d) == {primary: (1, 1, 0)}
    c.change("--mode", "HALTED", "--paused", "--all-stopped")
    d = c.feed(observation(3))
    assert d["written"] == 2 and positions(d) == {primary: (2, 1, 1)}
    before = c.proc.pid
    c.proc.kill()
    assert c.proc.wait(timeout=10) == -signal.SIGKILL
    d = c.start("resume")
    assert d["mode"] == "HALTED" and d["paused"] and d["all_stopped"]
    assert (
        d["pid"] != before
        and d["written"] == 2
        and positions(d) == {primary: (2, 1, 1)}
    )
    sender = d["pid"]
    d = c.change("--no-all-stopped")
    assert d["mode"] == "HALTED" and d["paused"] and d["written"] == 3
    assert positions(d) == {primary: (2, 2, 0)}
    c.change("--mode", "REDUCE_ONLY", "--no-paused")
    d = c.feed(observation(4, "close"))
    assert d["feedback"][FIRST]["total"] == d["feedback"][FIRST]["consumed"]
    d = c.feed(observation(5, "add"))
    assert d["mode"] == "REDUCE_ONLY" and d["written"] == 3
    c.change("--mode", "HALTED", "--paused")
    d = c.switch(other)
    assert d["pid"] == sender and positions(d) == {primary: (2, 2, 0)}
    assert Decimal(d["budget"]["spent"]) == 200
    c.change("--mode", "ACTIVE", "--no-paused")
    both = ("XYZ", "ABC")
    c.feed(observation(6, "buy", both))
    d = c.feed(observation(7, symbols=both))
    assert positions(d) == {primary: (2, 2, 0), second: (1, 1, 0)}
    assert Decimal(d["budget"]["spent"]) == 300
    d = c.change("--mode", "HALTED", "--paused")
    trim = c.save("manual.json", exit_one("trim", "XYZ", 7))
    c.call("manual", d["revision"], FIRST, trim)
    d = c.feed(observation(8, symbols=both))
    held = {primary: (1, 1, 0), second: (1, 1, 0)}
    assert d["mode"] == "HALTED" and positions(d) == held
    assert Decimal(d["settled"]) == Decimal("9699.96")
    assert Decimal(d["cash"]) - Decimal(d["settled"]) == 99
    tickets = {p["owner"]: p["ticket"] for p in d["pending"]}
    assert len(tickets) == 2 and len(set(tickets.values())) == 2
    d = c.switch(tomorrow)
    assert (
        d["pid"] == sender
        and positions(d) == held
        and Decimal(d["budget"]["spent"]) == 0
    )
    assert {p["owner"]: p["ticket"] for p in d["pending"]} == tickets
    c.change("--mode", "REDUCE_ONLY", "--no-paused")
    d = c.feed(observation(86401, "hold", both))
    assert d["pid"] == sender and positions(d) == held
    assert Decimal(d["settled"]) == Decimal(d["cash"]) == Decimal("9798.96")
    d = c.change("--mode", "HALTED", "--paused")
    sales = c.save(
        "exit.json",
        [
            dict(owner=owner, order=exit_one("exit-" + symbol, symbol, 86401))
            for owner, symbol in held
        ],
    )
    c.call("liquidate", d["revision"], sales)
    d = c.feed(observation(86402, symbols=both))
    assert not d["positions"] and not d["pending"] and d["mode"] == "HALTED"
    assert d["fills"] == d["fees"] == 6 and Decimal(d["cash"]) == Decimal("9996.94")
    assert Decimal(d["settled"]) == Decimal("9798.94")
    d = c.change("--no-paused")
    pending = d["feedback"][SECOND]
    assert pending["consumed"] < pending["total"]
    d = c.change("--paused")
    d = c.switch(later)
    assert d["pid"] == sender and d["feedback"][SECOND] == pending
    c.change("--no-paused")
    d = c.feed(observation(86403, "hold", both))
    assert d["mode"] == "HALTED" and d["written"] == 11
    assert all(f["consumed"] == f["total"] for f in d["feedback"].values())
    end = c.finish()
    receipts = {}
    for folder in (original, other, tomorrow, later):
        c.version = folder
        replay = c.call("replay")
        receipts[folder.name] = replay["counts"]
        assert any(e["kind"] == "Context" for e in replay["events"])
        if folder == tomorrow:
            state = replay["events"][-1]["state"]["rule"]
            assert state["filled"] == 0 and state["nights"] == 1
        if folder == later:
            state = replay["events"][-1]["state"]["rule"]
            assert state["filled"] == 0 and state["receipts"] == 2
            assert Decimal(state["fees"]) == Decimal(".02")
    return dict(
        sender=sender,
        previous=before,
        orders=end["written"],
        cash=end["cash"],
        holdings=end["positions"],
        feedback=end["feedback"],
        replay=receipts,
    )
