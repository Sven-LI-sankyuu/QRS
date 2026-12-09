"""时变保证金、空头减仓、期货亏损与可用资金边界。"""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from _stage3_fixtures import AT, quote, spec
from test_paper_sim_multiasset_accounting import order

from qrs.brokers.adapters.simulated.broker import PaperSimBroker
from qrs.data.instruments.clock import SimulationClock


def test_margin_schedule_and_loss(tmp_path):
    """保证金率跨日提高真实占用资金，亏损跌破维持额时暴露账户事实。"""
    clock = SimulationClock(AT)
    future = spec().model_copy(
        update={
            "contract_size": D(10),
            "initial_margin_rate": D("0.1"),
            "maintenance_margin_rate": D("0.05"),
        }
    )
    broker = PaperSimBroker(
        tmp_path / "margin.db",
        {"A": future},
        initial_cash=1000,
        account_type="margin_netting",
        clock=clock,
        margin_schedule={
            "A": [
                {
                    "effective_at": (AT + timedelta(days=1)).isoformat(),
                    "initial_margin_rate": "0.3",
                    "maintenance_margin_rate": "0.2",
                }
            ]
        },
    )
    broker.connect()
    broker.process_quote(quote())
    order(broker, "entry", "buy", 5)
    assert broker.account_snapshot().available_funds == 500
    clock.advance(AT + timedelta(days=1))
    assert broker.account_snapshot().available_funds == -500
    broker.process_quote(quote(price=90, at=clock.now()))
    assert broker.margin_status()["equity"] == 500
    assert broker.margin_status()["maintenance"] == 900
    assert broker.margin_status()["breached"]
    assert order(broker, "reduce", "sell", 1, True).state == "filled"
    assert broker.account_snapshot().cash == 900
    assert order(broker, "unsafe", "buy", 1).state == "rejected"
    with pytest.raises(ValueError, match="尚不可见"):
        broker.process_quote(quote(price=90, at=clock.now() + timedelta(seconds=1)))
