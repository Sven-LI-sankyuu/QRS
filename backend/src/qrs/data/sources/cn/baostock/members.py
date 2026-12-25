"""从 BaoStock 查询原件还原单日证券目录，拒绝客户端无错误码的截断结果。

仅解析已核验的 36 号响应。目录混有基金和指数，须另核产品与披露时点。
"""

import json
import re
from datetime import date
from zlib import crc32

import pandas as pd

END = b"<![CDATA[]]>\n"
PAGE_SIZE = 2000


def normalize_members(pages: list[bytes], business_date: str) -> pd.DataFrame:
    """逐页检查消息长度、校验和、日期和序号，满页必须收到下一页。"""
    date.fromisoformat(business_date)
    rows = []
    complete = False
    for page, raw in enumerate(pages, 1):
        if complete or not raw.endswith(END):
            raise ValueError("BAO_PAGE：末页之后仍有内容或报文截断")
        body, _, checksum = raw[: -len(END)].rpartition(b"\x01")
        header = body[:21].split(b"\x01")
        message = body[21:].decode("utf-8")
        if (
            len(header) != 3
            or header[:2] != [b"00.9.10", b"36"]
            or not header[2].isdigit()
            or int(header[2]) != len(message)
            or checksum != str(crc32(body)).encode()
        ):
            raise ValueError("BAO_FRAME：协议、长度或校验和不符")
        fields = message.split("\x01")
        if (
            len(fields) != 9
            or fields[:3] != ["0", "success", "query_all_stock"]
            or fields[4:6] != [str(page), str(PAGE_SIZE)]
            or fields[7:] != [business_date, "code,tradeStatus,code_name"]
        ):
            raise ValueError("BAO_PAGE：页次、业务日或查询口径不符")
        records = json.loads(fields[6])["record"]
        if not isinstance(records, list) or len(records) > PAGE_SIZE:
            raise ValueError("BAO_SIZE：返回行数异常")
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
