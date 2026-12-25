"""核对 BaoStock 沪深单日原价、风险状态与独立目录，不推定完整历史。

只处理有原件摘要的单日报告。停牌时保留估值与原量额空值，单独标出
可用成交价格。逐笔撮合、历史发布时间和证券永久身份均须外部证据。
"""

import json
import zlib

import numpy as np
import pandas as pd

from .members import END


def normalize_daily(raw: bytes, business_date: str):
    """核验压缩包完整性、日期与不复权标记，保留源代码以便跨源比对。"""
    if not raw.startswith(b"00.9.10\x0199\x01") or not raw.endswith(END):
        raise ValueError("BAO_DAILY_FRAME：协议或终止标记异常")
    size = int(raw[11:21])
    suffix = raw[21 + size : -len(END)]
    if not (
        suffix.startswith(b"\x01") and suffix.endswith(b"\n") and suffix[1:-1].isdigit()
    ):
        raise ValueError("BAO_DAILY_FRAME：压缩报文长度或尾部不符")
    decoder = zlib.decompressobj()
    data = decoder.decompress(raw[21 : 21 + size], 8 * 1024 * 1024)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("BAO_DAILY_FRAME：报文截断、超限或存在多段数据")
    fields = data.decode().split("\x01")
    if len(fields) != 6 or fields[:3] != [
        "0",
        "success",
        "query_daily_history_k_AStock",
    ]:
        raise ValueError("BAO_DAILY_SCHEMA：查询类型或响应状态不符")
    table = pd.DataFrame(json.loads(fields[4])["record"], columns=fields[5].split(","))
    if (
        table.empty
        or table.columns.duplicated().any()
        or not table.date.eq(business_date).all()
        or table.code.duplicated().any()
        or not table.code.str.fullmatch(r"(?:sh|sz)\.[0-9]{6}", na=False).all()
        or not table.adjustflag.eq("3").all()
        or not table.tradestatus.isin(["0", "1"]).all()
        or not table.isST.isin(["0", "1"]).all()
    ):
        raise ValueError("BAO_DAILY_IDENTITY：日期、状态、复权或代码异常")
    active = table.tradestatus.eq("1")
    numeric = ["open", "high", "low", "close", "volume", "amount"]
    for key in numeric:
        table[key] = pd.to_numeric(table[key].replace("", None), errors="raise")
    traded = table.loc[active, numeric]
    if (
        not np.isfinite(traded).all().all()
        or traded.le(0).any().any()
        or traded.volume.mod(1).ne(0).any()
        or traded.high.lt(traded[["open", "close", "low"]].max(axis=1)).any()
        or traded.low.gt(traded[["open", "close", "high"]].min(axis=1)).any()
        or table.loc[~active, ["volume", "amount"]].fillna(0).ne(0).any().any()
    ):
        raise ValueError("BAO_DAILY_VALUES：量价或停牌证据冲突")
    return table.assign(trade_close=table.close.where(active), suspended=~active)
