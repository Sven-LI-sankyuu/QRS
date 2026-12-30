"""同日带保护交接的拒绝条件。使用隔离的停单日志、交易日历和真实事件链。"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from qrs.brokers.risk.stop import KillSwitchStore, control_chain
from qrs.deployment.controls.protected_handoff import (
    protected_positions,
    require_tail,
    reviewed_parameters,
    verify_stop,
)
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.deployment.definition.manifest import DeploymentManifest
from qrs.storage.event_journal import EventJournal


@pytest.mark.parametrize(
    "change",
    ["original", "latest", "unrelated", "wrong_ticket", "quantity", "price", "owner"],
)
def test_same_ticket_stop_after_fills(change):
    """同票增量的原生引用仍为首单。每次改量均须归属同张票且券商数量等于全部持仓。"""
    terms = dict(
        symbol="TEST",
        side="sell",
        quantity="337",
        order_type="stop",
        stop_price="5.19",
        time_in_force="gtc",
    )
    local = dict(
        terms,
        client_order_id="add-2",
        original_client_id="first",
        replaces_order_id="1:2" if change == "wrong_ticket" else "1:3",
        reduce_only=True,
    )
    status = dict(order_id="1:3", state="open", broker_status="PreSubmitted")
    done = dict(first="1:9" if change == "owner" else "1:3")
    done.update({"add-1": "1:3", "add-2": "1:3"})
    checkpoint = dict(
        variables=dict(pos_data={"TEST.SMART": 337}),
        tickets={"1:3": dict(status, request=local)},
        instructions=dict(done=done),
    )
    observed = dict(
        terms,
        client_order_id={"latest": "add-2", "unrelated": "other"}.get(change, "first"),
    )
    if change == "quantity":
        observed["quantity"] = "200"
    if change == "price":
        observed["stop_price"] = "5.18"
    snapshot = dict(
        positions_complete=True,
        account=dict(account_id="paper"),
        positions=[dict(symbol="TEST", quantity="337")],
        open_orders=[dict(status, request=observed)],
    )
    if change == "original":
        result = protected_positions(checkpoint, snapshot, "paper", {}, cycle=True)
        assert Decimal(result["TEST"]) == 337
    else:
        with pytest.raises(ValueError, match="保护单与原票"):
            protected_positions(checkpoint, snapshot, "paper", {}, cycle=True)


def test_control_chain_preserves_stop_and_invalidates_reductions(tmp_path):
    """跨实例追加否决会让已准备的减仓失效。解除后重新停单按新原因核验。"""
    path = tmp_path / "controls.db"
    switch = KillSwitchStore(path)
    first = switch.halt("strategy_runtime_failed:RuntimeError")
    other = KillSwitchStore(path)
    other.halt("strategy_session_stopping")
    assert switch.status() == first
    ticket = (switch.epoch, switch.sequence())
    with closing(sqlite3.connect(path)) as db:
        verify_stop(db, 2)
        other.halt("人工暂停", operator="operator", explicit=True)
        with pytest.raises(PermissionError, match="control_changed"):
            switch.permit(ticket, reduction=True)
        with pytest.raises(ValueError, match="未授权"):
            verify_stop(db, 3)
        other.resume(confirm=True, operator="review")
        second = other.halt("strategy_runtime_failed:ValueError")
        assert second == switch.status() and second != first
        verify_stop(db, 5)
        db.execute("DELETE FROM deployment_kill_switch_events WHERE sequence=4")
        with pytest.raises(ValueError, match="不连续"):
            control_chain(db)


def test_complete_tail_rejects_other_event(tmp_path):
    """任何种类的后继都作废原凭证，包括同类查询看不到的输入。"""
    identity = JournalIdentity(
        deployment_id="example",
        release_id="old",
        strategy_id="sample",
        created_at=datetime.now(UTC),
    )
    ledger = EventJournal(identity, tmp_path)
    end = ledger.append("shutdown_repair", {"state": "verified"})
    reader = EventJournal(identity, tmp_path, readonly=True)
    require_tail(reader, end.sequence, end.digest)
    ledger.append("deployment_input", {"event_id": "later"})
    assert reader.latest_event("shutdown_repair").digest == end.digest
    with pytest.raises(ValueError, match="后继"):
        require_tail(reader, end.sequence, end.digest)


def test_explicit_window_bound_to_early_close():
    """仅接受同一交易日精确收盘时间，风控与预算不得随入场时间改变。"""
    close = datetime(2026, 12, 24, 18, tzinfo=UTC)
    start = close - timedelta(hours=1)
    from types import SimpleNamespace

    source = DeploymentManifest.model_construct(
        deployment_id="example",
        release_id="old",
        environment="paper",
        strategy_parameters=dict(entry_window_minutes=60, capital_fraction=0.1),
        execution_policy=SimpleNamespace(
            authorization_expires_at=close + timedelta(minutes=30)
        ),
    )

    def changed(**kwargs):
        """只改变列出的字段。"""
        return source.model_copy(
            update=dict(
                release_id="target",
                strategy_parameters={**source.strategy_parameters, **kwargs},
            )
        )

    window = dict(session="2026-12-24", before=60, after=210)
    extended = changed(entry_window_minutes=210)
    reviewed_parameters(source, changed(), None, start)
    reviewed_parameters(source, extended, window, start)
    for candidate, approval, at in [
        (extended, None, start),
        (extended, window, close),
        (extended, {**window, "before": 90}, start),
        (changed(entry_window_minutes=390), window, start),
        (changed(entry_window_minutes=210, capital_fraction=0.3), window, start),
    ]:
        with pytest.raises(ValueError):
            reviewed_parameters(source, candidate, approval, at)
