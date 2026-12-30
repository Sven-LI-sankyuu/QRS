"""两种模拟券商的协议对端，保留原票、客户引用与实际执行回调。"""

import json
from datetime import UTC, datetime
from unittest.mock import Mock


def alpaca(broker, account_id, sent, holdings, venue=None):
    """按 REST 原件回送账户、时钟、挂单和按票查询，未知路径失败。"""
    import requests

    orders = {}

    def request(method, url, **kwargs):
        """记录券商最终收到的真实 JSON。"""
        response = requests.Response()
        response.status_code = 200
        if url.endswith("/v2/account"):
            row = dict(
                id=account_id,
                currency="USD",
                cash="1000",
                equity="1000",
                buying_power="1000",
                status="ACTIVE",
                account_blocked=False,
                trading_blocked=False,
                trade_suspended_by_user=False,
            )
            if venue:
                row.update(
                    cash=str(venue.cash),
                    buying_power=str(venue.cash),
                    equity=str(venue.equity),
                )
        elif url.endswith("/v2/clock"):
            row = {"is_open": True}
        elif url.endswith("/v2/assets/TEST"):
            row = {"class": "us_equity", "status": "active", "tradable": True}
        elif url.endswith("/quotes/latest"):
            row = {
                "quote": {
                    "bp": 100 if venue else 99,
                    "ap": 100,
                    "t": datetime.now(UTC).isoformat(),
                }
            }
        elif url.endswith("/positions") and holdings:
            row = [
                dict(
                    asset_id="TEST",
                    symbol="TEST",
                    qty=str(holdings["TEST"]),
                    avg_entry_price="100",
                    unrealized_pl="0",
                )
            ]
        elif url.endswith("/activities") and venue:
            row = venue.executions
        elif url.endswith(("/positions", "/activities")):
            row = []
        elif url.endswith("/orders") and method == "POST":
            body = kwargs["json"]
            ticket = str(len(sent) + 1)
            sent.append((body["client_order_id"], float(body["qty"]), body["side"]))
            orders[ticket] = row = dict(
                **body,
                id=ticket,
                status="new",
                submitted_at=datetime.now(UTC).isoformat(),
                filled_qty="0",
                filled_avg_price=None,
            )
            if venue:
                venue.alpaca(row)
        elif url.endswith("/orders:by_client_order_id"):
            assert method == "GET"
            original = kwargs["params"]["client_order_id"]
            (row,) = [o for o in orders.values() if o["client_order_id"] == original]
        elif url.endswith("/orders"):
            row = [
                r for r in orders.values() if r["status"] in {"new", "partially_filled"}
            ]
        elif "/orders/" in url:
            row = orders[url.split("/")[-1]]
            if method == "DELETE":
                row["status"] = "canceled"
                response.status_code = 204
                row = None
        else:
            raise AssertionError((method, url))
        response._content = json.dumps(row).encode()
        return response

    broker.session.request = request


def ibkr(broker, account_id, sent, holdings, venue=None):
    """保留原执行器和提交、原票、行情与持仓校验，回送原生会话快照。"""
    from ibapi.contract import Contract

    from qrs.data.instruments.subscription import InstrumentSubscription

    s = broker.session
    instrument = InstrumentSubscription(
        instrument_id="TEST.SMART", con_id=123, symbol="TEST"
    )
    contract = Contract()
    contract.conId, contract.symbol = 123, "TEST"
    s.qualify = Mock(return_value=(instrument, contract, [(0, 0.01)]))
    # 此传输直接注入回调，没有官方 EReader。真实客户端在未建连时也明确为 None。
    s.client = Mock(reader=None)
    s.client.isConnected.return_value = True
    s.clientid, s.account, s.orderid = 17, account_id, 40
    s.cash_balances = Mock(return_value=({"USD": 1000}, {"USD": 1000}))
    if venue:
        s.cash_balances = Mock(
            side_effect=lambda **kw: ({"USD": venue.cash}, {"USD": venue.cash})
        )
    else:
        broker.statement_source = lambda start, end: []
    orders = {}

    def start():
        """正式会话在关闭后不能复用。"""
        assert not s.closing and not getattr(s, "started", False)
        s.started = True

    def subscribe(request, contract, data_type):
        """本地成对到达的实时买卖报价。"""
        s.quotes[request] = dict(
            data_type=data_type,
            prices={
                str(i): dict(
                    price=100 if venue else 98 + i,
                    received_at=datetime.now(UTC).isoformat(),
                )
                for i in (1, 2)
            },
        )

    def snapshot():
        """按客户号、账户和查询代返回完整事实。"""
        s.execution_request += 1
        now = datetime.now(UTC).isoformat()
        return dict(
            account_digest=broker.config.account_digest,
            environment="paper",
            client_id=17,
            execution_request=s.execution_request,
            valuation_generation=s.valuation_generation,
            started_at=now,
            completed_at=now,
            account=dict(
                currency="USD",
                equity=venue.equity if venue else 1000,
                available_funds=venue.cash if venue else 1000,
            ),
            account_values={"TotalCashValue:USD": venue.cash if venue else 1000},
            executions=venue.executions if venue else [],
            execution_fees=venue.fees if venue else {},
            positions=[
                dict(
                    contract=dict(conId=123, symbol="TEST", currency="USD"),
                    average_cost=100,
                    quantity=holdings["TEST"],
                )
            ]
            if holdings
            else [],
            portfolio=[
                dict(
                    contract=dict(conId=123, symbol="TEST", currency="USD"),
                    quantity=holdings["TEST"],
                    market_price=100,
                    market_value=holdings["TEST"] * 100,
                    received_at=now,
                    unrealized_pnl=0,
                )
            ]
            if holdings
            else [],
            open_orders=[r for r in orders.values() if r["status"] != "Filled"],
        )

    def place(ticket, contract, order):
        """券商确认原客户引用，分配永久号。"""
        assert order.account == account_id and contract.conId == 123
        sent.append((order.orderRef, float(order.totalQuantity), order.action.lower()))
        orders[ticket] = dict(
            contract=dict(symbol="TEST", conId=123, currency="USD"),
            client_id=17,
            order_id=ticket,
            order_ref=order.orderRef,
            intent_id=order.orderRef,
            action=order.action,
            quantity=float(order.totalQuantity),
            remaining_quantity=float(order.totalQuantity),
            limit_price=order.lmtPrice,
            stop_price=None,
            order_type=order.orderType,
            time_in_force=order.tif,
            perm_id=ticket + 1000,
            status="Submitted",
        )
        from types import SimpleNamespace

        order.permId = ticket + 1000
        s.openOrder(ticket, contract, order, SimpleNamespace(status="Submitted"))
        s.orderStatus(
            ticket, "Submitted", 0, order.totalQuantity, 0, order.permId, 0, 0, 17
        )
        if venue:
            venue.ibkr(orders[ticket], s)

    def cancel(ticket, request):
        """原票确认后保留撤单状态。"""
        row = orders.pop(ticket)
        s.orderStatus(
            ticket,
            "Cancelled",
            s.filled.get(ticket, 0),
            row["remaining_quantity"],
            0,
            row["perm_id"],
            0,
            0,
            17,
        )

    s.start, s.snapshot, s.subscribe = start, snapshot, subscribe
    s.client.placeOrder.side_effect = place
    s.client.cancelOrder.side_effect = cancel
