"""安全解析活动报表信封，核验同账户多节点的身份、日期与覆盖范围。"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from datetime import datetime


def _xml(raw: bytes) -> ET.Element:
    """只解析有界 XML，拒绝实体和文档类型声明。"""
    if (
        not raw
        or len(raw) > 100 * 1024 * 1024
        or re.search(rb"<!\s*(DOCTYPE|ENTITY)", raw, re.I)
    ):
        raise ValueError("Flex 响应为空、超过100MiB或包含禁用的XML声明")
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise ValueError(
            "Flex 响应不是完整有效的XML；原始响应可在私有归档核对"
        ) from None


def _statement_identity(statement: ET.Element) -> dict[str, str]:
    """验证单份日期区间及原始生成时刻，不猜测报表时区。"""
    identity = {
        key: statement.get(key, "") for key in ("fromDate", "toDate", "whenGenerated")
    }
    if not all(identity.values()):
        raise ValueError("活动报表缺少期间或生成时间")
    try:
        start, end = [
            datetime.strptime(identity[key], "%Y%m%d").date()
            for key in ("fromDate", "toDate")
        ]
        datetime.strptime(identity["whenGenerated"], "%Y%m%d;%H%M%S")
    except ValueError:
        raise ValueError(
            "活动报表日期须使用yyyyMMdd，生成时间须使用yyyyMMdd;HHmmss"
        ) from None
    if start > end:
        raise ValueError("活动报表起止日期颠倒")
    return identity


def report_statements(raw: bytes, account_digest: str) -> list[ET.Element]:
    """接受同一账户的单份或按日拆分报表，拒绝跨账户和重复覆盖。"""
    expected = account_digest
    if not re.fullmatch(r"[0-9a-f]{20}", expected):
        raise ValueError("账户摘要格式无效")
    root = _xml(raw)
    if root.tag != "FlexQueryResponse" or root.get("type") != "AF":
        raise ValueError("仅接受官方 Activity Flex XML（FlexQueryResponse type=AF）")
    containers = root.findall("FlexStatements")
    statements = root.findall("./FlexStatements/FlexStatement")
    if (
        len(containers) != 1
        or not statements
        or containers[0].get("count") != str(len(statements))
    ):
        raise ValueError("活动报表必须声明正确条数且只包含一个账户")
    for statement in statements:
        account = statement.get("accountId", "")
        if (
            not account
            or not account.isalnum()
            or hashlib.sha256(account.encode()).hexdigest()[:20] != expected
        ):
            raise ValueError("报表账户与预期账户不一致")
        if any(node.get("accountId", account) != account for node in statement.iter()):
            raise ValueError("活动报表明细混入其他账户")
        _statement_identity(statement)
    statements.sort(key=lambda item: item.get("fromDate", ""))
    if any(
        left.get("toDate", "") >= right.get("fromDate", "")
        for left, right in zip(statements, statements[1:], strict=False)
    ):
        raise ValueError("同账户报表包存在重复或交叠区间")
    return statements


def report_identity(raw: bytes, account_digest: str) -> dict[str, str]:
    """校验单账户活动报表包，汇总完整期间并保留最晚原始生成时刻。"""
    identities = [
        _statement_identity(statement)
        for statement in report_statements(raw, account_digest)
    ]
    return {
        "account_digest": account_digest,
        "fromDate": min(row["fromDate"] for row in identities),
        "toDate": max(row["toDate"] for row in identities),
        "whenGenerated": max(row["whenGenerated"] for row in identities),
    }
