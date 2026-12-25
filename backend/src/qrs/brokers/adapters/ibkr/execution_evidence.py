"""核验 IBKR 原件、执行身份和来源时间。仅同一原票的股票逐笔可以分离时间与经济条款。"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from qrs.brokers.accounts import evidence
from qrs.brokers.contracts import BrokerStatementEntry

from .statements.envelope import report_statements
from .statements.records import fills


def local_time(value, pattern, zone):
    """拒绝缺失、歧义或跳变时刻，禁止推断 fold。"""
    naive = datetime.strptime(value, pattern)
    moment = naive.replace(tzinfo=zone)
    if moment.utcoffset() != moment.replace(fold=1).utcoffset():
        raise ValueError("IBKR 时间存在夏令时歧义或跳变")
    return moment


def gateway_time(value):
    """原生无时区写法仅接受明确约定的 UTC 连字符格式。"""
    parts = value.split()
    if len(parts) == 3:
        return local_time(
            " ".join(parts[:2]), "%Y%m%d %H:%M:%S", ZoneInfo(parts[2])
        ).astimezone(UTC)
    if len(parts) == 1 and "-" in value:
        return datetime.strptime(value, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
    raise ValueError("IBKR 成交时间缺少显式时区，请把 Gateway API 时间配置为 UTC")


def inspect_report(path, expected, account, zone):
    """锁外核对原件、账户与日期。只有可定位的认证来源能影响相应范围。"""
    signature = evidence.stamp(path)
    if path.stat().st_size > 100 * 1024 * 1024:
        raise ValueError("Flex 报表超过 100 MiB")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected != digest or signature != evidence.stamp(path):
        raise ValueError("Flex 已归档原件的摘要不一致")
    parts = []
    for statement in report_statements(raw, account):
        start = local_time(statement.attrib["fromDate"], "%Y%m%d", zone)
        end = local_time(statement.attrib["toDate"], "%Y%m%d", zone) + timedelta(days=1)
        parts.append((start, end, statement))
    return signature, parts


def partition(statement, digest, start, end, now):
    """固定原始分区，保留行号和独立时间。校验在账户写事务外完成。"""
    zone = start.tzinfo
    generated = local_time(statement.attrib["whenGenerated"], "%Y%m%d;%H%M%S", zone)
    if generated < end or generated > now or len(statement.findall("Trades")) != 1:
        raise ValueError("Flex 缺少完整已结日的逐笔成交分区")
    section = statement.find("Trades")
    if section.get("count", str(len(section))) != str(len(section)) or any(
        node.get("hasMore", "false").lower() not in ("false", "0", "n")
        or node.get("nextPage")
        for node in (statement, section)
    ):
        raise ValueError("Flex 逐笔分区不完整")
    rows = {}
    for row, node in zip(fills(statement, digest), section, strict=True):
        at = local_time(row.raw_time, "%Y%m%d;%H%M%S", zone)
        if (
            not row.execution_id
            or row.con_id <= 0
            or not start <= at < end
            or row.day != at.date()
            or row.price <= 0
            or not row.quantity
            or (row.quantity > 0) != (row.side == "BUY")
            or row.proceeds != -row.quantity * row.price
            or row.revision
            or Decimal(node.get("multiplier") or "1") != 1
        ):
            raise ValueError("Flex 成交身份、时间、修订或现金金额不能核实")
        key = "ibkr-execution:" + row.execution_id
        if key in rows:
            raise ValueError("Flex 报表重复成交")
        rows[key] = (at, row, node)
    return rows


def verify_contract(db, row, native):
    """在相同身份下先比原生合约。相同来源自身改值不得借另一来源消解。"""
    for source, body, raw in db.execute(
        "SELECT source,body,native FROM execution_sources WHERE identity=?",
        (row.entry_id,),
    ):
        other = BrokerStatementEntry.model_validate_json(body)
        meta = json.loads(raw)
        if source == row.source and other != row:
            raise ValueError("IBKR 同源修订冲突")
        for field in ("conId", "trade_id", "reference"):
            if meta.get(field) and native.get(field) and meta[field] != native[field]:
                raise ValueError("IBKR 原生合约、交易编号或原单冲突")
    if row.kind == "fill":
        key, sep, revision = row.entry_id.rpartition(".")
        if (
            sep
            and revision.isdigit()
            and len(revision) == 2
            and (
                int(revision) > 1
                or db.execute(
                    "SELECT 1 FROM broker_statement_entries WHERE substr(id,1,?)=? "
                    "AND id<>? LIMIT 1",
                    (len(key) + 1, key + ".", row.entry_id),
                ).fetchone()
            )
        ):
            raise ValueError("IBKR 执行编号疑似修订，需核查原始链")


def time_proof(db, prior, row, native):
    """仅同日同原票且具有独立合约证明的股票时间可按用途复核。"""
    if prior.occurred_at == row.occurred_at:
        return False
    if row.kind == "fee":
        if {prior.source, row.source} != {
            "ibkr_flex_commission",
            "ibkr_gateway_commission",
        }:
            return False
        # 费用没有独立时间，必须对应已核验成交的来源时刻。
        return all(
            db.execute(
                "SELECT 1 FROM execution_sources WHERE identity=? AND source=? AND "
                "moment=?",
                (
                    r.linked_entry_id,
                    r.source.replace("_commission", "_execution"),
                    evidence.instant(r.occurred_at),
                ),
            ).fetchone()
            for r in (prior, row)
        )
    if row.kind != "fill" or {prior.source, row.source} != {
        "ibkr_flex_execution",
        "ibkr_gateway_execution",
    }:
        return False
    if (
        not row.client_order_id
        or row.client_order_id != prior.client_order_id
        or not row.order_id
        or prior.order_id != row.order_id
    ):
        return False
    data = {
        s: json.loads(raw)
        for s, raw in db.execute(
            "SELECT source,native FROM execution_sources WHERE identity=?",
            (row.entry_id,),
        )
    }
    data[row.source] = native
    flex = data.get("ibkr_flex_execution", {})
    gateway = data.get("ibkr_gateway_execution", {})
    if (
        not flex.get("conId")
        or (gateway.get("conId") or flex.get("verified_contract")) != flex["conId"]
        or flex.get("reference") != row.client_order_id
    ):
        raise ValueError("IBKR 时间差缺少独立的合约或原票证明")
    zone = ZoneInfo(flex["zone"])
    left, right = sorted([prior.occurred_at, row.occurred_at])
    if left.astimezone(zone).date() != right.astimezone(zone).date():
        raise ValueError("IBKR 时间争议跨账户日")
    if (
        flex.get("order_time")
        and local_time(flex["order_time"], "%Y%m%d;%H%M%S", zone) > left
    ):
        raise ValueError("IBKR 时间早于原单")
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='broker_risk_receipts'"
    ).fetchone():
        risk = db.execute(
            "SELECT body FROM broker_risk_receipts WHERE client_id=?",
            (row.client_order_id,),
        ).fetchone()
        if (
            not risk
            or not json.loads(risk[0])["accepted"]
            or datetime.fromisoformat(json.loads(risk[0])["at"]) > left
        ):
            raise ValueError("IBKR 时间早于已核准的原单")
    # 不能将重复出现的相同偏移当成独立偶然差异。
    shift = (row.occurred_at - prior.occurred_at) * (
        1 if row.source == "ibkr_gateway_execution" else -1
    )
    lo = left.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    for a, b in db.execute(
        """SELECT a.moment,b.moment FROM execution_sources a JOIN
            execution_sources b ON a.identity=b.identity
        WHERE a.source='ibkr_gateway_execution' AND
            b.source='ibkr_flex_execution' AND a.identity<>?
        AND a.moment>=? AND a.moment<? AND a.moment<>b.moment""",
        (row.entry_id, evidence.instant(lo), evidence.instant(lo + timedelta(days=1))),
    ):
        if datetime.fromisoformat(a) - datetime.fromisoformat(b) == shift:
            raise ValueError("IBKR 同日重复时间偏移，需核查来源时钟")
    return True


def same_fee(left, right, currency):
    """已确认的 IBKR 网关与官方费用按美元回报精度比，其他同币费用逐位相等。"""
    if currency != "USD":
        return left == right
    unit = Decimal("0.000001")
    return left.quantize(unit, rounding=ROUND_HALF_EVEN) == right.quantize(
        unit, rounding=ROUND_HALF_EVEN
    )
