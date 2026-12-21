"""将既有 IBKR 会话、VN.py 执行器和 Flex 流水读取器投影为通用券商协议。"""

import queue
import time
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
        self,
        config: IbkrConnectionConfig | dict | None = None,
        quote_source=None,
        statement_source=None,
        session=None,
        *,
        profile: str | None = None,
        environment: str | None = None,
        allow_orders: bool = True,
        execution_timezone: str | None = None,
        execution_reports: str | None = None,
        report_timezone: str | None = None,
    ):
        """保留显式账户身份；所有查询使用既有 IBKR 屏障。"""
        if (config is None) == (profile is None):
            raise ValueError("IBKR 必须且只能指定 config 或已登记的 profile")
        if profile is not None:
            from .connection_profiles import ConnectionProfiles
            from .gateway_login import private_connection

            config = private_connection(ConnectionProfiles().get(profile))
        self.config = IbkrConnectionConfig.model_validate(config)
        if environment is not None and self.config.environment.value != environment:
            raise ValueError("IBKR 连接环境与部署不符")
        config = self.config
        self.session = session or BrokerSession(config, queue.Queue())
        from .native_facts import NativeIbkrFacts

        if bool(execution_reports) != bool(report_timezone):
            raise ValueError("Flex 报表目录与报表时区须同时声明")
        self.execution_timezone = execution_timezone
        self.execution_reports, self.report_timezone = (
            execution_reports,
            report_timezone,
        )
        self.native = NativeIbkrFacts(self.session, self)
        self.quote_source = quote_source or self.native.quote
        self.statement_source = statement_source or self.native.statements
        self.market_stream = None
        self.allow_orders = allow_orders
        self.executor = VnpyIbkrOrderExecutor(self.session, {})
        self.specs, self.instruments, self.intents = {}, {}, {}

    def bind_account_history(self, database, clock):
        """原生成交接入账户现有账本，专属流水源沿用自己的历史覆盖合同。"""
        if self.statement_source == self.native.statements:
            self.native.bind_history(database, clock)

    def connect(self):
        """调用原会话登录及账户身份核验。"""
        self.config.verify_identity(self.config.environment, self.config.account_digest)
        self.session.start()
        self.session.snapshot()

    def disconnect(self):
        """释放原会话持有的连接及锁。"""
        try:
            if self.market_stream is not None:
                self.market_stream.close()
        finally:
            self.market_stream = None
            try:
                self.native.close()
            finally:
                self.session.close()

    def begin_observation(self):
        """只读循环持有唯一重试预算，关闭底层成交查询的额外重试。"""
        if self.allow_orders:
            raise PermissionError("观察会话不能带发送能力")
        self.session.read_only_observer = True

    def same_observer(self, prior):
        """新会话必须使用相同客户号、目标网关和账户，且无委托权限。"""
        return (
            not self.allow_orders
            and self.session is not prior.session
            and self.config == prior.config
        )

    def observation_recovery(self, error):
        """仅给标准只读连接分类。无编号的账户屏障失败必须换会话。"""
        from .broker import CashReadTimeout

        session = self.session
        if (
            self.allow_orders
            or self.market_stream is not None
            or session.owned
            or session.callback_invalid
            or getattr(error, "outcome_unknown", False)
            or self.quote_source != self.native.quote
            or self.statement_source != self.native.statements
        ):
            return None
        if (
            isinstance(error, CashReadTimeout)
            and self.health().healthy
            and not session.transport_lost
        ):
            return "read"
        if isinstance(error, TimeoutError) and session.snapshot_failure is error:
            return "reconnect"
        # 仅已验证的持续观察可等待同号释放。不得切换客户号或接管其他连接。
        if (
            session.client_id_busy
            and session.read_only_observer
            and isinstance(error, RuntimeError)
            and str(error) == session.failure
        ):
            return "reconnect"
        if session.transport_lost and (
            isinstance(error, (ConnectionError, TimeoutError))
            or (
                isinstance(error, RuntimeError)
                and session.transport_failure == str(error)
            )
        ):
            return "reconnect"
        return None

    def capabilities(self):
        """当前通用边界支持整数数量市价和限价单。"""
        return BrokerCapabilities(
            order_types=("market", "limit", "stop"), order_modification=True
        )

    def health(self):
        """由原会话实际连接状态投影健康。"""
        connected = self.session.client.isConnected()
        failed = getattr(self.session, "failure", None) or getattr(
            self.session, "snapshot_failure", None
        )
        return BrokerHealth(
            healthy=connected and not failed,
            state="unavailable"
            if failed
            else "connected"
            if connected
            else "disconnected",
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

    def verify_observation_instrument(self, symbol):
        """只读准入必须重新核对合约，不复用持仓估值时缓存的身份。"""
        if self.allow_orders or not self.session.read_only_observer:
            raise PermissionError("逐项证券核验只允许已识别的只读会话")
        instrument, _, rules = self.session.qualify(symbol)
        if not rules or instrument.symbol != symbol:
            raise ValueError("合约身份或价格阶梯不符")
        return instrument

    def subscription_instruments(self, symbols):
        """按请求顺序返回同一连接实际核验的证券映射。"""
        for symbol in symbols:
            self.symbol_spec(symbol)
        return tuple(self.instruments[symbol] for symbol in symbols)

    def open_market_stream(self, config, output):
        """切换到同连接的轮转订阅，报价与行情共用该订阅直到断开。"""
        from .ibkr_market_data import IbkrMarketData

        if self.market_stream is not None:
            raise RuntimeError("IBKR 会话已有活动行情订阅")
        if config.provider != "ibkr" or config.feed != "realtime":
            raise ValueError("IBKR 交易会话要求已授权的实时行情")
        self.native.close()
        self.market_stream = IbkrMarketData(
            self.session, self.executor.contracts, config, output
        )
        return self.market_stream

    def latest_quote(self, symbol):
        """直接复用部署已核验行情回调。"""
        source = (
            self.market_stream.broker_quote if self.market_stream else self.quote_source
        )
        result = BrokerQuote.model_validate(source(symbol))
        if result.symbol != symbol:
            raise ValueError("IBKR 报价身份不符")
        return result

    def account_snapshot(self):
        """资金来自原账户完整快照，缺少基币现金时失败。"""
        return self._account_from(self.session.snapshot())

    def portfolio_snapshot(self):
        """原生刷新和策略视图各取独立整户，返回所属连接和变化序号。"""
        batch, self._portfolio_version = self._read_snapshot()
        self.require_portfolio_current()
        return batch

    def require_portfolio_current(self):
        """建立组合期间发生重连、成交或订单变化即拒绝旧截面。"""
        with self.session.condition:
            if (
                self._portfolio_version
                != (
                    self.session,
                    self.session.observation_generation,
                    self.session.execution_request,
                )
                or self.session.failure
                or self.session.transport_lost
                or not self.session.client.isConnected()
            ):
                raise RuntimeError("IBKR 组合截面已发生变化")

    def observation_snapshot(self):
        """一次观察共享一次完整读取。原币现金另查，期间有变动只重读一次。"""
        batch, _ = self._read_snapshot()
        return batch

    def _read_snapshot(self):
        """观察和组合共用核验过程，独立读取不得替换先前决策的变化序号。"""
        session = self.session
        for _ in range(2):
            with session.condition:
                generation = session.observation_generation
                previous = session.execution_request
                start = datetime.now(UTC)
            batch = session.snapshot()
            if (
                batch["account_digest"] != self.config.account_digest
                or batch["environment"] != self.config.environment.value
                or batch["client_id"] != self.config.client_id
                or not previous < batch["execution_request"] <= previous + 2
                or not start
                <= datetime.fromisoformat(batch["started_at"])
                <= datetime.fromisoformat(batch["completed_at"])
                <= datetime.now(UTC)
            ):
                raise ValueError("IBKR 账户观察身份或请求时间不符")
            account = self._account_from(batch)
            positions = self._positions_from(batch)
            with session.condition:
                if (
                    session is not self.session
                    or session.transport_lost
                    or session.failure
                    or not session.client.isConnected()
                    or session.execution_request != batch["execution_request"]
                    or session.account_refreshing
                ):
                    raise RuntimeError("IBKR 账户观察期间连接或请求变化")
                if generation == session.observation_generation:
                    version = (
                        session,
                        generation,
                        session.execution_request,
                    )
                    return (account, positions, self._orders_from(batch)), version
        raise RuntimeError("IBKR 观察期间连续出现成交或委托变化，须重新核对")

    def _account_from(self, snapshot):
        """基币估值与独立原币现金均须完整。"""
        account = snapshot["account"]
        currency = account["currency"]
        balances = self.session.cash_balances()
        return BrokerAccountSnapshot(
            account_id=self.config.account_digest,
            currency=currency,
            cash=snapshot["account_values"][f"TotalCashValue:{currency}"],
            cash_by_currency=balances,
            equity=account["equity"],
            available_funds=account["available_funds"],
            observed_at=datetime.now(UTC),
        )

    def source_symbol(self, contract):
        """按已核验合约恢复策略代码，类别股保留现行统一别名。"""
        matches = [
            symbol
            for symbol, instrument in self.instruments.items()
            if instrument.con_id == contract.get("conId")
        ]
        if len(matches) > 1:
            raise ValueError("IBKR 同一合约被多个来源代码重复登记")
        if matches:
            return matches[0]
        symbol = contract.get("localSymbol") or contract["symbol"]
        return {"BF B": "BF.B", "BRK B": "BRK.B"}.get(symbol, symbol)

    def positions(self):
        """核对同份快照的数量与账户估值，观察展示不申请买卖报价。"""
        return self._positions_from(self.session.snapshot())

    def _positions_from(self, snapshot):
        """按同批投资组合估值解释持仓。"""
        portfolio = {r["contract"]["conId"]: r for r in snapshot.get("portfolio", [])}
        result = []
        for row in snapshot["positions"]:
            quantity = Decimal(str(row["quantity"]))
            if not quantity:
                continue
            valuation = portfolio.get(row["contract"]["conId"])
            if not valuation or Decimal(str(valuation["quantity"])) != quantity:
                raise ValueError("IBKR 持仓数量与账户估值未对齐")
            result.append(
                BrokerPosition(
                    position_id=str(row["contract"]["conId"]),
                    symbol=self.source_symbol(row["contract"]),
                    quantity=quantity,
                    average_price=str(row["average_cost"]),
                    unrealized_pnl=valuation["unrealized_pnl"],
                    market_price=valuation["market_price"],
                    market_value=valuation["market_value"],
                    valuation_currency=valuation["contract"]["currency"],
                    valuation_at=valuation["received_at"],
                )
            )
        return result

    def open_orders(self):
        """保留全部可见开放委托；未实现订单类型明确报错。"""
        return self._orders_from(self.session.snapshot())

    def _orders_from(self, snapshot):
        """用已核对过的本轮委托登记归属。"""
        result = []
        for row in snapshot["open_orders"]:
            request = BrokerOrderRequest(
                client_order_id=row["order_ref"],
                symbol=self.source_symbol(row["contract"]),
                side=row["action"].lower(),
                quantity=str(row["quantity"]),
                order_type={"MKT": "market", "LMT": "limit", "STP": "stop"}[
                    row["order_type"]
                ],
                limit_price=row["limit_price"],
                stop_price=row.get("stop_price"),
                time_in_force=row["time_in_force"].lower(),
            )
            if row["client_id"] != self.config.client_id:
                raise ValueError("IBKR 存在其他客户号的委托，须先核对账户发送归属")
            self.session.register_submission(row["order_id"], row["order_ref"])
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
        if request.condition:
            raise PermissionError("依赖报价的订单必须经账户会话核验")
        return self.submit_checked(request, None)

    def submit_checked(self, request, ready):
        """耗时的持仓及订单检查结束后，发包前复核时限。"""
        if not self.allow_orders or (request.condition and not callable(ready)):
            raise PermissionError("IBKR 只读连接禁止下单")
        validate_order(request, self.symbol_spec(request.symbol))
        effective_quantity = request.quantity
        if request.replaces_order_id:
            previous = [
                order
                for order in self.open_orders()
                if order.order_id == request.replaces_order_id
            ]
            if len(previous) != 1:
                raise ValueError("IBKR 修改缺少当前开放委托证据")
            effective_quantity -= previous[0].filled_quantity
            if effective_quantity <= 0:
                raise ValueError("IBKR 修改后的未成交数量必须为正")
        if request.reduce_only or request.position_id is not None:
            held = sum(
                (
                    p.quantity
                    for p in self.positions()
                    if p.symbol == request.symbol
                    and (
                        request.position_id is None
                        or p.position_id == request.position_id
                    )
                ),
                Decimal(0),
            )
            delta = effective_quantity * (1 if request.side == "buy" else -1)
            if held * delta >= 0 or abs(delta) > abs(held):
                raise ValueError("invalid_reduce_only_position")
        now = datetime.now(UTC)
        instrument = self.instruments[request.symbol]
        original_identity = None
        original_reference = None
        if request.replaces_order_id is not None:
            client, ticket = map(int, request.replaces_order_id.split(":"))
            if client != self.config.client_id:
                raise ValueError("IBKR 修改客户号不符")
            matches = [
                row
                for row in self.session.snapshot()["open_orders"]
                if row["order_id"] == ticket and row["client_id"] == client
            ]
            if len(matches) != 1:
                raise ValueError("IBKR 修改缺少当前开放委托证据")
            previous = matches[0]
            if (
                previous["contract"]["conId"] != instrument.con_id
                or previous["action"].lower() != request.side
                or previous["time_in_force"].lower() != request.time_in_force
                or previous["order_type"]
                != {"market": "MKT", "limit": "LMT", "stop": "STP"}[request.order_type]
            ):
                raise ValueError("IBKR 修改不得改变合约、方向、类型或有效期")
            original_reference = previous["order_ref"]
            original_identity = stable_intent_id(
                "broker_adapter",
                "broker_adapter",
                original_reference,
                instrument.instrument_id,
                TradingIntentAction.SUBMIT,
                0,
            )
            self.executor.restore(
                {
                    **self.executor.bindings,
                    original_identity: {
                        "client_id": client,
                        "order_id": ticket,
                        "order_ref": original_reference,
                        "con_id": instrument.con_id,
                        "side": request.side,
                        "time_in_force": previous["time_in_force"],
                    },
                }
            )
        identity = stable_intent_id(
            "broker_adapter",
            "broker_adapter",
            request.client_order_id,
            instrument.instrument_id,
            TradingIntentAction.REPLACE
            if original_identity
            else TradingIntentAction.SUBMIT,
            0,
        )
        intent = TradingIntent(
            intent_id=identity,
            run_id="broker_adapter",
            strategy_id="broker_adapter",
            decision_event_id=request.client_order_id,
            sequence=0,
            action=TradingIntentAction.REPLACE
            if original_identity
            else TradingIntentAction.SUBMIT,
            replaces_intent_id=original_identity,
            purpose="protective_stop"
            if request.order_type == "stop"
            else ("entry" if request.side == "buy" else "exit"),
            instrument_id=instrument.instrument_id,
            con_id=instrument.con_id,
            side=request.side,
            order_type=request.order_type,
            quantity=float(request.quantity),
            limit_price=float(request.limit_price)
            if request.limit_price is not None
            else None,
            stop_price=float(request.stop_price)
            if request.stop_price is not None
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
        prepared = self.executor.prepare(intent)
        reference = original_reference or request.client_order_id
        prepared.order.orderRef = reference
        prepared.identity["order_ref"] = reference
        if ready is not None and not ready():
            return BrokerOrderStatus(
                order_id="retired:" + request.client_order_id,
                request=request,
                state="canceled",
                broker_status="condition_unavailable",
            )
        row = self.executor.send_prepared(prepared)
        return BrokerOrderStatus(
            order_id=f"{row['client_id']}:{row['order_id']}",
            request=request,
            state="open",
            broker_status="submitted",
        )

    def cancel_order(self, order_id):
        """经原会话已核验归属的客户号撤单，拒绝跨客户会话。"""
        if not self.allow_orders:
            raise PermissionError("IBKR 只读连接禁止撤单")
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

    def wait_for_order(
        self, order_id, *, statuses, timeout=15, stop_price=None, quantity=None
    ):
        """只用已核验订单回报确认提交、改单或撤单，不凭委托列表缺席推测成功。"""
        client, ticket = map(int, order_id.split(":"))
        if client != self.config.client_id:
            raise ValueError("IBKR 订单回报客户号不符")
        deadline = time.monotonic() + timeout
        with self.session.condition:
            while True:
                terms = self.session.terms.get(ticket)
                status = self.session.statuses.get(ticket)
                if terms is not None:
                    status = status or terms["status"]
                    price_matches = stop_price is None or Decimal(
                        str(terms.get("stop_price"))
                    ) == Decimal(str(stop_price))
                    quantity_matches = quantity is None or Decimal(
                        str(terms.get("quantity"))
                    ) == Decimal(str(quantity))
                    if status in statuses and price_matches and quantity_matches:
                        return {
                            **terms,
                            "status": status,
                            "filled_quantity": self.session.filled.get(ticket, 0),
                        }
                    if status in {"Inactive", "Rejected"} and status not in statuses:
                        raise RuntimeError("IBKR 委托被明确拒绝")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("IBKR 缺少指定订单的真实确认回报")
                self.session.condition.wait(min(remaining, 0.1))

    def order_status(self, order_id, request):
        """核对原票真实回报及条款，订单列表缺席不能充当成交或撤单证据。"""
        client, ticket = map(int, order_id.split(":"))
        if client != self.config.client_id:
            raise ValueError("IBKR 原票客户号不符")
        if ticket not in self.session.owned:
            snapshot = self.session.snapshot()
            matches = [
                row
                for row in (
                    *snapshot["open_orders"],
                    *snapshot.get("completed_orders", ()),
                )
                if row["order_id"] == ticket and row["client_id"] == client
            ]
            if not matches and self.native.history is not None:
                filled = self.native.history.completed_fill(order_id, request)
                if filled is not None:
                    return filled
                canceled = self.native.history.completed_cancellation(order_id, request)
                if canceled is not None:
                    return canceled
            if len(matches) != 1:
                raise ValueError("IBKR 缺少原票唯一权威回执")
            row = matches[0]
            self.symbol_spec(request.symbol)
            if (
                row["contract"]["conId"] != self.instruments[request.symbol].con_id
                or row["action"].lower() != request.side
                or not row["order_ref"]
                or (
                    request.replaces_order_id is None
                    and row["order_ref"] != request.client_order_id
                )
            ):
                raise ValueError("IBKR 原票条款或客户身份不符")
            self.session.register_submission(ticket, row["order_ref"])
            self.session.snapshot()
        elif ticket not in self.session.terms:
            self.session.snapshot()
        row = self.wait_for_order(
            order_id,
            statuses={
                "Submitted",
                "PreSubmitted",
                "Filled",
                "Cancelled",
                "ApiCancelled",
                "Inactive",
                "Rejected",
            },
            stop_price=request.stop_price,
            quantity=request.quantity,
        )
        status = row["status"]
        if (
            row["order_type"]
            != {"market": "MKT", "limit": "LMT", "stop": "STP"}[request.order_type]
            or row["time_in_force"].lower() != request.time_in_force
            or (
                request.limit_price is not None
                and Decimal(str(row["limit_price"])) != request.limit_price
            )
        ):
            raise ValueError("IBKR 原票类型、有效期或限价未确认")
        filled = Decimal(str(row["filled_quantity"]))
        if filled > request.quantity or (
            status == "Filled" and filled != request.quantity
        ):
            raise ValueError("IBKR 累计成交与原票数量不一致")
        state = (
            "filled"
            if status == "Filled"
            else "canceled"
            if status in {"Cancelled", "ApiCancelled"}
            else "rejected"
            if status in {"Inactive", "Rejected"}
            else "partially_filled"
            if filled
            else "open"
        )
        return BrokerOrderStatus(
            order_id=order_id,
            request=request,
            state=state,
            filled_quantity=filled,
            broker_status=status,
        )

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
