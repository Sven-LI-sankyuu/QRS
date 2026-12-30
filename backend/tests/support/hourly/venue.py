"""按原生请求维护独立模拟资产、每笔成交和终端原票，不接收策略目标。"""

from datetime import UTC, datetime
from decimal import Decimal

from support.broker_fixtures import FakeMT5


class Venue(FakeMT5):
    """匿名等价合约，股票全额付现，手数合约独立收保证金。"""

    def __init__(self):
        """各端均从空仓和一千美元开始。"""
        super().__init__()
        self.positions.clear()
        self.orders.clear()
        self.deals.clear()
        self.mode = 0
        self.holdings = {}
        self.executions = []
        self.fees = {}
        self.cash = 1000
        self.history = []
        self.stage_entry = False
        self.remainder = None

    @property
    def equity(self):
        """独立按每单位 100 的现价估值。"""
        return self.cash + 100 * self.holdings.get("TEST", 0)

    def stock(self, side, qty):
        """按已接收的原生数量发生真实现金变动。"""
        signed = int(Decimal(str(qty))) * (1 if side == "buy" else -1)
        assert Decimal(str(qty)) == abs(signed) > 0
        self.cash -= 100 * signed
        self.holdings["TEST"] = self.holdings.get("TEST", 0) + signed
        assert self.cash >= 0 and self.holdings["TEST"] >= 0
        if not self.holdings["TEST"]:
            self.holdings.clear()

    def alpaca(self, row):
        """由实际请求产生原单终态和账户活动。"""
        assert row["type"] == "limit"
        assert (
            float(row["limit_price"]) == 100
            if row["side"] == "buy"
            else float(row["limit_price"]) <= 100
        )
        partial = self.stage_entry and row["side"] == "buy"
        qty = "1" if partial else row["qty"]
        self.stock(row["side"], qty)
        row.update(
            status="partially_filled" if partial else "filled",
            filled_qty=qty,
            filled_avg_price="100",
        )
        self.executions.append(
            dict(
                id="fill-" + row["id"],
                transaction_time=row["submitted_at"],
                activity_type="FILL",
                order_id=row["id"],
                qty=qty,
                side=row["side"],
                price="100",
                symbol="TEST",
            )
        )

        if partial:
            assert Decimal(row["qty"]) == 2 and not self.remainder
            self.remainder = (row, None)
        else:
            self.split("qty", "id")

    def ibkr(self, row, session):
        """按交易所成交和原生客户引用返回单票累计量与执行明细。"""
        assert row["order_type"] == "LMT"
        assert (
            row["limit_price"] == 100
            if row["action"] == "BUY"
            else row["limit_price"] <= 100
        )
        partial = self.stage_entry and row["action"] == "BUY"
        qty = 1 if partial else row["quantity"]
        self.stock(row["action"].lower(), qty)
        ticket = row["order_id"]
        row.update(
            status="Submitted" if partial else "Filled",
            remaining_quantity=row["quantity"] - qty,
        )
        session.orderStatus(
            ticket,
            row["status"],
            qty,
            row["remaining_quantity"],
            0,
            row["perm_id"],
            0,
            0,
            17,
        )
        self.executions.append(
            dict(
                contract=dict(secType="STK", conId=123, symbol="TEST", currency="USD"),
                client_id=17,
                order_id=ticket,
                perm_id=row["perm_id"],
                order_ref=row["order_ref"],
                exec_id=f"sim.{ticket}.01",
                broker_time=datetime.now(UTC).strftime("%Y%m%d-%H:%M:%S"),
                price=100,
                quantity=qty,
                side="BOT" if row["action"] == "BUY" else "SLD",
            )
        )

        if partial:
            assert row["quantity"] == 2 and not self.remainder
            self.remainder = (row, session)
        else:
            self.split("quantity", "exec_id")

    def complete_entry(self):
        """首股已被账户看到以后，再由对端补齐原票余股，使用独立执行号。"""
        row, session = self.remainder
        self.remainder = None
        self.stock("buy", 1)
        fill = self.executions[-1].copy()
        now = datetime.now(UTC)
        if session is None:
            row.update(status="filled", filled_qty="2")
            fill.update(id="next-" + fill["id"], transaction_time=now.isoformat())
        else:
            ticket = row["order_id"]
            row.update(status="Filled", remaining_quantity=0)
            session.orderStatus(ticket, "Filled", 2, 0, 0, row["perm_id"], 0, 0, 17)
            fill.update(
                exec_id="next-" + fill["exec_id"],
                broker_time=now.strftime("%Y%m%d-%H:%M:%S"),
            )
        self.executions.append(fill)

    def split(self, key, identity):
        """按原单数量拆成逐股成交，保留到达顺序、原客户引用和成交身份。"""
        row = self.executions[-1]
        if Decimal(str(row[key])) == 2:
            row[key] = "1" if key == "qty" else 1
            self.executions.append({**row, identity: "next-" + row[identity]})

    def late_fee(self, kind):
        """在首票成交查询以后才交付非零费用，按券商原始关联范围记账。"""
        self.cash -= 1
        if kind == "ibkr":
            self.fees[self.executions[0]["exec_id"]] = dict(
                commission=1, currency="USD"
            )
        else:
            self.executions.append(
                dict(
                    id="fee-1",
                    activity_type="FEE",
                    transaction_time=datetime.now(UTC).isoformat(),
                    net_amount="-1",
                )
            )

    def account_info(self):
        """按实际持仓计算保证金可用余额。"""
        return dict(
            super().account_info(),
            equity=self.cash,
            balance=self.cash,
            margin_free=self.cash - sum(1000 * p["volume"] for p in self.positions),
        )

    def symbol_info(self, symbol):
        """一手代表一百标的单位。"""
        return dict(
            super().symbol_info(symbol),
            trade_mode=4,
            order_mode=1,
            volume_min=0.01,
            volume_step=0.01,
        )

    def symbol_info_tick(self, symbol):
        """返回当前双边报价。"""
        return dict(
            bid=100, ask=100, time_msc=int(datetime.now(UTC).timestamp() * 1000)
        )

    def order_calc_margin(self, kind, symbol, volume, price):
        """合成保证金率十分之一。"""
        return volume * 100 * price / 10

    def history_orders_get(self, start, end):
        """已成交订单从开放列表消失后仍可查回。"""
        return self.history.copy()

    def order_send(self, request):
        """消费真实桥接报文。卖出必须关联仍然存在的原票。"""
        assert request["action"] == 1 and request["price"] == 100
        self.sent.append(request)
        ticket = len(self.sent)
        qty = request["volume"]
        if request["type"] == 0:
            assert not self.positions
            self.positions.append(
                dict(
                    ticket=ticket,
                    identifier=ticket,
                    magic=request["magic"],
                    type=0,
                    symbol=request["symbol"],
                    volume=qty,
                    price_open=request["price"],
                    profit=0,
                )
            )
        else:
            (position,) = self.positions
            assert (
                position["ticket"] == request["position"]
                and 0 < qty <= position["volume"]
            )
            position["volume"] = float(
                Decimal(str(position["volume"])) - Decimal(str(qty))
            )
            if not position["volume"]:
                self.positions.clear()
        at = int(datetime.now(UTC).timestamp() * 1000)
        common = dict(
            symbol=request["symbol"],
            magic=request["magic"],
            type=request["type"],
            comment=request["comment"],
            position_id=request.get("position", ticket),
        )
        self.history.append(
            dict(
                common,
                ticket=ticket,
                time_setup_msc=at,
                state=4,
                type_time=request["type_time"],
                volume_initial=qty,
                volume_current=0,
                price_open=request["price"],
            )
        )
        self.deals.append(
            dict(
                common,
                ticket=ticket + 10,
                order=ticket,
                time_msc=at,
                price=request["price"],
                volume=qty,
                profit=0,
                fee=0,
                swap=0,
                commission=0,
            )
        )
        return dict(
            retcode=10009,
            order=ticket,
            deal=ticket + 10,
            volume=qty,
            price=request["price"],
        )
