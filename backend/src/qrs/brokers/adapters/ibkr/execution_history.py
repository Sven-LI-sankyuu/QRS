"""在同一账户库内合并 Gateway 当日执行回报和已结日的 Activity Flex 逐笔报表。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry
from qrs.brokers.orders.identity import OrderBook

from .currency_execution import currency_execution, equivalent_fee, settlement_terms
from .market_closure import verified_spans
from .statements.envelope import report_statements
from .statements.records import fills


def local_time(value, pattern, zone):
    """按报表配置读取本地时刻；夏令时歧义或不存在的时刻交给人工核对。"""
    naive = datetime.strptime(value, pattern)
    moment = naive.replace(tzinfo=zone)
    if moment.utcoffset() != moment.replace(fold=1).utcoffset():
        raise ValueError("Flex 时间存在夏令时歧义或跳变")
    return moment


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


def save_entry(db, row, now):
    """重叠来源逐字段核对，同一笔事实沿用第一次保存的来源与表示。"""
    existing = db.execute(
        "SELECT body FROM broker_statement_entries WHERE id=?", (row.entry_id,)
    ).fetchone()
    if existing:
        prior = BrokerStatementEntry.model_validate_json(existing[0])
        compare = {"source"}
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
        return prior
    db.execute(
        "INSERT INTO broker_statement_entries(id,body,recorded_at) VALUES (?,?,?)",
        (row.entry_id, row.model_dump_json(), now.isoformat()),
    )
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
    unit = Decimal("0.000001")
    return prior.commission.quantize(
        unit, rounding=ROUND_HALF_EVEN
    ) == row.commission.quantize(unit, rounding=ROUND_HALF_EVEN)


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

    def ingest_reports(self, reports: dict[Path, str], now: datetime) -> None:
        """只签收显式选定的已归档原件。任一摘要、逐笔或时区冲突都回滚整批。"""
        if self.zone is None or now.tzinfo is None or not reports:
            raise ValueError("签收历史需要报表时区、带时区的时刻和非空原件集合")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM ibkr_execution_reports WHERE zone<>? LIMIT 1",
                (self.zone.key,),
            ).fetchone():
                raise ValueError("已登记的 Flex 报表时区不一致")
            for path, digest in reports.items():
                if not digest or path.is_symlink() or not path.is_file():
                    raise ValueError("缺少有效的 Flex 报表原件或摘要")
                self._ingest(db, path, now, expected_digest=digest)

    def _ingest(self, db, path, now, *, expected_digest=None):
        """整份报表在事务内签收，仅认可含明确逐笔分区的已结日。"""
        if path.stat().st_size > 100 * 1024 * 1024:
            raise ValueError("Flex 报表超过 100 MiB")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if expected_digest is not None and digest != expected_digest:
            raise ValueError("Flex 已归档原件的摘要不一致")
        previous = db.execute(
            "SELECT zone FROM ibkr_execution_reports WHERE digest=?", (digest,)
        ).fetchone()
        if previous:
            if previous[0] != self.zone.key:
                raise ValueError("同一份 Flex 原文不能重新解释时区")
            return
        for statement in report_statements(raw, self.adapter.config.account_digest):
            start = local_time(statement.attrib["fromDate"], "%Y%m%d", self.zone)
            end = local_time(
                statement.attrib["toDate"], "%Y%m%d", self.zone
            ) + timedelta(days=1)
            generated = local_time(
                statement.attrib["whenGenerated"], "%Y%m%d;%H%M%S", self.zone
            )
            if (
                generated < end
                or generated > now
                or len(statement.findall("Trades")) != 1
            ):
                raise ValueError("Flex 缺少完整已结日的逐笔成交分区")
            ids = set()
            for row, node in zip(
                fills(statement, digest), statement.find("Trades"), strict=True
            ):
                at = local_time(row.raw_time, "%Y%m%d;%H%M%S", self.zone)
                if (
                    row.asset_category not in {"STK", "CASH"}
                    or not row.execution_id
                    or row.con_id <= 0
                    or not start <= at < end
                    or row.day != at.date()
                    or row.price <= 0
                    or not row.quantity
                    or (row.quantity > 0) != (row.side == "BUY")
                    or row.proceeds != -row.quantity * row.price
                ):
                    raise ValueError("Flex 成交身份、时间或现金金额不能核实")
                key = "ibkr-execution:" + row.execution_id
                if key in ids:
                    raise ValueError("Flex 报表重复成交")
                ids.add(key)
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
                    raise ValueError(
                        "Flex 离线成交缺少可核对的原票或已登记客户订单引用"
                    )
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
                fill = save_entry(db, entry, now)
                save_entry(
                    db,
                    commission(
                        fill,
                        -row.commission,
                        row.commission_currency,
                        "ibkr_flex_commission",
                    ),
                    now,
                )
            if ids != {
                r.entry_id
                for r in self.entries(db, start, end)
                if r.kind in {"fill", "conversion"}
            }:
                raise ValueError("Flex 逐笔分区与已保存成交不一致")
            db.execute(
                "INSERT INTO ibkr_execution_reports VALUES (?,?,?,?)",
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
    def entries(db, start, end):
        """读取当前账户匹配区间的执行与费用，保留首份权威来源。"""
        result = []
        for (body,) in db.execute(
            "SELECT body FROM broker_statement_entries WHERE "
            "id GLOB 'ibkr-execution:*' OR id GLOB 'ibkr-fee:*'"
        ):
            row = BrokerStatementEntry.model_validate_json(body)
            if start <= row.occurred_at < end:
                result.append(row)
        return sorted(result, key=lambda row: (row.occurred_at, row.entry_id))

    def read(self, start, end, boundary, current, now, fees):
        """先合并权威事实，再检查请求的历史半开区间是否连续覆盖。"""
        loaded = {}
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for row in current:
                save_entry(db, row, now)
            if self.directory:
                if not self.directory.is_dir():
                    raise ValueError("IBKR 已声明的 Flex 报表目录不存在")
                reports = list(self.directory.glob("*.xml")) + list(
                    self.directory.glob("*/report.xml")
                )
                for path in sorted(reports):
                    stat = path.stat()
                    stamp = (
                        stat.st_ino,
                        stat.st_size,
                        stat.st_mtime_ns,
                        stat.st_ctime_ns,
                    )
                    if self.loaded.get(path) != stamp:
                        self._ingest(db, path, now)
                    loaded[path] = stamp
            for identity, fee in fees.items():
                fill = db.execute(
                    "SELECT body FROM broker_statement_entries WHERE id=?",
                    ("ibkr-execution:" + identity,),
                ).fetchone()
                if fill:
                    save_entry(
                        db,
                        commission(
                            BrokerStatementEntry.model_validate_json(fill[0]),
                            Decimal(str(fee["commission"])),
                            fee["currency"],
                            "ibkr_gateway_commission",
                        ),
                        now,
                    )
            spans = db.execute(
                "SELECT start,end FROM ibkr_execution_reports ORDER BY start"
            ).fetchall()
            rows = self.entries(db, start, end)
        self.loaded = loaded
        cursor, limit = coverage(spans, start, min(end, boundary))
        if (
            self.zone
            and getattr(getattr(self.adapter, "config", None), "environment", None)
            == "paper"
        ):
            # 先提交真实迟到回报。证据冲突只阻断读取，不能回滚已收到的事实。
            with closing(sqlite3.connect(self.database)) as db:
                db.execute("BEGIN")
                closed = verified_spans(
                    db, self.adapter.config.account_digest, self.zone.key, now
                )
            cursor, limit = coverage(sorted(spans + closed), start, min(end, boundary))
        if cursor < limit:
            raise ExecutionCoverageGap(
                "IBKR 历史逐笔流水缺少权威覆盖 "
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


def report_coverage(database, now, *, paper_account=None):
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
    zones = {r[2] for r in rows}
    if len(zones) != 1:
        raise ValueError("报表时区不一致")
    start = datetime.fromisoformat(rows[0][0])
    midnight = now.astimezone(ZoneInfo(zones.pop())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if start >= midnight or any(datetime.fromisoformat(r[1]) > midnight for r in rows):
        raise ValueError("报表时间越界")
    cursor, limit = coverage(sorted([r[:2] for r in rows] + closed), start, midnight)
    return dict(
        name="history",
        owner="account",
        at=cursor.isoformat(),
        state="verified" if cursor >= midnight else "missing",
        evidence=f"[{start.isoformat()}, {cursor.isoformat()})"
        if cursor >= midnight
        else f"[{cursor.isoformat()}, {limit.isoformat()})",
    )
