"""零账户本地模拟券商；每次撮合在 SQLite WAL 事务内提交现金、仓位及流水。

支持多空现金与净额保证金账户。报价可由 DataFeed 回放或回调注入，报价时间和流动性
预算持久化，进程重启与重复报价不会重复成交。滑点受限价保护。
"""

import json
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from qrs.brokers.adapters.simulated.accounting import (
    account_values,
    liquidation_mark,
    position_change,
)
from qrs.brokers.contracts import (
    BrokerAccountSnapshot,
    BrokerCapabilities,
    BrokerFillRecord,
    BrokerHealth,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerQuote,
    BrokerStatementEntry,
    BrokerSymbolSpec,
    validate_interval,
    validate_order,
)
from qrs.data.instruments.clock import SimulationClock, SystemClock, aware

_ACTIVE = "json_extract(body, '$.state') IN ('open', 'partially_filled')"


def _active_orders(db, symbol=None):
    """活动索引只筛选候选行。成交先后仍按原始入库顺序，改单保留同一票。"""
    sql = (
        f"SELECT body FROM paper_orders INDEXED BY paper_active_orders WHERE {_ACTIVE}"
    )
    params = ()
    if symbol is not None:
        sql += " AND json_extract(body, '$.request.symbol')=?"
        params = (symbol,)
    return db.execute(sql + " ORDER BY rowid", params).fetchall()


def _submitted(db, request, *, lookup=False):
    """查本次请求或已替换身份。旧条款不能作为当前保护，也不得重新开票。"""
    client_id = request.client_order_id
    row = db.execute(
        "SELECT body FROM paper_orders WHERE client_id=?", (client_id,)
    ).fetchone()
    if row:
        current = BrokerOrderStatus.model_validate_json(row[0])
        if current.request != request:
            if lookup:
                raise ValueError("paper_order_receipt_mismatch")
            raise ValueError("客户订单身份重复且内容不符")
        return current
    # 已有账本可能只有最新条款，保留其中可核实的原始客户号。
    previous = db.execute(
        "SELECT 1 FROM paper_replaced_orders WHERE client_id=? "
        "UNION ALL SELECT 1 FROM paper_orders "
        "WHERE json_extract(body, '$.request.original_client_id')=? LIMIT 1",
        (client_id, client_id),
    ).fetchone()
    if previous:
        raise ValueError("paper_order_superseded")
    return None


class PaperSimBroker:
    """独立 SQLite 文件对应一个部署，全部金额使用 Decimal 计算。"""

    adapter_id = "paper_sim"

    def __init__(
        self,
        database: Path | str,
        symbols: dict[str, BrokerSymbolSpec | dict],
        initial_cash: Decimal | str = "100000",
        currency: str = "USD",
        commission_bps: Decimal | str = "0",
        slippage_bps: Decimal | str = "0",
        quote_source=None,
        account_id: str = "paper_sim",
        session_timezone: str = "UTC",
        clock=None,
        account_type: str = "equity_cash",
        allow_short: bool = False,
        short_collateral_rate: Decimal | str = "1.5",
        borrow_rate: Decimal | str = "0",
        financing_rate: Decimal | str = "0",
        margin_schedule: dict[str, list[dict]] | None = None,
        commission_schedule: list[dict] | None = None,
        slippage_per_unit: Decimal | str = "0",
    ):
        """只初始化模拟账户；配置变化不能静默改变已存在账户。"""
        self.clock = clock or SystemClock()
        self.commission_schedule = commission_schedule or []
        previous_fee_time = None
        for entry in self.commission_schedule:
            from datetime import datetime

            moment = aware(datetime.fromisoformat(entry["effective_at"]))
            rate = Decimal(str(entry["commission_bps"]))
            if (
                set(entry) != {"effective_at", "commission_bps"}
                or not rate.is_finite()
                or not 0 <= rate < 10000
                or (previous_fee_time is not None and moment <= previous_fee_time)
            ):
                raise ValueError("手续费时间表无效")
            previous_fee_time = moment
        self.margin_schedule = margin_schedule or {}
        for entries in self.margin_schedule.values():
            previous = None
            for entry in entries:
                from datetime import datetime

                moment = aware(datetime.fromisoformat(entry["effective_at"]))
                initial, maintenance = map(
                    lambda key: Decimal(str(entry[key])),
                    ("initial_margin_rate", "maintenance_margin_rate"),
                )
                if (
                    set(entry)
                    != {
                        "effective_at",
                        "initial_margin_rate",
                        "maintenance_margin_rate",
                    }
                    or not initial.is_finite()
                    or not maintenance.is_finite()
                    or not 0 < maintenance <= initial <= 1
                    or (previous is not None and moment <= previous)
                ):
                    raise ValueError("保证金时间表无效")
                previous = moment

        if type(allow_short) is not bool:
            raise ValueError("allow_short 必须为显式布尔值")
        self.account_type, self.allow_short = account_type, allow_short
        if self.margin_schedule and account_type != "margin_netting":
            raise ValueError("保证金时间表仅适用于 margin_netting")
        self.short_collateral_rate = Decimal(str(short_collateral_rate))
        self.borrow_rate, self.financing_rate = (
            Decimal(str(borrow_rate)),
            Decimal(str(financing_rate)),
        )
        if account_type not in {"equity_cash", "margin_netting"}:
            raise ValueError("不支持的模拟账户类型")
        if (
            not self.short_collateral_rate.is_finite()
            or self.short_collateral_rate < 1
            or any(
                not r.is_finite() or r < 0
                for r in (self.borrow_rate, self.financing_rate)
            )
        ):
            raise ValueError("抵押或融资费率无效")
        self.database = Path(database)
        self.symbols = {
            k: BrokerSymbolSpec.model_validate(v) for k, v in symbols.items()
        }
        self.arca_account = any(spec.arca_segments for spec in self.symbols.values())
        if self.arca_account and (
            currency != "USD"
            or session_timezone != "America/New_York"
            or allow_short
            or account_type != "equity_cash"
            or not all(spec.arca_segments for spec in self.symbols.values())
        ):
            raise ValueError("arca_requires_separate_us_cash_account")
        if any(spec.binance for spec in self.symbols.values()):
            if (
                allow_short
                or account_type != "equity_cash"
                or session_timezone != "UTC"
                or any(
                    not spec.binance or spec.binance.product != "spot"
                    for spec in self.symbols.values()
                )
            ):
                raise ValueError(
                    "Binance 本地现货须为独立 UTC 现金账户，禁止借币与永续混用"
                )
        if set(self.margin_schedule) - set(self.symbols):
            raise ValueError("保证金时间表包含未知标的")
        self.currency, self.account_id = currency, account_id
        self.commission_bps, self.slippage_bps = map(
            lambda value: Decimal(str(value)), (commission_bps, slippage_bps)
        )
        self.slippage_per_unit = Decimal(str(slippage_per_unit))
        if (
            not self.slippage_per_unit.is_finite()
            or self.slippage_per_unit < 0
            or (self.slippage_per_unit and self.slippage_bps)
        ):
            raise ValueError("每单位固定滑点必须非负，且不得与比例滑点并用")
        cash = Decimal(str(initial_cash))
        self.session_timezone = ZoneInfo(session_timezone)
        if (
            not cash.is_finite()
            or cash <= 0
            or any(
                not v.is_finite() or v < 0 or v >= 10000
                for v in (self.commission_bps, self.slippage_bps)
            )
        ):
            raise ValueError("模拟资金和费用参数无效")
        if not self.symbols or any(
            k != s.symbol or s.currency != currency or s.account_mode != "netting"
            for k, s in self.symbols.items()
        ):
            raise ValueError("模拟标的身份、币种或账户模式不符")
        if account_type == "margin_netting" and any(
            s.initial_margin_rate is None
            or s.maintenance_margin_rate is None
            or s.maintenance_margin_rate > s.initial_margin_rate
            for s in self.symbols.values()
        ):
            raise ValueError("期货模拟必须明确初始和维持保证金率")
        self.quote_source, self.connected = quote_source, False
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript(
                "CREATE TABLE IF NOT EXISTS paper_account (id INTEGER PRIMARY KEY, "
                "cash TEXT NOT NULL, config TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS paper_positions (symbol TEXT PRIMARY KEY, "
                "quantity TEXT NOT NULL, average TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS paper_orders (id TEXT PRIMARY KEY, "
                "client_id TEXT UNIQUE NOT NULL, body TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS paper_replaced_orders ("
                "client_id TEXT PRIMARY KEY, body TEXT NOT NULL);"
                "CREATE INDEX IF NOT EXISTS paper_active_orders ON paper_orders("
                f"json_extract(body, '$.request.symbol')) WHERE {_ACTIVE};"
                "CREATE INDEX IF NOT EXISTS paper_order_origins ON paper_orders("
                "json_extract(body, '$.request.original_client_id')) "
                "WHERE json_extract(body, '$.request.original_client_id') IS NOT NULL;"
                "CREATE TABLE IF NOT EXISTS paper_fills "
                "(id TEXT PRIMARY KEY, body TEXT);"
                "CREATE TABLE IF NOT EXISTS paper_statements "
                "(id TEXT PRIMARY KEY, body TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS paper_delistings "
                "(symbol TEXT PRIMARY KEY, at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS paper_quotes (symbol TEXT PRIMARY KEY, "
                "body TEXT NOT NULL, remaining TEXT);"
                "CREATE TABLE IF NOT EXISTS paper_accounting_events "
                "(id TEXT PRIMARY KEY, body TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS paper_daily_snapshots "
                "(day TEXT PRIMARY KEY, body TEXT NOT NULL);"
            )
            config = json.dumps(
                dict(
                    margin_schedule=self.margin_schedule,
                    commission_schedule=self.commission_schedule,
                    account_type=account_type,
                    allow_short=allow_short,
                    short_collateral_rate=str(self.short_collateral_rate),
                    borrow_rate=str(self.borrow_rate),
                    financing_rate=str(self.financing_rate),
                    initial_cash=str(cash),
                    currency=currency,
                    account_id=account_id,
                    session_timezone=session_timezone,
                    commission_bps=str(self.commission_bps),
                    slippage_bps=str(self.slippage_bps),
                    **(
                        {"slippage_per_unit": str(self.slippage_per_unit)}
                        if self.slippage_per_unit
                        else {}
                    ),
                    symbols={
                        k: v.model_dump(mode="json") for k, v in self.symbols.items()
                    },
                ),
                sort_keys=True,
            )
            row = db.execute("SELECT config FROM paper_account WHERE id=1").fetchone()
            if row:
                previous = json.loads(row[0])
                previous["symbols"] = {
                    key: BrokerSymbolSpec.model_validate(value).model_dump(mode="json")
                    for key, value in previous["symbols"].items()
                }
                previous.setdefault("session_timezone", "UTC")
                for key, value in dict(
                    margin_schedule={},
                    commission_schedule=[],
                    account_type="equity_cash",
                    allow_short=False,
                    short_collateral_rate="1.5",
                    borrow_rate="0",
                    financing_rate="0",
                ).items():
                    previous.setdefault(key, value)
                if previous != json.loads(config):
                    raise ValueError("已存在模拟账户的配置不符")
            db.execute(
                "INSERT OR IGNORE INTO paper_account VALUES (1,?,?)",
                (str(cash), config),
            )

    @contextmanager
    def _db(self):
        """串行写事务并确保连接关闭，异常自动回滚。"""
        db = sqlite3.connect(self.database, timeout=30)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def connect(self):
        """启用本地模拟会话。"""
        self.connected = True

    def disconnect(self):
        """关闭会话，持久状态继续保留。"""
        self.connected = False

    def health(self):
        """报告本地会话连接状态。"""
        return BrokerHealth(
            healthy=self.connected,
            state="connected" if self.connected else "disconnected",
        )

    def capabilities(self):
        """现金账户支持市价、限价及小数数量。"""
        return self.configured_capabilities(self.symbols)

    @staticmethod
    def configured_capabilities(symbols):
        """冻结前从规格取得能力，禁止预检创建模拟账本。"""
        if any(spec.arca_segments for spec in symbols.values()):
            return BrokerCapabilities(order_types=("limit",), positions_scoped=True)
        if any(spec.binance for spec in symbols.values()):
            return BrokerCapabilities(
                fractional=True, positions_scoped=True, order_types=("limit",)
            )
        return BrokerCapabilities(
            fractional=True,
            positions_scoped=True,
            order_types=("market", "limit", "stop"),
            order_modification=True,
        )

    def current_commission_bps(self):
        """按事件时钟读取冻结费率时间表。"""
        from datetime import datetime

        rate = self.commission_bps
        for entry in self.commission_schedule:
            if aware(datetime.fromisoformat(entry["effective_at"])) <= self.clock.now():
                rate = Decimal(str(entry["commission_bps"]))
        return rate

    def recorded_spec(self, symbol):
        """只给账户展示提供已有合约事实，不为未知标的发起查询。"""
        return self.symbols.get(symbol)

    def symbol_spec(self, symbol):
        """未知标的明确拒绝。"""
        from datetime import datetime

        spec = self.symbols[symbol]
        for entry in self.margin_schedule.get(symbol, []):
            if aware(datetime.fromisoformat(entry["effective_at"])) <= self.clock.now():
                spec = spec.model_copy(
                    update={
                        key: Decimal(str(entry[key]))
                        for key in ("initial_margin_rate", "maintenance_margin_rate")
                    }
                )
        return spec

    def latest_quote(self, symbol):
        """回调返回真实报价；缺报价时不创造价格。"""
        if self.quote_source is not None:
            quote = BrokerQuote.model_validate(self.quote_source(symbol))
            if quote.symbol != symbol:
                raise ValueError("模拟报价回调标的身份不符")
            self.process_quote(quote)
        with self._db() as db:
            return self._recorded_quote(db, symbol)

    @staticmethod
    def _recorded_quote(db, symbol):
        """从同一事务读取撮合价格，确保与分配流动性时看到的是同一条报价。"""
        row = db.execute(
            "SELECT body FROM paper_quotes WHERE symbol=?", (symbol,)
        ).fetchone()
        if row is None:
            raise ValueError(f"缺少模拟报价: {symbol}")
        return BrokerQuote.model_validate_json(row[0])

    def process_quote(self, quote: BrokerQuote):
        """每条新报价只分配一次流动性，按委托入库顺序撮合。"""
        spec = self.symbol_spec(quote.symbol)
        scope = quote.arca_session
        if scope or self.arca_account:
            if (
                not scope
                or scope.segment not in spec.arca_segments
                or scope.source != spec.arca_source
                or not scope.contains(quote.observed_at)
                or quote.observed_at > self.clock.now()
            ):
                raise ValueError("arca_quote_source_or_session_mismatch")
        if (
            isinstance(self.clock, SimulationClock)
            and quote.observed_at > self.clock.now()
        ):
            raise ValueError("模拟报价尚不可见")
        with self._db() as db:
            row = db.execute(
                "SELECT body FROM paper_quotes WHERE symbol=?", (quote.symbol,)
            ).fetchone()
            if row:
                old = BrokerQuote.model_validate_json(row[0])
                if quote.observed_at < old.observed_at:
                    raise ValueError("模拟报价时间倒退")
                if quote.observed_at == old.observed_at:
                    if quote != old:
                        raise ValueError("相同时刻报价发生冲突")
                    return
            db.execute(
                "INSERT OR REPLACE INTO paper_quotes VALUES (?,?,?)",
                (
                    quote.symbol,
                    quote.model_dump_json(),
                    None
                    if quote.available_volume is None
                    else str(quote.available_volume),
                ),
            )
            rows = _active_orders(db, quote.symbol)
            for (body,) in rows:
                order = BrokerOrderStatus.model_validate_json(body)
                if order.request.symbol == quote.symbol and order.state in {
                    "open",
                    "partially_filled",
                }:
                    if (
                        order.request.submit_before
                        and not order.request.persistent_protection
                        and max(self.clock.now(), quote.observed_at)
                        >= order.request.submit_before
                    ) or (
                        order.request.time_in_force == "day"
                        and not order.request.arca_session
                        and order.submitted_at is not None
                        and order.submitted_at.astimezone(self.session_timezone).date()
                        < quote.observed_at.astimezone(self.session_timezone).date()
                    ):
                        expired = order.model_copy(
                            update={"state": "canceled", "broker_status": "expired"}
                        )
                        db.execute(
                            "UPDATE paper_orders SET body=? WHERE id=?",
                            (expired.model_dump_json(), order.order_id),
                        )
                        continue
                    self._match(db, order, quote)

    def submit_order(self, request):
        """客户订单身份幂等；每次提交同步提交全部记账事实。"""
        if not self.connected:
            raise RuntimeError("模拟券商未连接")
        validate_order(request, self.symbol_spec(request.symbol), at=self.clock.now())
        if request.position_id is not None:
            raise ValueError("净额模拟账户不接受 position_id")
        if self.quote_source is not None:
            # 回调能推进撮合。重复请求先查重，外部取价不得持有账本写锁。
            with self._db() as db:
                existing = _submitted(db, request)
                if existing is not None:
                    return existing
            self.latest_quote(request.symbol)
        with self._db() as db:
            existing = _submitted(db, request)
            if existing is not None:
                return existing
            quote = self._recorded_quote(db, request.symbol)
            if request.arca_session and not request.arca_session.executable(
                quote, self.clock.now()
            ):
                raise ValueError("arca_quote_unavailable")
            if request.replaces_order_id is not None:
                previous = db.execute(
                    "SELECT body FROM paper_orders WHERE id=?",
                    (request.replaces_order_id,),
                ).fetchone()
                if previous is None:
                    raise ValueError("replace_order_unknown")
                original = BrokerOrderStatus.model_validate_json(previous[0])
                if original.state not in {"open", "partially_filled"}:
                    raise ValueError("replace_order_terminal")
                root = (
                    original.request.original_client_id
                    or original.request.client_order_id
                )
                if request.original_client_id not in (None, root) or any(
                    getattr(original.request, key) != getattr(request, key)
                    for key in (
                        "symbol",
                        "side",
                        "order_type",
                        "time_in_force",
                        "arca_session",
                        "reduce_only",
                    )
                ):
                    raise ValueError("replace_order_terms_conflict")
                if request.quantity <= original.filled_quantity:
                    raise ValueError("replace_quantity_below_fills")
                db.execute(
                    "INSERT INTO paper_replaced_orders VALUES (?,?)",
                    (original.request.client_order_id, previous[0]),
                )
                order = original.model_copy(update={"request": request})
                db.execute(
                    "UPDATE paper_orders SET client_id=?,body=? WHERE id=?",
                    (request.client_order_id, order.model_dump_json(), order.order_id),
                )
                return self._match(db, order, quote)
            order = BrokerOrderStatus(
                order_id=uuid4().hex,
                request=request,
                state="open",
                submitted_at=self.clock.now(),
            )
            db.execute(
                "INSERT INTO paper_orders VALUES (?,?,?)",
                (order.order_id, request.client_order_id, order.model_dump_json()),
            )
            return self._match(db, order, quote)

    def _match(self, db, order, quote):
        """按可用量部分成交；现金和可卖数量约束包含其他未成交委托。"""
        request = order.request
        now = self.clock.now()
        if (
            request.submit_before
            and now >= request.submit_before
            and not request.persistent_protection
        ):
            raise ValueError("order_outside_effective_interval")
        if request.arca_session and not request.arca_session.executable(quote, now):
            return order
        if db.execute(
            "SELECT 1 FROM paper_delistings WHERE symbol=?", (request.symbol,)
        ).fetchone():
            rejected = order.model_copy(
                update={"state": "rejected", "broker_status": "symbol_delisted"}
            )
            db.execute(
                "UPDATE paper_orders SET body=? WHERE id=?",
                (rejected.model_dump_json(), order.order_id),
            )
            return rejected
        buy = request.side == "buy"
        if request.stop_price is not None and order.broker_status != "stop_triggered":
            touched = (
                quote.ask >= request.stop_price
                if buy
                else quote.bid <= request.stop_price
            )
            if not touched:
                return order
            order = order.model_copy(update={"broker_status": "stop_triggered"})
            db.execute(
                "UPDATE paper_orders SET body=? WHERE id=?",
                (order.model_dump_json(), order.order_id),
            )
        price = (quote.ask if buy else quote.bid) * (
            1 + self.slippage_bps / 10000 * (1 if buy else -1)
        )
        price += self.slippage_per_unit if buy else -self.slippage_per_unit
        if price <= 0:
            raise ValueError("滑点超过成交价格")
        if request.limit_price is not None and (
            (buy and price > request.limit_price)
            or (not buy and price < request.limit_price)
        ):
            return order
        remaining = db.execute(
            "SELECT remaining FROM paper_quotes WHERE symbol=?", (request.symbol,)
        ).fetchone()[0]
        quantity = request.quantity - order.filled_quantity
        if remaining is not None:
            quantity = min(quantity, Decimal(remaining))
        step = self.symbol_spec(request.symbol).volume_step
        quantity = quantity // step * step
        if quantity == 0:
            return order
        row = db.execute(
            "SELECT quantity,average FROM paper_positions WHERE symbol=?",
            (request.symbol,),
        ).fetchone()
        held, average = (
            (Decimal(row[0]), Decimal(row[1])) if row else (Decimal(0), Decimal(0))
        )
        cash = Decimal(
            db.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()[0]
        )
        multiplier = self.symbol_spec(request.symbol).contract_size
        notional = quantity * price * multiplier
        fee = notional * self.current_commission_bps() / 10000
        delta = quantity * (1 if buy else -1)
        new_quantity, new_average, realized = position_change(
            held, average, delta, price, multiplier
        )
        cash_delta = (
            realized
            if self.account_type == "margin_netting"
            else -delta * price * multiplier
        ) - fee
        positions, marks = self._valuation_inputs(db)
        positions[request.symbol] = (new_quantity, new_average)
        equity, initial, maintenance = account_values(
            cash + cash_delta,
            positions,
            marks,
            {s: self.symbol_spec(s) for s in self.symbols},
            self.account_type,
            self.short_collateral_rate,
        )
        reduction = held * delta < 0 and abs(delta) <= abs(held)
        invalid = (
            (request.reduce_only and not reduction)
            or (
                self.account_type == "equity_cash"
                and new_quantity < 0
                and not self.allow_short
            )
            or (
                not reduction
                and (
                    equity < maintenance
                    or (
                        equity
                        if self.account_type == "margin_netting"
                        else cash + cash_delta
                    )
                    < initial
                )
            )
        )
        if invalid:
            rejected = order.model_copy(
                update={
                    "state": "rejected",
                    "broker_status": "insufficient_cash_or_position_or_margin",
                }
            )
            db.execute(
                "UPDATE paper_orders SET body=? WHERE id=?",
                (rejected.model_dump_json(), order.order_id),
            )
            return rejected
        db.execute(
            "UPDATE paper_account SET cash=? WHERE id=1", (str(cash + cash_delta),)
        )
        db.execute(
            "INSERT OR REPLACE INTO paper_positions VALUES (?,?,?)",
            (request.symbol, str(new_quantity), str(new_average)),
        )
        fill = BrokerFillRecord(
            fill_id=uuid4().hex,
            order_id=order.order_id,
            symbol=request.symbol,
            side=request.side,
            quantity=quantity,
            price=price,
            commission=fee,
            occurred_at=max(self.clock.now(), quote.observed_at),
        )
        db.execute(
            "INSERT INTO paper_fills VALUES (?,?)",
            (fill.fill_id, fill.model_dump_json()),
        )
        statement = BrokerStatementEntry(
            entry_id=fill.fill_id,
            occurred_at=fill.occurred_at,
            kind="fill",
            currency=self.currency,
            cash_amount=cash_delta,
            notional=notional,
            symbol=request.symbol,
            quantity=quantity * (1 if buy else -1),
            price=price,
            commission=fee,
            realized_pnl=realized,
            source="paper_sim",
            client_order_id=request.original_client_id or request.client_order_id,
            order_id=order.order_id,
        )
        db.execute(
            "INSERT INTO paper_statements VALUES (?,?)",
            (statement.entry_id, statement.model_dump_json()),
        )
        filled = order.filled_quantity + quantity
        mean = (
            (order.average_price or 0) * order.filled_quantity + price * quantity
        ) / filled
        result = order.model_copy(
            update={
                "state": "filled" if filled == request.quantity else "partially_filled",
                "filled_quantity": filled,
                "average_price": mean,
            }
        )
        db.execute(
            "UPDATE paper_orders SET body=? WHERE id=?",
            (result.model_dump_json(), order.order_id),
        )
        if remaining is not None:
            db.execute(
                "UPDATE paper_quotes SET remaining=? WHERE symbol=?",
                (str(Decimal(remaining) - quantity), request.symbol),
            )
        return result

    def positions(self):
        """同一读数返回净仓、成本和已入账的估值。查询持仓不调用报价源或触发撮合。"""
        with self._db() as db:
            rows = db.execute(
                "SELECT p.symbol,p.quantity,p.average,q.body FROM paper_positions p "
                "LEFT JOIN paper_quotes q ON q.symbol=p.symbol"
            ).fetchall()
        positions = []
        for symbol, quantity, average, body in rows:
            qty = Decimal(quantity)
            if not qty:
                continue
            valuation = {}
            if body is not None:
                quote = BrokerQuote.model_validate_json(body)
                price = liquidation_mark(symbol, qty, quote)
                spec = self.symbols[symbol]
                valuation = dict(
                    market_price=price,
                    market_value=qty * price * spec.contract_size,
                    valuation_currency=spec.currency,
                    valuation_at=quote.observed_at,
                )
            positions.append(
                BrokerPosition(
                    position_id=symbol,
                    symbol=symbol,
                    quantity=qty,
                    average_price=average,
                    **valuation,
                )
            )
        return positions

    def open_orders(self):
        """只返回仍可成交的委托。"""
        with self._db() as db:
            rows = _active_orders(db)
        return [BrokerOrderStatus.model_validate_json(body) for (body,) in rows]

    def order_history(self):
        """只读完整原生订单事实，供回放工件冻结。"""
        with self._db() as db:
            return [
                BrokerOrderStatus.model_validate_json(row[0])
                for row in db.execute("SELECT body FROM paper_orders ORDER BY rowid")
            ]

    def lookup_submission(self, request, start, end):
        """按唯一客户号读取原生账本。同票修改保留初次提交时刻，仍须完整匹配新条款。"""
        with self._db() as db:
            actual = _submitted(db, request, lookup=True)
        if actual is None:
            return None
        if request.replaces_order_id and request.replaces_order_id != actual.order_id:
            raise ValueError("paper_order_receipt_mismatch")
        if not request.replaces_order_id and (
            not actual.submitted_at or not start <= actual.submitted_at <= end
        ):
            return None
        return actual

    def order_status(self, order_id, request):
        """按已持久化的原票返回完整终态，核对当前条款。"""
        with self._db() as db:
            row = db.execute(
                "SELECT body FROM paper_orders WHERE id=?", (order_id,)
            ).fetchone()
        current = BrokerOrderStatus.model_validate_json(row[0]) if row else None
        if (
            current is None
            or current.order_id != order_id
            or current.request != request
        ):
            raise ValueError("paper_order_receipt_mismatch")
        return current

    def cancel_order(self, order_id):
        """撤单保留历史和已完成部分。"""
        with self._db() as db:
            row = db.execute(
                "SELECT body FROM paper_orders WHERE id=?", (order_id,)
            ).fetchone()
            if row is None:
                raise KeyError(order_id)
            order = BrokerOrderStatus.model_validate_json(row[0])
            if order.state in {"open", "partially_filled"}:
                db.execute(
                    "UPDATE paper_orders SET body=? WHERE id=?",
                    (
                        order.model_copy(
                            update={"state": "canceled"}
                        ).model_dump_json(),
                        order_id,
                    ),
                )

    def _valuation_inputs(self, db):
        """在同一事务内读取持仓及报价。"""
        positions = {
            symbol: (Decimal(q), Decimal(a))
            for symbol, q, a in db.execute(
                "SELECT symbol,quantity,average FROM paper_positions"
            )
        }
        marks = {
            symbol: BrokerQuote.model_validate_json(body)
            for symbol, body in db.execute("SELECT symbol,body FROM paper_quotes")
        }
        return positions, marks

    def account_snapshot(self):
        """按事件时钟估值，空头担保或初始保证金从可用资金中扣除。"""
        with self._db() as db:
            cash = Decimal(
                db.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()[0]
            )
            positions, marks = self._valuation_inputs(db)
            equity, initial, maintenance = account_values(
                cash,
                positions,
                marks,
                {s: self.symbol_spec(s) for s in self.symbols},
                self.account_type,
                self.short_collateral_rate,
            )
        return BrokerAccountSnapshot(
            account_id=self.account_id,
            currency=self.currency,
            cash=cash,
            cash_by_currency={self.currency: cash}
            if self.account_type == "equity_cash"
            else None,
            settled_by_currency={self.currency: cash}
            if self.account_type == "equity_cash"
            else None,
            equity=equity,
            available_funds=(equity if self.account_type == "margin_netting" else cash)
            - initial,
            observed_at=self.clock.now(),
        )

    def settle(self, event_id, *, days=1):
        """按实际跨日数计提费用并盯市结算；调用身份跨重启幂等。"""
        if not isinstance(days, int) or days <= 0:
            raise ValueError("结算日数必须为正整数")
        with self._db() as db:
            positions, marks = self._valuation_inputs(db)
            changes, total = {}, Decimal(0)
            for symbol, (quantity, average) in positions.items():
                if not quantity:
                    continue
                spec = self.symbol_spec(symbol)
                price = liquidation_mark(symbol, quantity, marks[symbol])
                notional = abs(quantity) * price * spec.contract_size
                charge = (
                    notional
                    * (
                        self.financing_rate
                        if self.account_type == "margin_netting"
                        else self.borrow_rate
                        if quantity < 0
                        else 0
                    )
                    * days
                    / 365
                )
                variation = (
                    quantity * (price - average) * spec.contract_size
                    if self.account_type == "margin_netting"
                    else Decimal(0)
                )
                changes[symbol] = dict(
                    charge=str(charge), variation=str(variation), price=str(price)
                )
                total += variation - charge
            body = dict(kind="settlement", days=days, at=self.clock.now().isoformat())
            if not self._accounting_event(db, event_id, body):
                return
            for symbol, change in changes.items():
                if self.account_type == "margin_netting":
                    db.execute(
                        "UPDATE paper_positions SET average=? WHERE symbol=?",
                        (change["price"], symbol),
                    )
                self._cash_entry(
                    db,
                    event_id + ":" + symbol,
                    symbol,
                    Decimal(change["variation"]) - Decimal(change["charge"]),
                    "interest",
                    financing=-Decimal(change["charge"]),
                    realized_pnl=Decimal(change["variation"]),
                )
            self._change_cash(db, total)

    def corporate_action(
        self,
        event_id,
        symbol,
        *,
        split=Decimal(1),
        dividend=Decimal(0),
        delist_price=None,
    ):
        """拆股调整仓位成本，分红按方向入账，退市按实际仓位现金清算。"""
        split, dividend = Decimal(str(split)), Decimal(str(dividend))
        if (
            not split.is_finite()
            or split <= 0
            or not dividend.is_finite()
            or dividend < 0
        ):
            raise ValueError("公司行动参数无效")
        if delist_price is not None and (
            not Decimal(str(delist_price)).is_finite() or Decimal(str(delist_price)) < 0
        ):
            raise ValueError("退市清算价无效")
        if self.account_type != "equity_cash":
            raise ValueError("公司行动只适用于现金标的")
        with self._db() as db:
            body = dict(
                kind="corporate_action",
                symbol=symbol,
                split=str(split),
                dividend=str(dividend),
                delist_price=None if delist_price is None else str(delist_price),
                at=self.clock.now().isoformat(),
            )
            if not self._accounting_event(db, event_id, body):
                return
            for (order_body,) in _active_orders(db, symbol):
                order = BrokerOrderStatus.model_validate_json(order_body)
                if order.request.symbol == symbol and order.state in {
                    "open",
                    "partially_filled",
                }:
                    db.execute(
                        "UPDATE paper_orders SET body=? WHERE id=?",
                        (
                            order.model_copy(
                                update={
                                    "state": "canceled",
                                    "broker_status": "corporate_action",
                                }
                            ).model_dump_json(),
                            order.order_id,
                        ),
                    )
            row = db.execute(
                "SELECT quantity,average FROM paper_positions WHERE symbol=?", (symbol,)
            ).fetchone()
            quantity, average = (
                (Decimal(row[0]), Decimal(row[1])) if row else (Decimal(0), Decimal(0))
            )
            cash_delta = quantity * dividend * self.symbol_spec(symbol).contract_size
            quantity, average = quantity * split, average / split
            if delist_price is not None:
                db.execute(
                    "INSERT INTO paper_delistings VALUES (?,?)",
                    (symbol, self.clock.now().isoformat()),
                )
                cash_delta += (
                    quantity
                    * Decimal(str(delist_price))
                    * self.symbol_spec(symbol).contract_size
                )
                quantity, average = Decimal(0), Decimal(0)
            else:
                quote_row = db.execute(
                    "SELECT body FROM paper_quotes WHERE symbol=?", (symbol,)
                ).fetchone()
                if quote_row:
                    quote = BrokerQuote.model_validate_json(quote_row[0])
                    quote = quote.model_copy(
                        update={"bid": quote.bid / split, "ask": quote.ask / split}
                    )
                    db.execute(
                        "UPDATE paper_quotes SET body=?,remaining='0' WHERE symbol=?",
                        (quote.model_dump_json(), symbol),
                    )
            db.execute(
                "INSERT OR REPLACE INTO paper_positions VALUES (?,?,?)",
                (symbol, str(quantity), str(average)),
            )
            self._change_cash(db, cash_delta)
            self._cash_entry(db, event_id, symbol, cash_delta, "adjustment")

    def _accounting_event(self, db, event_id, body):
        """冻结事件身份，重复调用幂等，冲突明确失败。"""
        content = json.dumps(body, sort_keys=True)
        row = db.execute(
            "SELECT body FROM paper_accounting_events WHERE id=?", (event_id,)
        ).fetchone()
        if row:
            if row[0] != content:
                raise ValueError("会计事件身份冲突")
            return False
        db.execute(
            "INSERT INTO paper_accounting_events VALUES (?,?)", (event_id, content)
        )
        return True

    def _change_cash(self, db, delta):
        """在调用者事务内更新现金。"""
        cash = Decimal(
            db.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()[0]
        )
        db.execute("UPDATE paper_account SET cash=? WHERE id=1", (str(cash + delta),))

    def _cash_entry(
        self,
        db,
        identity,
        symbol,
        amount,
        kind,
        *,
        financing=Decimal(0),
        realized_pnl=None,
    ):
        """保存可对账的实际现金事件。"""
        entry = BrokerStatementEntry(
            entry_id=identity,
            occurred_at=self.clock.now(),
            kind=kind,
            currency=self.currency,
            cash_amount=amount,
            swap=financing,
            realized_pnl=realized_pnl,
            symbol=symbol,
            source="paper_sim",
        )
        db.execute(
            "INSERT INTO paper_statements VALUES (?,?)",
            (identity, entry.model_dump_json()),
        )

    def margin_status(self):
        """提供维持保证金检查事实，调用方据此持久停单。"""
        with self._db() as db:
            cash = Decimal(
                db.execute("SELECT cash FROM paper_account WHERE id=1").fetchone()[0]
            )
            positions, marks = self._valuation_inputs(db)
            equity, initial, maintenance = account_values(
                cash,
                positions,
                marks,
                {s: self.symbol_spec(s) for s in self.symbols},
                self.account_type,
                self.short_collateral_rate,
            )
        return dict(
            equity=equity,
            initial=initial,
            maintenance=maintenance,
            breached=equity < maintenance,
        )

    def save_daily_snapshot(self):
        """保存实际日终调用时刻的账户快照，不伪造过去日终。"""
        snapshot = self.account_snapshot()
        day = snapshot.observed_at.astimezone(self.session_timezone).date()
        if self.arca_account:
            from qrs.data.instruments.calendar import arca_trade_date

            day = arca_trade_date(snapshot.observed_at)
        with self._db() as db:
            db.execute(
                "INSERT OR REPLACE INTO paper_daily_snapshots VALUES (?,?)",
                (
                    day.isoformat(),
                    snapshot.model_dump_json(),
                ),
            )
        return snapshot

    def fetch_statement_entries(self, start, end_exclusive):
        """返回自身撮合账本的标准权威流水。"""
        validate_interval(start, end_exclusive)
        with self._db() as db:
            rows = db.execute(
                "SELECT body FROM paper_statements ORDER BY rowid"
            ).fetchall()
        return [
            entry
            for (body,) in rows
            if start
            <= (entry := BrokerStatementEntry.model_validate_json(body)).occurred_at
            < end_exclusive
        ]
