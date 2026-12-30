"""将既有 IBKR 会话、VN.py 执行器和 Flex 流水读取器投影为通用券商协议。"""

import queue
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from qrs.brokers.accounts.read_timing import measure_read
from qrs.brokers.contracts import (
    AccountSnapshotChanged,
    BrokerAccountSnapshot,
    BrokerCapabilities,
    BrokerHealth,
    BrokerOrderRequest,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerQuote,
    BrokerStatementEntry,
    BrokerSymbolSpec,
    QuoteUnavailable,
    validate_interval,
    validate_order,
)

from .ibkr import IbkrConnectionConfig
from .ibkr_session import BrokerSession, stock_symbol
from .order_evidence import lookup, matches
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
        self.market_reader = None
        self.allow_orders = allow_orders
        self.executor = VnpyIbkrOrderExecutor(self.session, {})
        self.specs, self.instruments = {}, {}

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
            self.close_market_stream()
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

    def same_carry(self, prior):
        """隔夜只重建原模拟账户连接。账户合同、客户号、报表口径和网关均须保持。"""
        return (
            self.allow_orders
            and prior.allow_orders
            and self.config.environment == "paper"
            and self.config == prior.config
            and self.session is not prior.session
            and self.execution_timezone == prior.execution_timezone
            and self.execution_reports == prior.execution_reports
            and self.report_timezone == prior.report_timezone
            and self.statement_source == self.native.statements
            and self.quote_source == self.native.quote
            and self.market_reader is None
            and self.market_stream is None
            and prior.session.connection_lease is None
            and prior.session.account_subscription_lease is None
        )

    def carry_reconnectable(self, error):
        """无活动行情的模拟盘隔夜只接续已定位的传输中断或本次整户超时。"""
        session = self.session
        if (
            self.config.environment != "paper"
            or not self.allow_orders
            or session.read_only_observer
            or session.callback_invalid
            or session.client_id_busy
            or self.market_stream is not None
            or self.market_reader is not None
            or self.statement_source != self.native.statements
            or self.quote_source != self.native.quote
            or getattr(error, "outcome_unknown", False)
        ):
            return False
        if not session.failure and session.snapshot_failure is error:
            return isinstance(error, TimeoutError)
        return bool(
            session.transport_lost
            and session.transport_failure
            and "code=1300," not in session.transport_failure
            and session.failure == session.transport_failure
            and (
                str(error) == session.transport_failure
                or error is session.snapshot_failure
            )
        )

    def verify_carry_contracts(self, prior, specs):
        """重核原组合的身份和交易阶梯。滚动日期的开闭表留给次日授权单独复验。"""
        dates = {"trading_hours", "liquid_hours"}
        for symbol, spec in specs.items():
            if self.symbol_spec(symbol) != spec or self.instruments[symbol].model_dump(
                exclude=dates
            ) != prior.instruments[symbol].model_dump(exclude=dates):
                raise PermissionError("隔夜原票合约、价格阶梯或标的变化")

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

    @staticmethod
    def capabilities():
        """原生股票适配支持整股市价、限价及同票修改保护单。"""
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

    def recorded_spec(self, symbol):
        """只给账户展示提供已有合约事实，不为未知标的发起查询。"""
        return self.specs.get(symbol)

    def symbol_spec(self, symbol):
        """使用原合约资格查询，冻结真实合约及完整价格阶梯。"""
        if symbol not in self.specs:
            instrument, contract, rules = self.session.qualify(symbol)
            if not rules:
                raise ValueError("IBKR 缺少价格阶梯")
            if instrument.symbol != symbol or contract.conId != instrument.con_id:
                raise ValueError("资格查询返回合约与请求不一致")
            instrument = instrument.with_market_rule(rules)
            self.instruments[symbol] = instrument
            self.executor.contracts[instrument.con_id] = contract
            self.executor.price_rules[instrument.con_id] = rules
            self.specs[symbol] = BrokerSymbolSpec(
                symbol=symbol,
                contract_size=instrument.multiplier,
                volume_min=1,
                volume_step=1,
                price_tick=str(instrument.min_tick),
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
        return instrument.with_market_rule(rules)

    def subscription_instruments(self, symbols):
        """按请求顺序返回同一连接实际核验的证券映射。"""
        for symbol in symbols:
            self.symbol_spec(symbol)
        return tuple(self.instruments[symbol] for symbol in symbols)

    def require_regular_session(self, symbols, opened, closed, template):
        """用本次资格原件核对每只美股的常规时段、路由、订单类型及存续条件。"""
        self.capabilities().require_portfolio(template)
        names = {"market": "MKT", "limit": "LMT", "stop": "STP"}
        required = {"DAY"} | {
            names[key] for key in getattr(template, "required_order_types", ("limit",))
        }
        if "STP" in required:
            required.add("GTC")
        if (
            not symbols
            or opened.tzinfo is None
            or closed.tzinfo is None
            or not opened < closed
        ):
            raise ValueError("缺少当日合约或明确常规时段")
        evidence = {}
        ids = set()
        for symbol in symbols:
            if symbol in self.specs:
                new, contract, rules = self.session.qualify(symbol)
                if new.with_market_rule(rules) != self.instruments[symbol]:
                    raise ValueError(f"{symbol} 合约或价格阶梯已改变")
            else:
                self.symbol_spec(symbol)
                contract = self.executor.contracts[self.instruments[symbol].con_id]
            (original,) = self.session.details[self.session.request_sequence]
            zone = ZoneInfo(original.timeZoneId)
            local = opened.astimezone(zone)
            span = f"{local:%Y%m%d:%H%M}-{closed.astimezone(zone):%Y%m%d:%H%M}"
            hours = [
                item
                for item in original.liquidHours.split(";")
                if item.startswith(f"{local:%Y%m%d}:")
            ]
            if (
                original.contract is not contract
                or symbol in evidence
                or contract.conId != self.instruments[symbol].con_id
                or contract.conId in ids
                or contract.conId <= 0
                or contract.symbol != stock_symbol(symbol)
                or (contract.exchange, contract.secType, contract.currency)
                != ("SMART", "STK", "USD")
                or "SMART" not in original.validExchanges.split(",")
                or not required <= set(original.orderTypes.split(","))
                or hours != [span]
                or any(t.second or t.microsecond for t in (opened, closed))
            ):
                raise ValueError(f"{symbol} 合约身份、时段、路由或订单能力不符")
            ids.add(contract.conId)
            evidence[symbol] = dict(
                contract=contract.conId,
                time_zone=original.timeZoneId,
                liquid=span,
                order_types=original.orderTypes,
                venue=contract.primaryExchange,
            )
        return evidence

    def open_market_reader(self, client_id):
        """在同一模拟登录内以单独客户号只收行情，不进入账户订阅、订单与恢复流程。"""
        from .connection_profiles import ConnectionProfiles

        config = self.config
        if (
            config.environment.value != "paper"
            or not config.gateway_id
            or not config.profile_id
            or type(client_id) is not int
            or not 0 < client_id < 2**31
            or client_id == config.client_id
            or self.market_stream is not None
            or any(
                p.gateway_id == config.gateway_id and p.client_id == client_id
                for p in ConnectionProfiles().all()
            )
        ):
            raise PermissionError("盘前行情需要同一模拟网关未占用的专属客户号")
        config.verify_identity(config.environment, config.account_digest)
        reader = type(self)(
            config=config.model_copy(update={"client_id": client_id}),
            environment="paper",
            allow_orders=False,
        )
        reader.begin_observation()
        reader.session.start()
        return reader

    def attach_market_reader(self, reader):
        """接手同一持续行情。只转发账户唤醒，两个客户号的行情请求和委托号分别管理。"""
        if (
            self.market_stream is not None
            or self.session.market_provider is not None
            or self.config.environment.value != "paper"
            or reader.config.client_id == self.config.client_id
            or reader.config.model_copy(update={"client_id": self.config.client_id})
            != self.config
            or reader.allow_orders
            or not reader.session.read_only_observer
            or reader.session.account_subscription_lease is not None
            or reader.session.owned
            or reader.market_stream is None
            or reader.market_stream is not reader.session.market_provider
            or not reader.health().healthy
            or not self.health().healthy
            or not reader.instruments
            or any(
                self.instruments.get(k) != item
                for k, item in reader.instruments.items()
            )
        ):
            raise PermissionError("行情与发送连接的账户、核验合约、权限或进度不匹配")
        self.market_reader = reader
        self.market_stream = reader.market_stream
        self.session.account_wakeup = reader.market_stream.wake_account

    def close_market_stream(self):
        """只撤当日行情并解绑接收者，保留原生账户连接。"""
        if getattr(self, "market_reader", None) is not None:
            reader, self.market_reader = self.market_reader, None
            self.session.account_wakeup = None
            self.market_stream = None
            reader.disconnect()
            return
        stream = self.market_stream
        if stream is not None:
            stream.close()
            if self.session.market_provider is stream:
                self.session.market_provider = None
            self.market_stream = None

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

    def prioritize_protection_quote(self, symbol, max_age):
        """模拟盘只有原行情连接能刷新保护所需的报价，不另借席位。"""
        if self.config.environment.value == "paper" and self.market_stream is not None:
            self.market_stream.prioritize_protection_quote(symbol, max_age)

    def protection_quote_ready(self, symbol, since, now, max_age):
        """仅检查原行情连接上的新双边。复核仍须经过完整发送检查。"""
        stream = self.market_stream
        if self.config.environment.value != "paper" or stream is None:
            return False
        try:
            quote = stream.broker_quote(symbol)
        except QuoteUnavailable:
            return False
        return (
            self.market_stream is stream
            and quote.symbol == symbol
            and since < quote.observed_at <= now
            and (now - quote.observed_at).total_seconds() <= max_age
        )

    def account_snapshot(self):
        """资金来自原账户完整快照，缺少基币现金时失败。"""
        return self._account_from(self.session.snapshot())

    def account_snapshot_pending(self) -> bool:
        """同一连接有未结束的整户查询时，发送风控还不能发起下一次读取。"""
        session = self.session
        with session.condition:
            return session.account_refreshing

    def submission_guard(self):
        """绑定风控开始时的连接及外部变化水位，允许同一次提交完成必要独立查询。"""
        session = self.session
        with session.condition:
            generation = session.observation_generation

        def verify():
            """订单、成交、账户变化或连接中断后不再使用原风险判断。"""
            with session.condition:
                if (
                    self.session is not session
                    or session.observation_generation != generation
                    or session.transport_lost
                    or session.failure
                    or session.account_refreshing
                    or not session.client.isConnected()
                ):
                    raise RuntimeError("IBKR 风控期间账户状态发生变化")

        return verify

    def protection_snapshot(self, request):
        """为单次保护提交取得一批净仓、在途和现金，返回只对本次尝试有效的复核函数。"""
        batch, version, raw = self._read_snapshot(with_evidence=True)
        session = self.session

        def current():
            """连接、订单、逐笔、资金、估值或查询代次改变均使本次证据失效。"""
            with session.condition:
                if (
                    session is not self.session
                    or version
                    != (
                        session,
                        session.observation_generation,
                        session.execution_request,
                    )
                    or session.valuation_generation != raw["valuation_generation"]
                    or session.transport_lost
                    or session.failure
                    or session.account_refreshing
                    or not session.client.isConnected()
                ):
                    raise AccountSnapshotChanged("保护核验期间账户改变")

        current()
        prior = None
        for row in raw["open_orders"]:
            if request.replaces_order_id == f"{row['client_id']}:{row['order_id']}":
                if prior is not None or row["status"] not in {
                    "Submitted",
                    "PreSubmitted",
                }:
                    raise ValueError("IBKR 修改缺少唯一已受理的原票")
                prior = row
        if request.replaces_order_id and not prior:
            raise ValueError("IBKR 修改缺少原票")
        return batch, current, prior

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
                if (
                    self._portfolio_version
                    and self._portfolio_version[0] is self.session
                    and not self.session.failure
                    and not self.session.transport_lost
                    and self.session.client.isConnected()
                    and not self.session.account_refreshing
                ):
                    raise AccountSnapshotChanged("IBKR 组合截面已发生变化")
                raise RuntimeError("IBKR 组合截面已发生变化")

    def observation_snapshot(self):
        """一次观察共享一次完整读取。原币现金另查，期间有变动只重读一次。"""
        batch, _ = self._read_snapshot()
        return batch

    def confirmed_executions(self, tickets, seen):
        """只交付当前连接的可归属成交，原始回报先落入账户库，不查询历史报表。"""
        if self.statement_source != self.native.statements or not self.native.history:
            return []
        return self.native.confirmed_executions(tickets, seen)

    def prior_fees(self, seen, consumed, boundary):
        """从当前账户原件投递尚未核销的隔夜费用。"""
        if self.statement_source != self.native.statements or not self.native.history:
            raise PermissionError("跨日实收需原生账户流水")
        return self.native.history.prior_fees(seen, consumed, boundary)

    def decision_batch(self, since, clock):
        """一次完整下载同时提供原生组合和逐笔回报，只授权给本轮空闲决策。"""
        if (
            self.statement_source != self.native.statements
            or not self.execution_timezone
        ):
            return None
        start = clock.now()
        if start < since:
            return None
        batch, version, raw = self._read_snapshot(with_evidence=True)
        self._portfolio_version = version
        self.require_portfolio_current()
        until = clock.now()
        if self.native.day_start(until) != self.native.day_start(start):
            raise AccountSnapshotChanged("决策整户核验跨过交易日")
        entries = self.native.statements(
            since, until + timedelta(microseconds=1), complete_snapshot=raw
        )
        self.require_portfolio_current()
        self._decision_evidence = batch, version, self._coverage(batch, version, raw)
        self._decision_raw = raw
        return batch, until, entries

    @staticmethod
    def _coverage(view, version, batch):
        """同代账户和流水读取的实际覆盖，原币已结算与总额单列。"""
        return dict(
            request=version[2],
            generation=version[1],
            started_at=batch["started_at"],
            completed_at=batch["completed_at"],
            account=True,
            positions=True,
            orders=True,
            executions=True,
            completed_orders=True,
            currencies=sorted(view[0].cash_by_currency or {}),
            settled=bool(view[0].settled_by_currency),
        )

    def confirmed_order_batch(self, batch, ticket, request):
        """只从同轮原票、永久编号和逐笔成交重建有效状态。证据不足返回独立原票查询。"""
        proof = getattr(self, "_decision_evidence", None)
        if not proof or batch is not proof[0]:
            return None
        client, number = map(int, ticket.split(":"))
        if client != self.config.client_id or request.symbol not in self.instruments:
            raise ValueError("IBKR 批内委托身份不符")
        self.require_portfolio_current()
        status = lookup(
            self._decision_raw,
            request,
            client,
            self.instruments[request.symbol].con_id,
            ticket=number,
        )
        if status is not None and (
            status.order_id != ticket or status.request != request
        ):
            raise ValueError("IBKR 批内原票条款变化")
        return status

    def take_observation_proof(self, batch):
        """普通通知仅消费本轮传入的同一对象，断线和代次变化均须重新核实。"""
        proof, self._decision_evidence = getattr(self, "_decision_evidence", None), None
        if (
            proof is None
            or proof[0] is not batch
            or proof[1] != self._portfolio_version
        ):
            return None
        with self.session.condition:
            if proof[1] != (
                self.session,
                self.session.observation_generation,
                self.session.execution_request,
            ):
                return None
        self.require_portfolio_current()
        return proof[2]

    def _snapshot_start(self):
        """原生查询开始前固定会话、变化水位、请求序号及起始时钟。"""
        session = self.session
        with session.condition:
            return (
                session,
                session.observation_generation,
                session.execution_request,
                datetime.now(UTC),
            )

    def _checked_snapshot(self, batch, start_info):
        """同步与轮询路径共用完整性检查，变化期间的快照不可用于覆盖通知。"""
        session, generation, previous, start = start_info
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
        try:
            positions = self._positions_from(batch)
        except AccountSnapshotChanged:
            # 持仓和估值由独立回调提供。整批作废，沿用同步与轮询共有的有限重读。
            return None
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
                result = ((account, positions, self._orders_from(batch)), version)
                return (*result, batch)
        return None

    def _settling(self, session, *, after_fill=False):
        """账户变化后合并密集回报。仅近期新成交允许第二次稳定等待。"""
        deadline = time.monotonic() + (1.5 if after_fill else 0.4)
        generation = None
        while True:
            with session.condition:
                if (
                    session is not self.session
                    or session.failure
                    or session.transport_lost
                    or not session.client.isConnected()
                    or session.account_refreshing
                ):
                    raise RuntimeError("IBKR 账户重读前连接或请求变化")
                now = time.monotonic()
                if generation != session.observation_generation:
                    generation = session.observation_generation
                    quiet_until = now + (0.5 if after_fill else 0.1)
                if now >= quiet_until:
                    return
                if now >= deadline:
                    raise AccountSnapshotChanged(
                        f"IBKR 账户持续变化，须重新核对 "
                        f"{getattr(session, 'last_observation_change', None)}"
                    )
            yield min(quiet_until, deadline) - now

    @staticmethod
    def _recent_fill(session):
        """只认可本会话近五秒新登记的同账户成交。历史查询重放不会刷新时钟。"""
        with session.condition:
            at = getattr(session, "last_new_fill_at", None)
            return at is not None and 0 <= time.monotonic() - at <= 5

    def _read_snapshot(self, *, with_evidence=False):
        """普通变化重读一次。新成交密集到达时最多再完整核验一次，拒绝混合截面。"""
        original = self.session
        for attempt in range(3):
            if attempt == 2 and not self._recent_fill(original):
                break
            if attempt:
                for delay in self._settling(original, after_fill=attempt == 2):
                    time.sleep(delay)
            origin = self._snapshot_start()
            if origin[0] is not original:
                raise RuntimeError("IBKR 账户重读期间会话变化")
            checked = self._checked_snapshot(origin[0].snapshot(), origin)
            if checked is not None:
                return checked if with_evidence else checked[:2]
        raise AccountSnapshotChanged(
            f"IBKR 观察期间连续变化，须重新核对 "
            f"{getattr(original, 'last_observation_change', None)}"
        )

    def poll_observation(self):
        """单连接普通观察的生成器。每次未齐即交还调用者，不发布采集中间态。"""
        original = self.session
        for attempt in range(3):
            if attempt == 2 and not self._recent_fill(original):
                break
            if attempt:
                for _ in self._settling(original, after_fill=attempt == 2):
                    yield None
            origin = self._snapshot_start()
            if origin[0] is not original:
                raise RuntimeError("IBKR 账户重读期间会话变化")
            session = origin[0]
            reader = session.collect_snapshot()
            while (batch := next(reader)) is None:
                yield None
            checked = self._checked_snapshot(batch, origin)
            if checked is not None:
                view, version, _ = checked
                yield (
                    view,
                    self._coverage(view, version, batch),
                )
                return
        raise AccountSnapshotChanged(
            f"IBKR 观察期间连续变化，须重新核对 "
            f"{getattr(original, 'last_observation_change', None)}"
        )

    def _account_from(self, snapshot):
        """基币估值与独立原币现金均须完整。"""
        account = snapshot["account"]
        currency = account["currency"]
        with measure_read("currency_balances"):
            if isinstance(self.session, BrokerSession):
                balances, settled = self.session.cash_balances(with_settled=True)
            else:
                balances, settled = self.session.cash_balances(), None
        return BrokerAccountSnapshot(
            account_id=self.config.account_digest,
            currency=currency,
            cash=snapshot["account_values"][f"TotalCashValue:{currency}"],
            cash_by_currency=balances,
            settled_by_currency=settled,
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
                raise AccountSnapshotChanged("IBKR 持仓数量与账户估值未对齐")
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
        """不依赖触价的请求也必须由同一原生执行器发送。"""
        if request.condition:
            raise PermissionError("依赖报价的订单必须经账户会话核验")
        return self.submit_checked(request, None)

    def submit_checked(self, request, ready, *, protection=None):
        """耗时的持仓及订单检查结束后，发包前复核时限。"""
        if not self.allow_orders or (request.condition and not callable(ready)):
            raise PermissionError("IBKR 只读连接禁止下单")
        validate_order(request, self.symbol_spec(request.symbol))
        effective_quantity = request.quantity
        if request.replaces_order_id:
            previous = [
                order
                for order in (protection[0][2] if protection else self.open_orders())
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
                    for p in (protection[0][1] if protection else self.positions())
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
        instrument = self.instruments[request.symbol]
        original = None
        if request.replaces_order_id is not None:
            client, ticket = map(int, request.replaces_order_id.split(":"))
            if client != self.config.client_id:
                raise ValueError("IBKR 修改客户号不符")
            matches = [
                row
                for row in (
                    [protection[2]]
                    if protection
                    else self.session.snapshot()["open_orders"]
                )
                if row["order_id"] == ticket and row["client_id"] == client
            ]
            if len(matches) != 1:
                raise ValueError("IBKR 修改缺少当前开放委托证据")
            previous = matches[0]
            if (
                not request.original_client_id
                or request.original_client_id != previous.get("order_ref")
                or previous.get("perm_id", 0) <= 0
            ):
                raise ValueError("IBKR 修改原单的客户引用或永久编号不符")
            if (
                previous["contract"]["conId"] != instrument.con_id
                or previous["action"].lower() != request.side
                or previous["time_in_force"].lower() != request.time_in_force
                or previous["order_type"]
                != {"market": "MKT", "limit": "LMT", "stop": "STP"}[request.order_type]
            ):
                raise ValueError("IBKR 修改不得改变合约、方向、类型或有效期")
            original = dict(
                client_id=client,
                order_id=ticket,
                order_ref=previous["order_ref"],
                con_id=instrument.con_id,
                side=request.side,
                time_in_force=previous["time_in_force"],
            )
        prepared = self.executor.prepare(request, instrument.con_id, original=original)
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

    def lookup_submission(self, request, start, end, *, original=None):
        """只认写前登记的同一原票和新条款，缺席或仍见旧条款均保留未知。"""
        if request.replaces_order_id:
            from .order_evidence import confirmed_change

            if not original:
                return None
            self.symbol_spec(request.symbol)
            snapshot = self.session.snapshot()
            if (
                snapshot["account_digest"] != self.config.account_digest
                or snapshot["client_id"] != self.config.client_id
            ):
                raise ValueError("IBKR 改单核对账户或连接身份不符")
            return confirmed_change(
                snapshot,
                request,
                original,
                self.config.client_id,
                self.instruments[request.symbol].con_id,
            )
        self.symbol_spec(request.symbol)
        return lookup(
            self.session.snapshot(),
            request,
            self.config.client_id,
            self.instruments[request.symbol].con_id,
        )

    def cancel_checked(self, order_id, root, request):
        """最后一刻在相同客户连接核验原票，外部委托不可沿此入口自动绑定。"""
        if not self.allow_orders:
            raise PermissionError("IBKR 只读连接禁止撤单")
        from ibapi.order_cancel import OrderCancel

        client, ticket = map(int, order_id.split(":"))
        if client != self.config.client_id or ticket <= 0:
            raise ValueError("IBKR 撤单客户号不符")
        self.symbol_spec(request.symbol)
        rows = [
            v
            for v in self.session.snapshot()["open_orders"]
            if v["client_id"] == client and v["order_id"] == ticket
        ]
        if (
            len(rows) != 1
            or rows[0].get("order_ref") != root
            or rows[0].get("perm_id", 0) <= 0
            or not matches(rows[0], request, self.instruments[request.symbol].con_id)
        ):
            raise ValueError("IBKR 撤单原始引用或条款不符")
        self.session.register_submission(ticket, root)
        self.session._verify_order(ticket, rows[0]["perm_id"])
        self.session.client.cancelOrder(ticket, OrderCancel())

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

    def execution_times(self, entries):
        """只引用当前连接收到的原始逐笔时刻，历史报表缺失的时钟保持未知。"""
        with self.session.condition:
            return {
                entry.entry_id: dict(
                    broker_at=entry.occurred_at.isoformat(),
                    first_received_ns=self.session.execution_origins[identity][1],
                )
                for entry in entries
                if entry.entry_id.startswith("ibkr-execution:")
                and (identity := entry.entry_id.removeprefix("ibkr-execution:"))
                in self.session.execution_origins
            }

    def order_times(self, receipt):
        """实际客户端写入与同一票、同一版已受理条款的回调分别保留时间。"""
        row = self.executor.bindings.get(receipt.request.client_order_id, {})
        if not row or not row.get("client_called_ns"):
            return {}
        result = {
            k: row[k] for k in ("client_called_ns", "client_returned_ns") if k in row
        }
        with self.session.condition:
            terms = self.session.terms.get(row["order_id"])
            if (
                terms
                and terms.get("received_ns", 0) >= row["client_called_ns"]
                and terms["status"] in {"Submitted", "PreSubmitted"}
                and terms["intent_id"] == row["order_ref"]
                and terms["con_id"] == row["con_id"]
                and terms["order_type"] == row["order_type"]
                and terms["side"] == row["side"]
                and terms["time_in_force"] == row["time_in_force"]
                and terms["outside_regular_hours"] == row["outside_regular_hours"]
                and all(
                    (Decimal(str(terms[k])) if terms.get(k) is not None else None)
                    == getattr(receipt.request, k)
                    for k in ("quantity", "stop_price", "limit_price")
                )
            ):
                result["accepted_terms_ns"] = terms["received_ns"]
        return result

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
                if terms is not None:
                    from .order_evidence import effective_status

                    status = effective_status(
                        terms, self.session.status_reports.get(ticket)
                    )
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
        root = request.original_client_id or request.client_order_id
        if (
            self.native.history is not None
            and not request.original_client_id
            and request.replaces_order_id
        ):
            root = self.native.history.original_reference(order_id, request)
        if (
            self.session.owned.get(ticket) != root
            or ticket not in self.session.terms
            or self.session.terms[ticket].get("quantity") == 0
        ):
            if self.native.history is not None:
                archived = self.native.history.completed_fill(
                    order_id, request
                ) or self.native.history.completed_cancellation(order_id, request)
                if archived is not None:
                    return archived
            snapshot = self.session.snapshot()
            if not any(
                row.get("order_ref") == root and row.get("perm_id", 0) > 0
                for name in ("open_orders", "completed_orders", "executions")
                for row in snapshot.get(name, ())
            ):
                raise ValueError("IBKR 缺少原票唯一权威回执")
            self.symbol_spec(request.symbol)
            observed = lookup(
                snapshot,
                request.model_copy(update={"original_client_id": root})
                if request.replaces_order_id
                else request,
                client,
                self.instruments[request.symbol].con_id,
                ticket=ticket,
            )
            if observed is not None:
                return observed.model_copy(update={"request": request})
            raise ValueError("IBKR 缺少原票唯一权威回执")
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
        if row.get("intent_id") != root or row.get("perm_id", 0) <= 0:
            raise ValueError("IBKR 回执客户引用或永久编号不符")
        if (
            row.get("side") != request.side
            or row.get("outside_regular_hours") is not False
            or (
                request.symbol in self.instruments
                and row["con_id"] != self.instruments[request.symbol].con_id
            )
            or row["order_type"]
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
