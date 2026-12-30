"""离线核验展示估值失败是否打断账户原件和风险核验。使用内存行情和隔离的空数据库。"""

import json
import socket
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from qrs.brokers.accounts.direct import DirectAccount
from qrs.brokers.adapters.alpaca.adapter import AlpacaBroker
from qrs.brokers.contracts import BrokerQuote, BrokerStatementEntry
from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession


@pytest.mark.parametrize("mode", ["deployment", "manual"])
@pytest.mark.parametrize("fault", [False, True])
def test_view_does_not_query_trader(tmp_path, mode, fault):
    """将真实适配器的请求替换成固定回执，只改变第二次询价的可用性。"""
    trace = []
    at = datetime.now(UTC)
    source = BrokerStatementEntry(
        entry_id="isolated",
        occurred_at=at - timedelta(seconds=10),
        kind="fill",
        symbol="ALFA",
        quantity=1,
        price=100,
        commission=0,
        currency="USD",
        cash_amount=-100,
        source="fixture",
        client_order_id="a",
    )

    def read(method, path):
        """模拟只读账户、持仓和合约，记录实际调用次序。"""
        assert method == "GET"
        trace.append(path)
        return {
            "/v2/account": dict(
                id="synthetic",
                currency="USD",
                cash=9000,
                equity=9100,
                buying_power=9000,
            ),
            "/v2/positions": [
                dict(
                    symbol="ALFA",
                    asset_id="x",
                    qty="1",
                    avg_entry_price="100",
                    unrealized_pl="1",
                )
            ],
            "/v2/assets/ALFA": {
                "class": "us_equity",
                "tradable": True,
                "status": "active",
            },
        }[path]

    def quote(symbol):
        """第二次取价仅用于生成持仓展示。"""
        trace.append("quote")
        if fault:
            raise TimeoutError("display_quote")
        return BrokerQuote(symbol=symbol, bid=100, ask=101, observed_at=at)

    def entries(start, end):
        """模拟交易流水。"""
        trace.append("fetch")
        return [source]

    broker = object.__new__(AlpacaBroker)
    broker.overnight = None
    broker.require_open_session = False
    broker._request = read
    broker.latest_quote = quote
    broker.fetch_statement_entries = entries
    snapshot, positions = broker.account_snapshot(), broker.positions()
    with patch.object(socket.socket, "connect", side_effect=AssertionError("offline")):
        loc = tmp_path
        path = Path(loc) / "local.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript(
                "CREATE TABLE broker_statement_entries(id TEXT PRIMARY KEY,"
                "body TEXT,recorded_at TEXT);"
                "CREATE TABLE broker_observations(at TEXT PRIMARY KEY,body TEXT);"
            )
        session = SimpleNamespace(
            broker=broker,
            database=path,
            clock=SimpleNamespace(now=lambda: at),
            manifest=SimpleNamespace(
                symbols=["ALFA"],
                release_id="sample",
                observation_only=False,
                history_start=at - timedelta(hours=1),
            ),
            inventory=lambda: (snapshot, positions, []),
            check_account_risk=lambda x: trace.append("risk"),
            _writer=None,
            _runtime_status=lambda: None,
        )
        session.record_statements = lambda rows: (
            BrokerDeploymentSession.record_statements(session, rows)
        )
        try:
            if mode == "deployment":
                BrokerDeploymentSession._record_observation(
                    session,
                    snapshot,
                    positions,
                    [],
                    scoped=False,
                    full_inventory=False,
                    statement_start=session.manifest.history_start,
                    statement_end=at,
                )
            else:
                DirectAccount.reconcile(session)
        except TimeoutError as error:
            assert fault and str(error) == "display_quote"
        with sqlite3.connect(path) as db:
            n = [
                db.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                for name in ("broker_statement_entries", "broker_observations")
            ]
        assert (
            n == [1, 1]
            and "quote" not in trace
            and "fetch" in trace
            and "risk" in trace
        )
        assert not any(c.startswith("/v2/assets/") for c in trace)
        with sqlite3.connect(path) as db:
            body = json.loads(
                db.execute("select body from broker_observations").fetchone()[0]
            )
            assert len(body["positions"]) == 1
            assert body["position_view"][0]["price"] is None
            assert body["position_view"][0]["weight_percent"] is None
