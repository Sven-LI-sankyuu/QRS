"""在同一账户库内合并 Gateway 当日执行回报和已结日的 Activity Flex 逐笔报表。"""

import hashlib
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from qrs.brokers.contracts import BrokerOrderStatus, BrokerStatementEntry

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
        if prior.model_dump(exclude=compare) != row.model_dump(exclude=compare):
            raise ValueError("IBKR 同一流水身份的权威事实冲突")
        return prior
    db.execute(
        "INSERT INTO broker_statement_entries(id,body,recorded_at) VALUES (?,?,?)",
        (row.entry_id, row.model_dump_json(), now.isoformat()),
    )
    return row


class ExecutionHistory:
    """历史覆盖只来自完整的官方已结日报表，已有零散流水不能填补缺口。"""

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

    def _ingest(self, db, path, now):
        """整份报表在事务内签收，仅认可含明确逐笔分区的已结日。"""
        if path.stat().st_size > 100 * 1024 * 1024:
            raise ValueError("Flex 报表超过 100 MiB")
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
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
                    row.asset_category != "STK"
                    or not row.execution_id
                    or row.con_id <= 0
                    or not start <= at < end
                    or row.day != at.date()
                    or row.price <= 0
                    or not row.quantity
                    or (row.quantity > 0) != (row.side == "BUY")
                    or row.proceeds != -row.quantity * row.price
                ):
                    raise ValueError("Flex 成交身份、时间或股票现金金额不能核实")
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
                symbol = self.adapter.source_symbol(
                    {"conId": row.con_id, "symbol": row.symbol}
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
                fill = save_entry(
                    db,
                    BrokerStatementEntry(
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
                    ),
                    now,
                )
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
                r.entry_id for r in self.entries(db, start, end) if r.kind == "fill"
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

    def completed_fill(self, ticket, request):
        """逐笔合计等于同一张已登记原票的全部数量时，返回可核实的全成回执。"""
        with closing(sqlite3.connect(self.database)) as db:
            identity = db.execute(
                "SELECT result FROM broker_submissions WHERE client_id=?",
                (request.client_order_id,),
            ).fetchone()
            if not identity or not identity[0]:
                return None
            submission = BrokerOrderStatus.model_validate_json(identity[0])
            if submission.order_id != ticket or submission.request != request:
                return None
            rows = db.execute(
                "SELECT body FROM broker_statement_entries "
                "WHERE id GLOB 'ibkr-execution:*' "
                "AND json_extract(body,'$.order_id')=?",
                (ticket,),
            )
            qty = Decimal(0)
            value = Decimal(0)
            for (body,) in rows:
                fill = BrokerStatementEntry.model_validate_json(body)
                if (
                    not fill.client_order_id
                    or fill.symbol != request.symbol
                    or not fill.price
                    or not fill.quantity
                    or (fill.quantity > 0) != (request.side == "buy")
                ):
                    raise ValueError("IBKR 历史逐笔与原票不符")
                origin = db.execute(
                    "SELECT result FROM broker_submissions WHERE client_id=?",
                    (fill.client_order_id,),
                ).fetchone()
                if (
                    not origin
                    or not origin[0]
                    or BrokerOrderStatus.model_validate_json(origin[0]).order_id
                    != ticket
                ):
                    raise ValueError("IBKR 历史逐笔缺少原始订单归属")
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
        cursor, limit = start, min(end, boundary)
        for left, right in spans:
            left, right = datetime.fromisoformat(left), datetime.fromisoformat(right)
            if cursor >= limit or left > cursor:
                if left > cursor:
                    limit = min(limit, left)
                break
            cursor = max(cursor, right)
        if cursor < limit:
            raise ValueError(
                "IBKR 历史逐笔流水缺少权威覆盖 "
                f"[{cursor.isoformat()}, {limit.isoformat()})"
            )
        return rows
