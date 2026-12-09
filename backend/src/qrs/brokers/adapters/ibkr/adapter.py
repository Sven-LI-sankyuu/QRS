"""将既有 IBKR 会话、VN.py 执行器和 Flex 流水读取器投影为通用券商协议。"""

import queue
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from qrs.brokers.contracts import (
    BrokerAccountSnapshot,
    BrokerCapabilities,
    BrokerHealth,
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerQuote,
    BrokerStatementEntry,
    BrokerSymbolSpec,
    validate_interval,
    validate_order,
)
from qrs.brokers.orders.instructions import (
    TradingIntent,
    TradingIntentAction,
    stable_intent_id,
)

from .ibkr import IbkrConnectionConfig
from .ibkr_session import BrokerSession
from .vnpy_order_execution import VnpyIbkrOrderExecutor


class IBKRBrokerAdapter:
    """复用已存在的账户会话，报价和权威 Flex 由部署现有读取器注入。"""

    adapter_id = "ibkr"

    def __init__(
        self, config: IbkrConnectionConfig, quote_source, statement_source, session=None
    ):
        """保留显式账户身份；所有查询使用既有 IBKR 屏障。"""
        self.config = config
        self.session = session or BrokerSession(config, queue.Queue())
        self.quote_source, self.statement_source = quote_source, statement_source
        self.executor = VnpyIbkrOrderExecutor(self.session, {})
        self.specs, self.instruments, self.intents = {}, {}, {}

    def connect(self):
        """调用原会话登录及账户身份核验。"""
        self.session.start()
        self.session.snapshot()

    def disconnect(self):
        """释放原会话持有的连接及锁。"""
        self.session.close()

    def capabilities(self):
        """当前通用边界支持整数数量市价和限价单。"""
        return BrokerCapabilities()

    def health(self):
        """由原会话实际连接状态投影健康。"""
        connected = self.session.client.isConnected()
        return BrokerHealth(
            healthy=connected, state="connected" if connected else "disconnected"
        )

    def symbol_spec(self, symbol):
        """使用原合约资格查询，冻结真实合约及完整价格阶梯。"""
        if symbol not in self.specs:
            instrument, contract, rules = self.session.qualify(symbol)
            if not rules:
                raise ValueError("IBKR 缺少价格阶梯")
            self.instruments[symbol] = instrument
            self.executor.contracts[instrument.con_id] = contract
            self.executor.price_rules[instrument.con_id] = rules
            self.specs[symbol] = BrokerSymbolSpec(
                symbol=symbol,
                contract_size=instrument.multiplier,
                volume_min=1,
                volume_step=1,
                price_tick=str(rules[0][1]),
                currency=instrument.currency,
            )
        return self.specs[symbol]

    def latest_quote(self, symbol):
        """直接复用部署已核验行情回调。"""
        result = BrokerQuote.model_validate(self.quote_source(symbol))
        if result.symbol != symbol:
            raise ValueError("IBKR 报价身份不符")
        return result

    def account_snapshot(self):
        """资金来自原账户完整快照，缺少基币现金时失败。"""
        snapshot = self.session.snapshot()
        account = snapshot["account"]
        currency = account["currency"]
        return BrokerAccountSnapshot(
            account_id=self.config.account_digest,
            currency=currency,
            cash=snapshot["account_values"][f"TotalCashBalance:{currency}"],
            equity=account["equity"],
            available_funds=account["available_funds"],
            observed_at=snapshot["completed_at"],
        )

    def positions(self):
        """将原 ConId 仓位投影为通用带符号仓位。"""
        return [
            BrokerPosition(
                position_id=str(r["contract"]["conId"]),
                symbol=r["contract"]["localSymbol"] or r["contract"]["symbol"],
                quantity=str(r["quantity"]),
                average_price=str(r["average_cost"]),
            )
            for r in self.session.snapshot()["positions"]
        ]

    def open_orders(self):
        """保留全部可见开放委托；未实现订单类型明确报错。"""
        result = []
        for row in self.session.snapshot()["open_orders"]:
            request = BrokerOrderRequest(
                client_order_id=row["order_ref"],
                symbol=row["contract"]["symbol"],
                side=row["action"].lower(),
                quantity=str(row["quantity"]),
                order_type={"MKT": "market", "LMT": "limit"}[row["order_type"]],
                limit_price=row["limit_price"],
                time_in_force=row["time_in_force"].lower(),
            )
            filled = request.quantity - Decimal(str(row["remaining_quantity"]))
            result.append(
                BrokerOrderStatus(
                    order_id=f"{row['client_id']}:{row['order_id']}",
                    request=request,
                    state="partially_filled" if filled else "open",
                    filled_quantity=filled,
                    broker_status=row["status"],
                )
            )
        return result

    def submit_order(self, request):
        """通用订单转换为原稳定意图，再交给既有订单执行器。"""
        validate_order(request, self.symbol_spec(request.symbol))
        if request.reduce_only or request.position_id is not None:
            raise ValueError("IBKR 通用边界未开放原子减仓声明")
        now = datetime.now(UTC)
        instrument = self.instruments[request.symbol]
        identity = stable_intent_id(
            "broker_adapter",
            "broker_adapter",
            request.client_order_id,
            instrument.instrument_id,
            TradingIntentAction.SUBMIT,
            0,
        )
        intent = TradingIntent(
            intent_id=identity,
            run_id="broker_adapter",
            strategy_id="broker_adapter",
            decision_event_id=request.client_order_id,
            sequence=0,
            purpose="entry",
            instrument_id=instrument.instrument_id,
            con_id=instrument.con_id,
            side=request.side,
            order_type=request.order_type,
            quantity=float(request.quantity),
            limit_price=float(request.limit_price)
            if request.limit_price is not None
            else None,
            decision_at=now,
            effective_at=now,
            expires_at=now + timedelta(minutes=5),
            reason="broker_adapter",
            time_in_force=request.time_in_force.upper(),
        )
        if identity in self.intents:
            raise ValueError("IBKR 客户订单已发送，需核对券商结果")
        self.intents[identity] = intent
        row = self.executor.execute(intent)
        return BrokerOrderStatus(
            order_id=f"{row['client_id']}:{row['order_id']}",
            request=request,
            state="open",
            broker_status="submitted",
        )

    def cancel_order(self, order_id):
        """经原会话已核验归属的客户号撤单，拒绝跨客户会话。"""
        from ibapi.order_cancel import OrderCancel

        client_id, ticket = map(int, order_id.split(":"))
        if client_id != self.config.client_id:
            raise ValueError("IBKR 撤单客户号不符")
        rows = self.session.snapshot()["open_orders"]
        if not any(
            row["order_id"] == ticket and row["client_id"] == client_id for row in rows
        ):
            raise ValueError("IBKR 撤单缺少当前账户开放委托证据")
        self.session.client.cancelOrder(ticket, OrderCancel())

    def fetch_statement_entries(self, start, end_exclusive):
        """复用部署原 Flex 读取器，严格核验标准流水和时间边界。"""
        validate_interval(start, end_exclusive)
        entries = [
            BrokerStatementEntry.model_validate(r)
            for r in self.statement_source(start, end_exclusive)
        ]
        if any(not start <= r.occurred_at < end_exclusive for r in entries):
            raise ValueError("IBKR Flex 读取器返回区间外流水")
        return entries
