"""覆盖同号原单隔离、补证和逐笔不可变性，样本不包含真实账户。"""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from qrs.brokers.adapters.ibkr.execution_history import ExecutionHistory, save_entry
from qrs.brokers.contracts import (
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerStatementEntry,
)
from qrs.brokers.orders.identity import OrderBook


def test_short_ticket_late_reference(tmp_path):
    """同价同量同票，一笔有逐笔、一笔没有，补证只改变可核对性。"""
    path = tmp_path / "history.sqlite3"
    history = ExecutionHistory(path, None, None, None)
    at = datetime.now(UTC)
    ticket = "11:3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE broker_submissions(client_id PRIMARY KEY,request,result)"
        )
        db.execute("CREATE TABLE broker_cancellations(order_id PRIMARY KEY,result)")
        db.execute(
            "CREATE TABLE broker_statement_entries(id PRIMARY KEY,body,recorded_at)"
        )
        reqs = {}
        for name in ("prior", "latest", "canceled"):
            req = BrokerOrderRequest(
                client_order_id=name,
                symbol="A",
                side="buy",
                quantity=2,
                order_type="limit",
                limit_price=100,
            )
            status = BrokerOrderStatus(
                order_id=ticket, request=req, state="open", filled_quantity=0
            )
            db.execute(
                "INSERT INTO broker_submissions VALUES (?,?,?)",
                (name, req.model_dump_json(), status.model_dump_json()),
            )
            reqs[name] = req
        canceled = status.model_copy(update=dict(state="canceled"))
        db.execute(
            "INSERT INTO broker_cancellations VALUES (?,?)",
            (ticket, canceled.model_dump_json()),
        )
        fill = BrokerStatementEntry(
            entry_id="ibkr-execution:abc",
            symbol="A",
            quantity=2,
            price=100,
            kind="fill",
            occurred_at=at,
            currency="USD",
            cash_amount=-200,
            source="one",
            order_id=ticket,
        )
        save_entry(db, fill, at)
        db.commit()
        with pytest.raises(ValueError, match="引用"):
            history.completed_fill(ticket, reqs["latest"])
        extra = fill.model_copy(update=dict(client_order_id="prior", source="two"))
        save_entry(db, extra, at)
        save_entry(db, extra, at)
        db.commit()
        with pytest.raises(ValueError, match="冲突"):
            save_entry(db, extra.model_copy(update=dict(client_order_id="latest")), at)
        assert db.execute("SELECT body FROM broker_statement_entries").fetchall() == [
            (fill.model_dump_json(),)
        ]
        assert history.completed_fill(ticket, reqs["prior"]).filled_quantity == 2
        assert not history.completed_fill(ticket, reqs["latest"])
        assert not history.completed_cancellation(ticket, reqs["latest"])
        assert (
            history.completed_cancellation(ticket, reqs["canceled"]).state == "canceled"
        )
        with pytest.raises(ValueError, match="不唯一"):
            OrderBook(db).resolve(ticket)
