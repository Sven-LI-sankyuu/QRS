"""从 BaoStock 查询原件还原单日证券目录和沪深 300 成分。

拒绝客户端无错误码的截断结果。查询日、来源更新日和实际披露时刻分别核验。
"""

import json
import re
from datetime import date
from zlib import crc32

import pandas as pd

END = b"<![CDATA[]]>\n"
PAGE_SIZE = 2000


def _page(raw, number, day, kind, method, columns):
    """校验原始帧，再把页次、请求日和列名绑定到本次查询。"""
    if not raw.endswith(END):
        raise ValueError("BAO_PAGE：报文截断")
    body, _, checksum = raw[: -len(END)].rpartition(b"\x01")
    header = body[:21].split(b"\x01")
    message = body[21:].decode("utf-8")
    if (
        len(header) != 3
        or header[:2] != [b"00.9.10", kind]
        or not header[2].isdigit()
        or int(header[2]) != len(message)
        or checksum != str(crc32(body)).encode()
    ):
        raise ValueError("BAO_FRAME：协议、长度或校验和不符")
    fields = message.split("\x01")
    if (
        len(fields) != 9
        or fields[:3] != ["0", "success", method]
        or fields[4:6] != [str(number), str(PAGE_SIZE)]
        or fields[7:] != [day, columns]
    ):
        raise ValueError("BAO_PAGE：页次、业务日或查询口径不符")
    payload = json.loads(fields[6])
    records = payload.get("record") if isinstance(payload, dict) else None
    if not isinstance(records, list) or len(records) > PAGE_SIZE:
        raise ValueError("BAO_SIZE：返回行数异常")
    if any(
        not isinstance(row, list)
        or len(row) != 3
        or not all(isinstance(x, str) for x in row)
        for row in records
    ):
        raise ValueError("BAO_SCHEMA：目录字段缺失或类型错误")
    return records


def normalize_members(pages: list[bytes], business_date: str) -> pd.DataFrame:
    """逐页检查消息长度、校验和、日期和序号，满页必须收到下一页。"""
    date.fromisoformat(business_date)
    rows = []
    complete = False
    for page, raw in enumerate(pages, 1):
        if complete:
            raise ValueError("BAO_PAGE：末页之后仍有内容")
        records = _page(
            raw,
            page,
            business_date,
            b"36",
            "query_all_stock",
            "code,tradeStatus,code_name",
        )
        for code, status, name in records:
            if (
                not re.fullmatch(r"(?:sh|sz|bj)\.[0-9]{6}", code)
                or status not in ("0", "1")
                or not name.strip()
            ):
                raise ValueError("BAO_IDENTITY：证券代码、状态或名称无效")
            rows.append((code, status, name))
        complete = len(records) < PAGE_SIZE
    if not complete or not rows:
        raise ValueError("BAO_INCOMPLETE：空目录或未取得完整末页")
    frame = pd.DataFrame(rows, columns=["source_code", "trade_status", "source_name"])
    if frame.source_code.duplicated().any():
        raise ValueError("BAO_DUPLICATE：目录证券代码重复")
    return frame.assign(source_business_date=business_date)


def normalize_hs300(raw: bytes, requested_date: str) -> pd.DataFrame:
    """核对一份完整的周度名单，保留实际更新日，不据此推导权重或公告时间。"""
    day = date.fromisoformat(requested_date)
    rows = _page(
        raw,
        1,
        requested_date,
        b"62",
        "query_hs300_stocks",
        "updateDate, code, code_name",
    )
    if len(rows) != 300 or len({code for _, code, _ in rows}) != 300:
        raise ValueError("BAO_HS300_COVERAGE：成分数量不符或代码重复")
    updated = date.fromisoformat(rows[0][0])
    if updated > day or any(stamp != updated.isoformat() for stamp, _, _ in rows):
        raise ValueError("BAO_HS300_DATE：混合多个版本或更新日晚于查询日")
    if any(
        not re.fullmatch(r"(?:sh|sz)\.[0-9]{6}", code) or not name.strip()
        for _, code, name in rows
    ):
        raise ValueError("BAO_HS300_IDENTITY：成分市场、代码或名称无效")
    return pd.DataFrame(
        rows, columns=["source_update_date", "source_code", "source_name"]
    ).assign(requested_date=requested_date)
