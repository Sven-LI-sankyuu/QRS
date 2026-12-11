"""验证标准券商模型、工厂与 IBKR 原执行器复用。"""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from support.broker_fixtures import symbol_spec

from qrs.brokers.contracts import (
    BrokerAdapter,
    BrokerOrderRequest,
    BrokerQuote,
)
from qrs.brokers.registry import create_broker


def test_protocol_factory_and_strict_models(tmp_path):
    """工厂未知类型、未知字段、无时区和无效限价均拒绝。"""
    broker = create_broker(
        "paper_sim", database=tmp_path / "paper.db", symbols={"TEST": symbol_spec()}
    )
    assert isinstance(broker, BrokerAdapter)
    with pytest.raises(ValueError, match="未登记"):
        create_broker("unknown")
    with pytest.raises(ValidationError):
        BrokerOrderRequest(
            client_order_id="x",
            symbol="TEST",
            side="buy",
            quantity=1,
            order_type="limit",
        )
    with pytest.raises(ValidationError):
        BrokerQuote(symbol="TEST", bid=2, ask=1, observed_at=datetime.now(UTC))
    with pytest.raises(ValidationError):
        BrokerQuote(symbol="TEST", bid=1, ask=2, observed_at=datetime.now(), secret="x")


def test_ibkr_adapter_reuses_session_and_flex_boundary():
    """会话生命周期和完整账户读取由原 IBKR 实现完成。"""
    pytest.importorskip("ibapi", reason="此项核验需要用户另行安装官方 IB API")
    from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter
    from qrs.brokers.adapters.ibkr.ibkr import IbkrConnectionConfig

    config = IbkrConnectionConfig(
        environment="paper", host="127.0.0.1", port=7497, client_id=8, account="DUFAKE"
    )
    session = Mock()
    session.cash_balances.return_value = {"USD": "800"}
    session.snapshot.return_value = dict(
        account={"currency": "USD", "equity": "1000", "available_funds": "900"},
        account_values={"TotalCashValue:USD": "800"},
        completed_at=datetime.now(UTC).isoformat(),
        positions=[],
        open_orders=[],
    )
    adapter = IBKRBrokerAdapter(
        config,
        quote_source=Mock(),
        statement_source=Mock(return_value=[]),
        session=session,
    )
    assert isinstance(adapter, BrokerAdapter)
    adapter.connect()
    assert adapter.account_snapshot().cash == 800
    assert adapter.positions() == [] and adapter.open_orders() == []
    session.start.assert_called_once()
    adapter.disconnect()
    session.close.assert_called_once()
