"""在同一账户库内合并 Gateway 当日执行回报和已结日的 Activity Flex 逐笔报表。"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from qrs.brokers.accounts import evidence
from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
from qrs.brokers.orders.identity import OrderBook

from .currency_execution import currency_execution, equivalent_fee, settlement_terms
from .execution_evidence import inspect_report, partition, time_proof, verify_contract
from .market_closure import verified_spans


def commission(fill, amount, currency, source):
    """费用与成交共享原票及成交时间，以独立身份记账。"""
    return BrokerStatementEntry(
        entry_id=fill.entry_id.replace("ibkr-execution:", "ibkr-fee:", 1),
        occurred_at=fill.occurred_at,
        kind="fee",
        currency=currency,
        cash_amount=-amount,
        commission=amount,
        source=source,
        linked_entry_id=fill.entry_id,
        client_order_id=fill.client_order_id,
        order_id=fill.order_id,
    )


def save_entry(db, row, now, *, document="", native=None):
    """重叠来源逐字段核对，同一笔事实沿用第一次保存的来源与表示。"""
    tracked = evidence.exists(db)
    native = native or {}
    if tracked:
        verify_contract(db, row, native)
    existing = db.execute(
        "SELECT body,recorded_at FROM broker_statement_entries WHERE id=?",
        (row.entry_id,),
    ).fetchone()
    if existing:
        prior = BrokerStatementEntry.model_validate_json(existing[0])
        compare = {"source"}
        if tracked:
            if not db.execute(
                "SELECT 1 FROM execution_sources WHERE identity=? AND source=?",
                (prior.entry_id, prior.source),
            ).fetchone():
                evidence.add_source(
                    db,
                    prior,
                    datetime.fromisoformat(existing[1] or now.isoformat()),
                    native={"legacy": True},
                )
            if time_proof(db, prior, row, native):
                compare.add("occurred_at")

        if prior.client_order_id is None or row.client_order_id is None:
            compare.add("client_order_id")
        if (
            prior.model_dump(exclude=compare) != row.model_dump(exclude=compare)
            and not _same_usd_fee(prior, row, compare)
            and not equivalent_fee(db, prior, row, compare)
        ):
            raise ValueError("IBKR 同一流水身份的权威事实冲突")
        if row.kind == "fill" and row.client_order_id and not prior.client_order_id:
            db.execute(
                "CREATE TABLE IF NOT EXISTS ibkr_execution_links(entry_id TEXT "
                "PRIMARY KEY,client_id TEXT NOT NULL,source TEXT NOT "
                "NULL,recorded_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO ibkr_execution_links VALUES (?,?,?,?)",
                (row.entry_id, row.client_order_id, row.source, now.isoformat()),
            )
            if (
                db.execute(
                    "SELECT client_id FROM ibkr_execution_links WHERE entry_id=?",
                    (row.entry_id,),
                ).fetchone()[0]
                != row.client_order_id
            ):
                raise ValueError("IBKR 补充引用与原关联冲突")
        if tracked:
            evidence.add_source(db, row, now, document, native)
        return prior
    db.execute(
        "INSERT INTO broker_statement_entries(id,body,recorded_at) VALUES (?,?,?)",
        (row.entry_id, row.model_dump_json(), now.isoformat()),
    )
    if tracked:
        evidence.add_source(db, row, now, document, native)
    return row


def linked_fills(db):
    """原件不改写，只有同一逐笔的完整条款和客户引用经权威来源核验才补充关联。"""
    present = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='ibkr_execution_links'"
    ).fetchone()
    links = (
        dict(db.execute("SELECT entry_id,client_id FROM ibkr_execution_links"))
        if present
        else {}
    )
    for (body,) in db.execute(
        "SELECT body FROM broker_statement_entries WHERE id GLOB 'ibkr-execution:*'"
    ):
        row = BrokerStatementEntry.model_validate_json(body)
        if row.entry_id in links:
            if row.client_order_id not in {None, links[row.entry_id]}:
                raise ValueError("IBKR 逐笔补证冲突")
            row = row.model_copy(update={"client_order_id": links[row.entry_id]})
        yield row


def _same_usd_fee(prior, row, compare):
    """Gateway 与 Flex 的美元费用按百万分之一美元核对，保留首份原始金额。

    官方原件保留更多小数；核验不改写原流水。仅跨这两种权威来源允许比较单位
    对齐，身份、时间、币种、关联成交及其他字段仍逐项相等，同源修订仍报错。
    """
    if (
        prior.kind != "fee"
        or row.kind != "fee"
        or prior.currency != "USD"
        or row.currency != "USD"
        or {prior.source, row.source}
        != {"ibkr_gateway_commission", "ibkr_flex_commission"}
        or not prior.entry_id.startswith("ibkr-fee:")
        or not prior.linked_entry_id
        or prior.commission is None
        or row.commission is None
        or prior.cash_amount != -prior.commission
        or row.cash_amount != -row.commission
        or prior.model_dump(exclude=compare | {"cash_amount", "commission"})
        != row.model_dump(exclude=compare | {"cash_amount", "commission"})
    ):
        return False
    from .execution_evidence import same_fee

    return same_fee(prior.commission, row.commission, prior.currency)


class ExecutionCoverageGap(ValueError):
    """逐笔已结日原件的时间覆盖仍有缺口。"""


class ExecutionHistory:
    """已结日依赖官方逐笔报告，模拟盘可单独核验无交易的完整休市日。"""

    def __init__(self, database, adapter, directory, timezone):
        """绑定已经核验身份的部署账户库与专属报表目录。"""
        self.database, self.adapter = database, adapter
        self.directory = Path(directory) if directory else None
        self.zone = ZoneInfo(timezone) if timezone else None
        self.loaded = {}
        with closing(sqlite3.connect(database)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS ibkr_execution_reports "
                "(digest TEXT, start TEXT, end TEXT, zone TEXT, "
                "PRIMARY KEY(digest,start))"
            )

            evidence.initialize(db)
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='broker_statement_entries'"
            ).fetchone():
                db.execute("""CREATE INDEX IF NOT EXISTS statement_time
                    ON broker_statement_entries(
                    julianday(json_extract(body,'$.occurred_at')))""")
            db.execute(
                "CREATE TABLE IF NOT EXISTS ibkr_source_scope (id INTEGER "
                "PRIMARY KEY, account TEXT, environment TEXT)"
            )
            config = adapter.config if adapter is not None else None
            account = getattr(config, "account_digest", None)
            env = getattr(config, "environment", None)
            if isinstance(account, str):
                db.execute(
                    "INSERT OR IGNORE INTO ibkr_source_scope VALUES(1,?,?)",
                    (account, env),
                )
                if db.execute(
                    "SELECT account,environment FROM ibkr_source_scope WHERE id=1"
                ).fetchone() != (account, env):
                    raise ValueError("IBKR 账户或环境与历史证据不符")
        self.contracts = {}

    def ingest_reports(self, reports: dict[Path, str], now: datetime) -> None:
        """先保全经认证的新证据，锁外解析，最后一次性提交流水与覆盖。"""
        if self.zone is None or now.tzinfo is None or not reports:
            raise ValueError("签收历史需要报表时区、带时区的时刻和非空原件集合")
        account = self.adapter.config.account_digest
        batch = []
        with closing(sqlite3.connect(self.database)) as db:
            if db.execute(
                "SELECT 1 FROM ibkr_execution_reports WHERE zone<>? LIMIT 1",
                (self.zone.key,),
            ).fetchone():
                raise ValueError("已登记的 Flex 报表时区不一致")
            for path, digest in reports.items():
                signature, parts = inspect_report(path, digest, account, self.zone)
                batch.extend((path, digest, signature, *part) for part in parts)
            with db:
                db.execute("BEGIN IMMEDIATE")
                for path, digest, sig, start, end, _ in batch:
                    if not db.execute(
                        "SELECT 1 FROM execution_checks WHERE document=? AND lo=? "
                        "AND state='verified' AND rule=? AND stamp=?",
                        (digest, evidence.instant(start), evidence.RULE, sig),
                    ).fetchone():
                        evidence.record(
                            db,
                            digest,
                            start,
                            end,
                            "pending",
                            "原件待核",
                            now,
                            account,
                            path=path,
                            signature=sig,
                        )
            try:
                prepared = []
                for path, digest, sig, start, end, statement in batch:
                    rows = partition(statement, digest, start, end, now)
                    prepared.append((path, digest, sig, start, end, statement, rows))
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute(
                        "SELECT 1 FROM ibkr_execution_reports WHERE zone<>? LIMIT 1",
                        (self.zone.key,),
                    ).fetchone():
                        raise ValueError("已登记的 Flex 报表时区不一致")
                    for path, digest, sig, start, end, statement, rows in prepared:
                        if evidence.stamp(path) != sig:
                            raise ValueError("签收期间原件变化")
                        self._merge(db, digest, start, end, statement, rows, now)
                        evidence.record(
                            db,
                            digest,
                            start,
                            end,
                            "verified",
                            "日账核清",
                            now,
                            account,
                            path=path,
                            signature=sig,
                        )
            except (ValueError, KeyError, ArithmeticError) as err:
                with db:
                    evidence.record(
                        db,
                        digest,
                        start,
                        end,
                        "conflict",
                        str(err),
                        now,
                        account,
                        path=path,
                        signature=sig,
                    )
                raise

    def _merge(self, db, digest, start, end, statement, rows, now):
        """先固定已知成交，再核对独立报告。全日原件可补有原单证明的离线成交。"""
        known = {
            r.entry_id
            for r in self.entries(db, start, end, verify=False)
            if r.kind in {"fill", "conversion"}
        }
        if known - rows.keys():
            raise ValueError("Flex 逐笔分区与已保存成交不一致")
        for key, (at, row, node) in rows.items():
            reference = node.get("orderReference") or None
            existing = db.execute(
                "SELECT body FROM broker_statement_entries WHERE id=?", (key,)
            ).fetchone()
            submission = db.execute(
                "SELECT result FROM broker_submissions WHERE client_id=?",
                (reference,),
            ).fetchone()
            ticket = None
            symbol = (
                row.symbol
                if row.asset_category == "CASH"
                else self.adapter.source_symbol(
                    {"conId": row.con_id, "symbol": row.symbol}
                )
            )
            if submission and submission[0]:
                order = BrokerOrderStatus.model_validate_json(submission[0])
                if (
                    order.request.symbol != symbol
                    or order.request.side != row.side.lower()
                ):
                    raise ValueError("Flex 离线成交与登记委托标的或方向不符")
                ticket = order.order_id
            if existing:
                prior = BrokerStatementEntry.model_validate_json(existing[0])
                if ticket and prior.order_id != ticket:
                    raise ValueError("Flex 客户订单引用与原执行票号冲突")
                ticket = prior.order_id
            if not ticket:
                raise ValueError("Flex 离线成交缺少可核对的原票或已登记客户订单引用")
            if row.asset_category == "CASH":
                entry = currency_execution(
                    pair=row.symbol,
                    counter=row.currency,
                    quantity=row.quantity,
                    rate=row.price,
                    proceeds=row.proceeds,
                    entry_id=key,
                    occurred_at=at.astimezone(UTC),
                    source="ibkr_flex_execution",
                    client_order_id=reference,
                    order_id=ticket,
                )
                info = statement.find("AccountInformation")
                settlement_terms(
                    db,
                    entry,
                    row,
                    node,
                    info.get("currency") if info is not None else None,
                )
            else:
                entry = BrokerStatementEntry(
                    entry_id=key,
                    occurred_at=at.astimezone(UTC),
                    kind="fill",
                    currency=row.currency,
                    symbol=symbol,
                    quantity=row.quantity,
                    price=row.price,
                    cash_amount=row.proceeds,
                    notional=abs(row.proceeds),
                    source="ibkr_flex_execution",
                    client_order_id=reference,
                    order_id=ticket,
                )
            mapping = self.contracts.get((row.day.isoformat(), symbol))
            if mapping and mapping[0] != row.con_id:
                raise ValueError("Flex 合约与历史证券映射冲突")
            meta = dict(
                conId=row.con_id,
                trade_id=row.trade_id,
                reference=reference,
                raw_time=row.raw_time,
                zone=self.zone.key,
                precision="second",
                locator=row.source_ref,
                order_time=node.get("orderTime"),
                verified_contract=mapping[0] if mapping and mapping[1] <= at else None,
                mapping_digest=mapping[2] if mapping else None,
            )
            save_entry(db, entry, now, document=digest, native=meta)
            save_entry(
                db,
                commission(
                    entry,
                    -row.commission,
                    row.commission_currency,
                    "ibkr_flex_commission",
                ),
                now,
                document=digest,
                native={"locator": row.source_ref, "derived": True},
            )
        db.execute(
            "INSERT OR IGNORE INTO ibkr_execution_reports VALUES (?,?,?,?)",
            (
                digest,
                start.astimezone(UTC).isoformat(),
                end.astimezone(UTC).isoformat(),
                self.zone.key,
            ),
        )

    def original_reference(self, ticket, request):
        """仅离线归属唯一的修改允许按原引用查询。"""
        with closing(sqlite3.connect(self.database)) as db:
            return OrderBook(db).resolve(ticket, request)

    def prior_fees(self, seen, consumed, boundary):
        """只为已消费成交查找迟到费用。单笔证明不扩展历史报表的完整覆盖。"""
        pending = {
            key.replace("ibkr-execution:", "ibkr-fee:", 1): key
            for key in seen
            if key.startswith("ibkr-execution:")
        }
        missing = sorted(pending.keys() - consumed)
        if not missing:
            return []
        result = []
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("BEGIN")
            for identity in missing:
                pair = db.execute(
                    "SELECT f.body, c.body FROM broker_statement_entries f "
                    "JOIN broker_statement_entries c ON c.id=? WHERE f.id=?",
                    (identity, pending[identity]),
                ).fetchone()
                if pair is None:
                    continue
                fill, fee = map(BrokerStatementEntry.model_validate_json, pair)
                if (
                    fill.kind != "fill"
                    or fee.kind != "fee"
                    or fee.entry_id != identity
                    or pending[identity] != fill.entry_id
                    or fee.linked_entry_id != fill.entry_id
                    or fee.order_id != fill.order_id
                    or fill.occurred_at != fee.occurred_at
                ):
                    raise ValueError("隔夜费用与原成交身份或时刻不符")
                if fee.occurred_at < boundary:
                    evidence.version(
                        db,
                        fee.occurred_at,
                        fee.occurred_at + timedelta(microseconds=1),
                        account=self.adapter.config.account_digest,
                    )
                    result.append(fee)
        return result

    def completed_fill(self, ticket, request):
        """逐笔合计等于同一张已登记原票的全部数量时，返回可核实的全成回执。"""
        with closing(sqlite3.connect(self.database)) as db:
            book = OrderBook(db)
            if request.client_order_id not in book.actions:
                return None
            root = book.resolve(ticket, request)
            submission = book.current[root]
            rows = linked_fills(db)
            qty = Decimal(0)
            value = Decimal(0)
            for fill in book.fills(rows, root):
                if (
                    not fill.client_order_id
                    or fill.symbol != request.symbol
                    or not fill.price
                    or not fill.quantity
                    or (fill.quantity > 0) != (request.side == "buy")
                ):
                    raise ValueError("IBKR 历史逐笔与原票不符")
                qty += abs(fill.quantity)
                value += abs(fill.quantity) * fill.price
        if qty > request.quantity:
            raise ValueError("IBKR 历史成交量超过原票数量")
        if qty == request.quantity:
            return submission.model_copy(
                update={
                    "state": "filled",
                    "filled_quantity": qty,
                    "average_price": value / qty,
                    "broker_status": "verified_executions",
                }
            )
        return None

    def completed_cancellation(self, ticket, request):
        """恢复账户已保存的明确撤单终态；空查询和未知回执不能作为证据。"""
        with closing(sqlite3.connect(self.database)) as db:
            book = OrderBook(db)
            root = book.resolve(ticket, request)
            _, body = book.cancellation(db, root)
            if body is None:
                return None
            raw = json.loads(body)
            if "request" in raw:
                result = BrokerOrderStatus.model_validate(raw)
                if (
                    result.order_id != ticket
                    or result.request != request
                    or result.state not in {"filled", "canceled"}
                ):
                    raise ValueError("IBKR 已归档撤单缺少一致的权威终态")
                filled = result.filled_quantity
            else:
                if (
                    raw.get("terms_confirmed") is not True
                    or raw.get("status") not in {"Cancelled", "ApiCancelled"}
                    or raw.get("intent_id") != root
                    or Decimal(str(raw.get("quantity"))) != request.quantity
                    or raw.get("order_type")
                    != {"market": "MKT", "limit": "LMT", "stop": "STP"}[
                        request.order_type
                    ]
                    or str(raw.get("time_in_force")).lower() != request.time_in_force
                    or any(
                        getattr(request, field) is not None
                        and Decimal(str(raw.get(field))) != getattr(request, field)
                        for field in ("limit_price", "stop_price")
                    )
                ):
                    raise ValueError("IBKR 归档撤单的身份、类型、数量或价格未确认")
                observed = datetime.fromisoformat(raw["broker_at"])
                if observed.tzinfo is None:
                    raise ValueError("IBKR 归档撤单缺少带时区的确认时刻")
                filled = Decimal(str(raw["filled_quantity"]))
                result = book.current[root].model_copy(
                    update={
                        "state": "canceled",
                        "filled_quantity": filled,
                        "broker_status": "verified_archived_cancellation",
                    }
                )
            if not filled.is_finite() or not 0 <= filled <= request.quantity:
                raise ValueError("IBKR 归档撤单累计成交无效")
            facts = linked_fills(db)
            fills = list(book.fills(facts, root))
            if any(
                value.symbol != request.symbol
                or not value.quantity
                or (value.quantity > 0) != (request.side == "buy")
                for value in fills
            ):
                raise ValueError("IBKR 归档撤单与逐笔成交标的或方向不一致")
            if sum((abs(value.quantity) for value in fills), Decimal(0)) != filled:
                raise ValueError("IBKR 归档撤单与逐笔累计成交不一致")
            return result

    @staticmethod
    def entries(db, start, end, *, verify=True):
        """读取当前账户匹配区间的执行与费用，保留首份权威来源。"""
        if verify:
            evidence.version(db, start, end)
        result = []
        for (body,) in db.execute(
            """SELECT body FROM broker_statement_entries WHERE
               julianday(json_extract(body,'$.occurred_at')) BETWEEN
                   julianday(?) AND julianday(?)
               AND (id GLOB 'ibkr-execution:*' OR id GLOB 'ibkr-fee:*')""",
            (start.isoformat(), end.isoformat()),
        ):
            row = BrokerStatementEntry.model_validate_json(body)
            if start <= row.occurred_at < end:
                result.append(row)
        return sorted(result, key=lambda row: (row.occurred_at, row.entry_id))

    def _live(self, current, now, fees, native):
        """网关事实先单独落账。冲突留档，不连带丢失同批其余成交或迟到费用。"""
        if not current and not fees:
            return
        error = None
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = list(current)
            packet = {v.entry_id: v for v in pending}
            for identity, fee in fees.items():
                if any(r.entry_id == "ibkr-fee:" + identity for r in current):
                    continue
                fill = db.execute(
                    "SELECT body FROM execution_sources WHERE identity=? AND "
                    "source='ibkr_gateway_execution'",
                    ("ibkr-execution:" + identity,),
                ).fetchone()
                if (execution := packet.get("ibkr-execution:" + identity)) is not None:
                    fill = (execution.model_dump_json(),)
                if not fill:
                    fill = db.execute(
                        "SELECT body FROM broker_statement_entries WHERE id=?",
                        ("ibkr-execution:" + identity,),
                    ).fetchone()
                if fill:
                    pending.append(
                        commission(
                            BrokerStatementEntry.model_validate_json(fill[0]),
                            Decimal(str(fee["commission"])),
                            fee["currency"],
                            "ibkr_gateway_commission",
                        )
                    )
            for row in pending:
                meta = native.get(row.entry_id, {})
                db.execute("SAVEPOINT live")
                try:
                    save_entry(db, row, now, native=meta)
                    if row.kind in {"fill", "conversion"}:
                        for ref in evidence.checks(
                            db,
                            row.occurred_at,
                            row.occurred_at + timedelta(microseconds=1),
                        ):
                            if (
                                ref[1] == "verified"
                                and not db.execute(
                                    "SELECT 1 FROM execution_sources WHERE "
                                    "identity=? AND document=?",
                                    (row.entry_id, ref[-1]),
                                ).fetchone()
                            ):
                                evidence.record(
                                    db,
                                    ref[-1],
                                    datetime.fromisoformat(ref[6]),
                                    datetime.fromisoformat(ref[7]),
                                    "conflict",
                                    "已签收分区漏报迟到成交",
                                    now,
                                    ref[8],
                                    path=ref[4],
                                    signature=ref[5],
                                )
                except ValueError as exc:
                    db.execute("ROLLBACK TO live")
                    evidence.quarantine(db, row, now, exc, meta)
                    error = exc
                finally:
                    db.execute("RELEASE live")
        if error:
            raise error

    def refresh_reports(self, now):
        """只在历史签收和历史查询预检目录。当前交易日查询不扫描历史。"""
        if not self.directory.is_dir():
            raise ValueError("IBKR 已声明的 Flex 报表目录不存在")
        selection = self.directory / "execution-sources.json"
        if not selection.exists():
            return
        signature = evidence.stamp(selection)
        if self.loaded.get(selection) == signature:
            return
        sources = json.loads(selection.read_bytes())
        if not isinstance(sources, dict) or not sources:
            raise ValueError("执行报表目录须显式登记相对路径和摘要")
        reports = {}
        for name, digest in sources.items():
            path = self.directory / name
            if (
                not path.resolve().is_relative_to(self.directory.resolve())
                or path.suffix != ".xml"
                or not digest
            ):
                raise ValueError("未获准的执行报告文件")
            reports[path] = digest
        self.ingest_reports(reports, now)
        if signature != evidence.stamp(selection):
            raise ValueError("报表登记在签收期间改变")
        self.loaded[selection] = signature

    def read(self, start, end, boundary, current, now, fees, *, native=None):
        """先独立提交网关事实，再在同一读视图验证用途、完整覆盖和边界。"""
        self._live(current, now, fees, native or {})
        if self.directory and start < boundary:
            self.refresh_reports(now)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("BEGIN")
            proof = evidence.version(
                db, start, end, account=self.adapter.config.account_digest
            )
            evidence.bind(self.database, start, end, proof)
            rows = self.entries(db, start, end, verify=False)
            spans = report_spans(db) if start < boundary else []
            if (
                start < boundary
                and self.zone
                and getattr(self.adapter.config, "environment", None) == "paper"
            ):
                spans += verified_spans(
                    db, self.adapter.config.account_digest, self.zone.key, now
                )
            cursor, limit = coverage(sorted(spans), start, min(end, boundary))
        if cursor < limit:
            raise ExecutionCoverageGap(
                f"IBKR 历史逐笔流水缺少权威覆盖 "
                f"[{cursor.isoformat()}, {limit.isoformat()})"
            )
        return rows


def coverage(spans, start, boundary):
    """按已核实的半开区间推进连续终点，返回第一处未覆盖区间。"""
    cursor, limit = start, boundary
    for left, right in spans:
        left, right = datetime.fromisoformat(left), datetime.fromisoformat(right)
        if cursor >= limit or left > cursor:
            if left > cursor:
                limit = min(limit, left)
            break
        cursor = max(cursor, right)
    return min(cursor, boundary), limit


def report_spans(db):
    """启用逐源证明后只认本代复核的报告。旧签收行保留给历史审计。"""
    if (
        evidence.exists(db)
        and db.execute("SELECT 1 FROM execution_checks LIMIT 1").fetchone()
    ):
        return db.execute(
            """SELECT r.start,r.end FROM ibkr_execution_reports r WHERE EXISTS
            (SELECT 1 FROM execution_checks c WHERE c.document=r.digest
                AND c.state='verified'
             AND c.rule=? AND julianday(r.start)=julianday(c.lo) AND
                 julianday(r.end)=julianday(c.hi))
             ORDER BY r.start""",
            (evidence.RULE,),
        ).fetchall()
    return db.execute(
        "SELECT start,end FROM ibkr_execution_reports ORDER BY start"
    ).fetchall()


def report_coverage(database, now, *, paper_account=None, required_start=None):
    """默认只读报表。显式指定模拟账户时合并独立休市证明，保留首个缺口。"""
    with closing(
        sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT start,end,zone FROM ibkr_execution_reports ORDER BY start"
        ).fetchall()
        closed = (
            verified_spans(db, paper_account, rows[0][2], now)
            if rows and paper_account
            else []
        )
        if not rows:
            return None
        if required_start is not None and (
            not evidence.exists(db)
            or not db.execute(
                "SELECT 1 FROM execution_checks WHERE state='verified' LIMIT 1"
            ).fetchone()
        ):
            return dict(
                name="history",
                owner="account",
                at=now.isoformat(),
                state="missing",
                evidence="历史来源尚未按用途签收",
            )
        zones = {r[2] for r in rows}
        if len(zones) != 1:
            raise ValueError("报表时区不一致")
        start = required_start or datetime.fromisoformat(rows[0][0])
        midnight = now.astimezone(ZoneInfo(zones.pop())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        if start >= midnight or any(
            datetime.fromisoformat(r[1]) > midnight for r in rows
        ):
            raise ValueError("报表时间越界")
        try:
            evidence.version(db, start, midnight, account=paper_account)
        except (ValueError, OSError) as exc:
            return dict(
                name="history",
                owner="account",
                at=now.isoformat(),
                state="blocked",
                evidence=str(exc),
            )
        cursor, limit = coverage(sorted(report_spans(db) + closed), start, midnight)
        return dict(
            name="history",
            owner="account",
            at=cursor.isoformat(),
            state="verified" if cursor >= midnight else "missing",
            evidence=f"[{start.isoformat()}, {cursor.isoformat()})"
            if cursor >= midnight
            else f"[{cursor.isoformat()}, {limit.isoformat()})",
        )
