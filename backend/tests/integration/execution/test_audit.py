"""从已提交原件独立追查写出、未决、等待和回报消费，不能由受理推算逐笔。"""

from datetime import timedelta
from time import monotonic_ns

import pytest

from qrs.execution.audit import Audit, review

from .test_account import T, ask, event, fill, opened, permit, status, top


def test_unknown_wire_and_recovery(tmp_path):
    """意图已持久，响应丢失，另一台机器回读时不拼接两个单调时钟。"""
    path = tmp_path / "account.journal"
    a = opened(path)
    a.record("evidence", operation="claim", boot="A")
    a.commit()
    with pytest.raises(PermissionError):
        Audit(a.store)

    def fail(c, gate, wire):
        """连接不提供完整的写出证据。"""
        gate()
        raise TimeoutError("lost")

    original = a.transport.write
    a.transport.write = fail
    ask(a)
    data = review(path, details=True)
    group = data["actions"]["r1"]["strategy"]
    assert group["total"] == group["wire_unverified"] == group["unresolved"] == 1
    assert not group["written"] and not group["unwritten"]
    assert not data["executions"] and data["snapshot"]["budget"]["reserved"] == 201
    a.record("restored", boot="B")
    a.transport.write = original
    buy = a.orders["buy1"].initial
    event(a, status(buy, "filled", 2))
    assert not review(path)["snapshot"]["fills"]
    event(a, fill(buy, qty=2))
    (stop,) = a.transport.sent
    event(a, status(stop))
    after = review(path, details=True)
    assert after["actions"]["r1"]["strategy"]["unresolved"] == 0
    assert after["actions"]["r1"]["strategy"]["wire_unverified"] == 1
    assert after["fills"]["r1"]["write_to_fill"]["unverified"] == 1
    assert after["fills"]["r1"]["fill_to_consumed"]["unverified"] == 1
    assert after["protection"]["outcomes"] == {"covered": 1}
    assert after["snapshot"]["unpriced_fees"] == ["buy1.1"]
    a.store.close()


def test_conflict_reopens_canceled_ticket(tmp_path):
    """回读冲突后的旧撤单仍须占用原额度，直到终态和实际逐笔都已核实。"""
    path = tmp_path / "account.journal"
    a = opened(path)
    try:
        assert not ask(a)
        (buy,) = a.transport.sent
        event(a, status(buy, "canceled"))
        assert review(path)["snapshot"]["budget"]["reserved"] == 0
        a.await_report(buy.ref, {"status": "Filled"}, T, required="filled")
        a.mismatch("ibkr_order_conflict", {"ns": a.ns})
        waiting = review(path, details=True)
        assert waiting["orders"] == {"confirming": 1}
        assert waiting["tickets"][buy.ref]["confirming"]
        assert not waiting["tickets"][buy.ref]["settled"]
        assert waiting["snapshot"]["mode"] == "HALTED"
        assert waiting["snapshot"]["budget"]["reserved"] == 201
        event(a, status(buy, "filled", 2))
        assert review(path)["snapshot"]["budget"]["reserved"] == 201
        event(a, fill(buy, qty=2))
        stop = a.transport.sent[-1]
        event(a, status(stop))
        result = review(path, details=True)
        assert result["orders"] == {"filled": 1, "working": 1}
        assert result["tickets"][buy.ref]["settled"]
        assert result["snapshot"]["holdings"][0]["confirmed"] == 2
        assert result["snapshot"]["mode"] == "HALTED"
    finally:
        a.store.close()


@pytest.mark.parametrize("fulfilled", [False, True])
def test_pending_recheck_survives_halt(tmp_path, fulfilled):
    """在停单的第一次提交后重开，核对首次失效时点、旧反馈和同票恢复。"""
    from qrs.execution.account import Account
    from qrs.execution.journal import Journal

    path = tmp_path / "account.journal"
    a = opened(path)
    try:
        assert not ask(a)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 2), fill(buy, qty=2))
        stop = a.transport.sent[-1]
        event(a, status(stop))
        before = len(a.feedback["alpha"].items)
        at = T + timedelta(seconds=1)
        a.transport.now = at
        a.mark()
        a.await_report(stop.ref, {"status": "WarnState"}, at, required="terms")
        a.mismatch("ibkr_order_warning", {"ns": a.ns})
        a.store.close()
        a = Account(Journal(path), a.transport.clock, a.transport)
        a.prepare(a.scope, a.release)
        assert a.mode == "HALTED" and a.orders[stop.ref].confirming
        assert a.positions["alpha", "XYZ"].gap_at == at
        assert a.amounts("alpha", "XYZ") == (2, 0)
        if fulfilled:
            a.await_report(stop.ref, {"status": "Filled"}, at, required="filled")
            a.await_report(stop.ref, {"status": "WarnState"}, at, required="terms")
        later = T + timedelta(seconds=3)
        event(a, status(stop, at=later), at=later)
        assert len(a.feedback["alpha"].items) == before
        if fulfilled:
            assert a.amounts("alpha", "XYZ") == (2, 0)
            event(a, status(stop, "filled", 2, at=later), fill(stop, qty=2, at=later))
            assert not a.net()
        else:
            assert a.amounts("alpha", "XYZ") == (2, 2)
        assert len(a.transport.sent) == 2 and a.mode == "HALTED"
        result = review(path, details=True)
        assert not result["tickets"][stop.ref]["confirming"]
        assert result["gaps"][-1]["elapsed_s"] == 2
    finally:
        a.store.close()


def test_separate_protection_and_flat_times(tmp_path):
    """入场到受保需两秒。止损终态与卖出逐笔同批，平仓核清耗时零。"""
    path = tmp_path / "account.journal"
    a = opened(path)
    try:
        assert not ask(a)
        (buy,) = a.transport.sent
        event(a, status(buy, "filled", 2), fill(buy, qty=2))
        stop = a.transport.sent[-1]
        covered = T + timedelta(seconds=2)
        event(a, status(stop, at=covered), at=covered)
        closed = covered + timedelta(seconds=1)
        event(
            a,
            status(stop, "filled", 2, closed),
            fill(stop, qty=2, at=closed),
            at=closed,
        )

        report = review(path, details=True)
        stats = review(path)["protection"]
        assert stats == report["protection"]
        assert stats["outcomes"] == {"covered": 1, "flat": 1}
        assert stats["elapsed_s"]["p50"] == stats["ms"]["p50"] == 0
        timing = stats["timing_by_outcome"]
        assert set(timing) == {"covered", "flat"}
        assert timing["covered"]["elapsed_s"]["p50"] == 2
        assert timing["covered"]["ms"]["p50"] == report["gaps"][0]["ms"] > 0
        assert timing["flat"]["ms"]["p50"] == timing["flat"]["elapsed_s"]["p50"] == 0
        assert stats["uncovered"] == stats["still_open"] == 0
    finally:
        a.store.close()


def test_protection_times_across_boot(tmp_path):
    """跨主机重启只按已核实的业务时刻计秒，保留未结束区间和单调计时的缺证。"""
    path = tmp_path / "account.journal"
    a = opened(path)
    try:
        a.record("evidence", operation="claim", boot="A")
        assert not ask(a)
        (buy,) = a.transport.sent
        assert review(path)["protection"]["timing_by_outcome"] == {}
        event(a, status(buy, "filled", 2), fill(buy, qty=2))
        stop = a.transport.sent[-1]
        pending = review(path)["protection"]
        unknown = {"count": 0, "unverified": 1}
        assert pending["still_open"] == 1 and pending["uncovered"] == 2
        assert pending["timing_by_outcome"] == {
            "open": {"ms": unknown, "elapsed_s": unknown}
        }

        a.record("restored", boot="B")
        at = T + timedelta(seconds=3)
        event(a, status(stop, at=at), at=at)
        timing = review(path)["protection"]["timing_by_outcome"]
        assert set(timing) == {"covered"}
        assert timing["covered"]["ms"] == unknown
        assert timing["covered"]["elapsed_s"]["p50"] == 3
    finally:
        a.store.close()


def test_clock_and_pending_protection(tmp_path):
    """受理后停单，原仓成交并出现缺口。等待十秒后解除禁写，不重置起点。"""
    path = tmp_path / "account.journal"
    a = opened(path)
    a.record("evidence", operation="claim", boot="A")
    ask(a)
    (buy,) = a.transport.sent
    permit(a, mode="HALTED", all_stopped=True)
    event(a, status(buy, "filled", 2), fill(buy, qty=2))
    data = review(path, details=True)
    assert data["protection"]["uncovered"] == 2
    assert data["protection"]["waits"] == {"all_stopped": 1}
    at = T + timedelta(seconds=10)
    event(a, top(at), at=at)
    permit(a, all_stopped=False)
    event(a)
    stop = a.transport.sent[-1]
    event(a, status(stop, at=at))
    permit(a, paused=True)
    assert ask(a, ref="blocked", qty=1, symbol="ABC")
    after = review(path, details=True)
    item = after["gaps"][0]
    assert item["elapsed_s"] == 10 and not item["remaining"] and item["peak"] == 2
    assert after["actions"]["r1"]["strategy"]["unwritten"] == 1
    p = after["attempts"][stop.action]
    assert p["t0"] == item["start"] and p["ready"] > p["t0"]
    assert p["ms"]["start_to_write"] > p["ms"]["ready_to_write"] > 0
    assert p["ms"]["write_to_confirmation"] > 0 and p["t4"] < monotonic_ns()
    assert p["committed"] <= p["checked"] <= p["t4"]
    a.store.close()
