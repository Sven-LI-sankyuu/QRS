"""验证券商运行时、远程对账、恢复和分钟交付。"""

from __future__ import annotations

import json
import sqlite3
import zlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from support.trading_intents import _intent, _limits

from qrs.brokers.accounts.broker_reconciliation import (
    ExpectedBrokerLedger,
    ExpectedBrokerOrder,
    reconcile_broker_snapshot,
)
from qrs.brokers.adapters.ibkr.ibkr_minute_bars import (
    IbkrFiveSecondBar,
    IbkrMinuteBarAggregator,
)
from qrs.brokers.adapters.ibkr.vnpy_order_execution import build_ibkr_order
from qrs.brokers.risk.budgets import BrokerAccountRiskControls
from qrs.brokers.risk.intent_checks import (
    RuntimeRiskState,
    evaluate_trading_intent,
)
from qrs.deployment.definition.deployments import JournalIdentity
from qrs.storage.event_journal import EventJournal, StoredTradingEvent, _event_digest


def _run() -> JournalIdentity:
    """绑定测试日志的部署与冻结发布。"""
    return JournalIdentity(
        deployment_id="paper-test",
        release_id="v1",
        strategy_id="test_strategy",
        created_at=datetime(2026, 10, 21, tzinfo=UTC),
    )


def _snapshot(
    *,
    positions: dict[int, float] | None = None,
    orders: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """构建满足完整快照合同的最小 IBKR 事实。"""
    return {
        "schema_version": "ibkr-snapshot-1.0",
        "state": "DISARMED",
        "environment": "paper",
        "account_digest": "1" * 20,
        "completed_at": "2026-10-21T00:00:00+00:00",
        "account": {
            "currency": "USD",
            "equity": 1_000_000,
            "available_funds": 999_000,
        },
        "positions": [
            {
                "contract": {"conId": con_id, "symbol": f"S{con_id}"},
                "quantity": quantity,
                "average_cost": 1,
            }
            for con_id, quantity in (positions or {}).items()
        ],
        "open_orders": orders or [],
        "executions": [],
    }


def test_risk_rejects_full_intent_without_scaling() -> None:
    """超过单笔绝对金额时应完整拒绝，碎股合法时应接受。"""
    now = datetime(2026, 10, 21, tzinfo=UTC)
    state = RuntimeRiskState(
        virtual_cash=100,
        quote_price=4,
        quote_observed_at=now,
    )
    rejected = evaluate_trading_intent(_intent(quantity=2), _limits(), state, now)
    assert not rejected.accepted
    assert rejected.reason == "max_order_notional"
    accepted = evaluate_trading_intent(
        _intent(quantity=0.75), _limits(fractional=True), state, now
    )
    assert accepted.accepted
    assert accepted.order_notional == 3


def test_account_risk_requires_explicit_funding_and_drawdown_budget() -> None:
    """整账户控制应区分现金、自动换汇、融资余额和超额回撤。"""
    now = datetime(2026, 10, 21, tzinfo=UTC)
    controls = BrokerAccountRiskControls(
        funding_policy="settled_cash_only",
        max_account_gross_exposure_fraction=1,
        max_account_position_fraction=0.3,
        max_account_daily_loss_fraction=0.02,
        max_account_drawdown_fraction=0.05,
        minimum_available_funds=10,
    )
    limits = _limits().model_copy(update={"account_controls": controls})
    state = RuntimeRiskState(
        virtual_cash=100,
        quote_price=4,
        quote_observed_at=now,
        settled_cash=1,
        available_funds=1_000,
        account_equity=1_000,
        account_gross_exposure=500,
        account_position_value=0,
        account_session_start_equity=1_000,
        account_peak_equity=1_000,
    )
    cash_blocked = evaluate_trading_intent(_intent(), limits, state, now)
    assert cash_blocked.reason == "settled_cash"
    auto_fx = controls.model_copy(
        update={"funding_policy": "ibkr_auto_fx", "max_auto_fx_notional": 5}
    )
    allowed = evaluate_trading_intent(
        _intent(),
        limits.model_copy(update={"account_controls": auto_fx}),
        state,
        now,
    )
    assert allowed.accepted
    limited_auto_fx = controls.model_copy(
        update={"funding_policy": "ibkr_auto_fx", "max_auto_fx_notional": 2}
    )
    limited = evaluate_trading_intent(
        _intent(),
        limits.model_copy(update={"account_controls": limited_auto_fx}),
        state,
        now,
    )
    assert limited.reason == "max_auto_fx_notional"
    unlimited_auto_fx = controls.model_copy(
        update={"funding_policy": "ibkr_auto_fx", "max_auto_fx_notional": None}
    )
    unlimited = evaluate_trading_intent(
        _intent(),
        limits.model_copy(update={"account_controls": unlimited_auto_fx}),
        state,
        now,
    )
    assert unlimited.accepted
    negative_cash = evaluate_trading_intent(
        _intent(),
        limits.model_copy(update={"account_controls": unlimited_auto_fx}),
        state.model_copy(update={"settled_cash": -2}),
        now,
    )
    assert negative_cash.reason == "negative_settled_cash"
    drawdown = state.model_copy(update={"account_equity": 940})
    stopped = evaluate_trading_intent(
        _intent(),
        limits.model_copy(update={"account_controls": auto_fx}),
        drawdown,
        now,
    )
    assert stopped.reason == "max_account_daily_loss"


def test_reconciliation_keeps_remote_and_expected_ledgers() -> None:
    """持仓或活动订单差异应结构化暴露并进入 degraded。"""
    order = {
        "client_id": 7,
        "order_id": 10,
        "order_ref": "unknown-order",
        "contract": {"conId": 1001},
        "action": "BUY",
        "quantity": 1,
    }
    report = reconcile_broker_snapshot(
        _snapshot(positions={1001: 0.5}, orders=[order]),
        ExpectedBrokerLedger(
            positions={1001: 1},
            active_orders=[
                ExpectedBrokerOrder(
                    intent_id="expected-order",
                    con_id=1001,
                    side="BUY",
                    quantity=1,
                )
            ],
        ),
        cash_absolute_tolerance=1,
        cash_relative_tolerance=1e-6,
    )
    assert report.status == "degraded"
    assert report.broker_positions == {1001: 0.5}
    assert report.expected_positions == {1001: 1}
    assert {row.category for row in report.differences} == {"position", "order"}


def test_state_store_replays_and_detects_corruption(tmp_path: Path) -> None:
    """摘要链应支持重放，并在事件被修改时正确失败。"""
    store = EventJournal(_run(), tmp_path / "v1")
    first = store.append("runtime_state", {"state": "DISARMED"}, event_id="one")
    second = store.append("runtime_state", {"state": "READY"}, event_id="two")
    assert [row.event_id for row in store.load_events()] == ["one", "two"]
    assert first.digest == second.previous_digest
    with sqlite3.connect(store.database_path) as connection:
        payload = zlib.compress(b'{"state":"ARMED"}')
        connection.execute(
            "UPDATE events SET payload = ? WHERE sequence = 2", (payload,)
        )
    with pytest.raises(RuntimeError, match="摘要校验失败"):
        store.load_events()


def test_state_store_uses_single_compressed_database(tmp_path: Path) -> None:
    """新 Run 应使用固定数量文件，并压缩重复的大事件正文。"""
    store = EventJournal(_run(), tmp_path / "v1")
    payload = {"bars": [{"symbol": "AAA", "values": "x" * 20_000}]}
    for index in range(100):
        store.append("strategy_input", payload, event_id=f"large-{index}")
    assert store.database_path.exists()
    assert not store.events_directory.exists()
    files = [path for path in store.run_directory.iterdir() if path.is_file()]
    assert len(files) <= 5
    assert store.database_path.stat().st_size < 1_000_000
    reopened = EventJournal(_run(), tmp_path / "v1", readonly=True)
    assert len(reopened.load_events()) == 100


def test_state_store_requires_offline_conversion(tmp_path: Path) -> None:
    """旧运行原件必须显式转换才能进入现行日志。"""
    config = _run()
    run = tmp_path / config.release_id
    events = run / "events"
    events.mkdir(parents=True)
    (run / "run.json").write_text(
        json.dumps(config.model_dump(mode="json")), encoding="utf-8"
    )
    values = {
        "sequence": 1,
        "event_id": "legacy-one",
        "kind": "runtime_state",
        "recorded_at": datetime(2026, 10, 21, tzinfo=UTC),
        "payload": {"state": "READY"},
        "previous_digest": None,
        "digest": "0" * 64,
    }
    event = StoredTradingEvent.model_validate(values)
    digest = _event_digest(event.model_dump(mode="json", exclude={"digest"}))
    event = event.model_copy(update={"digest": digest})
    (events / "00000000000000000001.json").write_text(
        event.model_dump_json(), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="离线转换"):
        EventJournal(config, run, readonly=True)
    assert not (run / "events.sqlite3").exists()


def test_ibkr_order_preserves_identity_and_rejects_fractional_quantity() -> None:
    """IBKR 转换必须保留 orderRef，并在发送前拒绝 TWS API 碎股。"""
    from qrs.brokers.contracts import BrokerOrderRequest

    intent = BrokerOrderRequest(
        client_order_id="sample-1",
        symbol="SAMPLE",
        side="buy",
        quantity=1,
        order_type="market",
    )
    order = build_ibkr_order(intent, "DU123", 10, 7)
    assert order.orderRef == intent.client_order_id
    assert order.totalQuantity == Decimal("1.0")
    assert order.tif == "DAY"
    assert order.action == "BUY"
    with pytest.raises(ValueError, match="不支持碎股"):
        build_ibkr_order(
            intent.model_copy(update={"quantity": Decimal("0.75")}), "DU123", 11, 7
        )


def test_reconciliation_accepts_exact_order_reference() -> None:
    """活动订单的稳定 orderRef 与字段完全一致时应通过对账。"""
    expected = ExpectedBrokerOrder(
        intent_id="a" * 64,
        con_id=1001,
        side="BUY",
        quantity=0.75,
    )
    order = {
        "client_id": 7,
        "order_id": 10,
        "order_ref": expected.intent_id,
        "contract": {"conId": 1001},
        "action": "BUY",
        "quantity": 0.75,
    }
    report = reconcile_broker_snapshot(
        _snapshot(orders=[order]),
        ExpectedBrokerLedger(active_orders=[expected]),
        cash_absolute_tolerance=1,
        cash_relative_tolerance=1e-6,
    )
    assert report.status == "reconciled"
    assert report.differences == []


def test_ibkr_five_second_bars_form_only_complete_minute() -> None:
    """十二个连续五秒事实应形成一个完整且数值正确的分钟 Bar。"""
    aggregator = IbkrMinuteBarAggregator()
    start = datetime(2026, 10, 20, 19, 0, tzinfo=UTC)
    for offset in range(0, 60, 5):
        completed = aggregator.add(
            IbkrFiveSecondBar(
                con_id=1001,
                instrument_id="AAA.SMART",
                started_at=start + timedelta(seconds=offset),
                open=10 + offset / 100,
                high=10.2 + offset / 100,
                low=9.8 + offset / 100,
                close=10.1 + offset / 100,
                volume=100,
                wap=10,
                count=2,
            )
        )
        if offset < 55:
            assert completed is None
    assert completed is not None
    assert completed.started_at == start
    assert completed.ended_at == start + timedelta(minutes=1)
    assert completed.volume == 1200
    assert completed.transactions == 24


def test_ibkr_minute_gap_fails_after_initial_warmup() -> None:
    """预热完成后的五秒缺口必须失败，不能发布残缺分钟。"""
    aggregator = IbkrMinuteBarAggregator()
    start = datetime(2026, 10, 20, 19, 0, tzinfo=UTC)
    for offset in range(0, 55, 5):
        aggregator.add(
            IbkrFiveSecondBar(
                con_id=1001,
                instrument_id="AAA.SMART",
                started_at=start + timedelta(seconds=offset),
                open=10,
                high=10,
                low=10,
                close=10,
                volume=1,
                wap=10,
                count=1,
            )
        )
    with pytest.raises(RuntimeError, match="五秒缺口"):
        aggregator.add(
            IbkrFiveSecondBar(
                con_id=1001,
                instrument_id="AAA.SMART",
                started_at=start + timedelta(minutes=1),
                open=10,
                high=10,
                low=10,
                close=10,
                volume=1,
                wap=10,
                count=1,
            )
        )
