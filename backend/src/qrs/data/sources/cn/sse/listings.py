"""获取上交所主板 A 股与科创板现行目录，核对指定日期的成交概况。

官网股票目录不能查询历史版本，证券代码和公司代码也不足以证明永久主体
身份。结果仅供现行观察和独立代码核对，不能直接生成历史股票池或交易许可。
"""

import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal

import pandas as pd

from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.pipelines.snapshot_collection import collect_snapshot
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import write_json

FEED_ID = "sse.cn_stock_listing.snapshot"
URL = "https://query.sse.com.cn/sseQuery/commonQuery.do"
REFERER = "https://www.sse.com.cn/assortment/stock/list/share/"


def normalize_listing(payload, stock_type):
    """核对单板完整返回、行序号、代码和上市日期，未知状态原样留存。"""
    records = payload["result"]
    total = payload["pageHelp"]["total"]
    if type(total) is not int or not 0 < total <= 10000 or len(records) != total:
        raise ValueError("SSE_INCOMPLETE_LISTING：未取得完整板块目录")
    required = {
        "A_STOCK_CODE",
        "STOCK_TYPE",
        "LIST_DATE",
        "NUM",
        "SEC_NAME_CN",
        "FULL_NAME",
        "COMPANY_CODE",
        "STATE_CODE",
        "STATE_CODE_STOCK",
        "DELIST_DATE",
    }
    rows = []
    for number, item in enumerate(records, 1):
        if not required <= item.keys():
            raise ValueError("SSE_LISTING_SCHEMA：缺少证券身份字段")
        code = item["A_STOCK_CODE"]
        if (
            not isinstance(code, str)
            or len(code) != 6
            or not code.isascii()
            or not code.isdigit()
            or item["STOCK_TYPE"] != stock_type
            or str(item["NUM"]) != str(number)
        ):
            raise ValueError("SSE_LISTING_IDENTITY：证券类型、代码或行次不符")
        listed = (
            pd.to_datetime(item["LIST_DATE"], format="%Y%m%d", errors="raise")
            .date()
            .isoformat()
        )
        rows.append(
            dict(
                symbol=code + ".SSE",
                source_code=code,
                source_name=item["SEC_NAME_CN"],
                source_company_name=item["FULL_NAME"],
                source_company_code=item["COMPANY_CODE"],
                source_listing_type=stock_type,
                listing_date=listed,
                source_company_state=item["STATE_CODE"],
                source_security_state=item["STATE_CODE_STOCK"],
                source_delist_date=item["DELIST_DATE"],
                source_business_date=None,
            )
        )
    frame = pd.DataFrame(rows)
    if frame.symbol.duplicated().any():
        raise ValueError("SSE_DUPLICATE_LISTING：目录代码重复")
    return frame


def normalize_daily_totals(payload, business_date):
    """按明细自身的日期取两块板的量额，保留交易所百万股和百万元的分辨率。"""
    day = date.fromisoformat(business_date).strftime("%Y%m%d")
    if (
        payload.get("sqlId") != "COMMON_SSE_SJ_GPSJ_CJGK_MRGK_C"
        or payload.get("isPagination") != "false"
        or payload.get("actionErrors")
        or payload.get("fieldErrors")
    ):
        raise ValueError("SSE_TOTAL_REPORT：报告口径错误或响应不完整")
    boards = {"01": "主板A股", "03": "科创板"}
    rows = {}
    for item in payload["result"]:
        code = item["PRODUCT_CODE"]
        if code not in boards:
            continue
        if code in rows or item["TRADE_DATE"] != day:
            raise ValueError("SSE_TOTAL_EDITION：重复板块或日期不符")
        count = item["LIST_NUM"]
        volume, amount = item["TRADE_VOL"], item["TRADE_AMT"]
        if not re.fullmatch(r"[1-9][0-9]*", str(count)) or any(
            not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", str(v))
            for v in (amount, volume)
        ):
            raise ValueError("SSE_TOTAL_VALUES：挂牌数、成交量额或精度异常")
        rows[code] = dict(
            source_business_date=business_date,
            board=boards[code],
            listed_count=int(count),
            turnover_cny=Decimal(str(amount)) * 100_000_000,
            turnover_step_cny=Decimal(1_000_000),
            volume=int(Decimal(str(volume)) * 100_000_000),
            volume_step=1_000_000,
        )
    if rows.keys() != boards.keys():
        raise ValueError("SSE_TOTAL_COVERAGE：主板 A 股或科创板缺失")
    return pd.DataFrame([rows[code] for code in boards])


def collect_listing(settings, session_date, *, refresh_reason=None):
    """按需取两份完整板块响应，全部核验通过才发布同轮目录观察。"""

    def fetch(began, evidence):
        """每个板块只取一个完整响应，保留官网参数及原件。"""
        sources, frames = [], []
        with build_http_session("sse", settings) as client:
            for stock_type in ("1", "8"):
                params = dict(
                    sqlId="COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L",
                    type="inParams",
                    STOCK_TYPE=stock_type,
                    COMPANY_STATUS="2,4,5,7,8",
                    REG_PROVINCE="",
                    CSRC_CODE="",
                    STOCK_CODE="",
                    isPagination="true",
                    **{
                        "pageHelp.pageSize": 10000,
                        "pageHelp.pageNo": 1,
                        "pageHelp.beginPage": 1,
                        "pageHelp.cacheSize": 1,
                    },
                )
                with client.get(
                    URL, params=params, headers={"Referer": REFERER}
                ) as response:
                    response.raise_for_status()
                    raw = response.content
                if len(raw) > 16 * 1024 * 1024:
                    raise ValueError("SSE_RESPONSE_BUDGET：目录响应超过预算")
                sources.append(
                    retain_raw_response(
                        settings,
                        FEED_ID,
                        raw,
                        dict(
                            provider="sse",
                            url=URL,
                            request=params,
                            collection_started_at=began.isoformat(),
                            retrieved_at=datetime.now(UTC).isoformat(),
                            parser_version="sse-listing-1",
                        ),
                    )
                )
                write_json(evidence / "pages.json", dict(sources=sources))
                frames.append(normalize_listing(json.loads(raw), stock_type))
        return (
            pd.concat(frames, ignore_index=True),
            sources,
            dict(
                scope="上交所官网主板A股与科创板现行目录，保留存托凭证等来源分类边界",
                boards={
                    stock_type: len(frame)
                    for stock_type, frame in zip(("1", "8"), frames, strict=True)
                },
                historical_membership="not_verified",
                permanent_identity="not_verified",
                publication_time="collection_only",
            ),
        )

    return collect_snapshot(
        settings, FEED_ID, session_date, fetch, refresh_reason=refresh_reason
    )


def normalize_delisted(payload, stock_type):
    """核对终止上市单板目录，保留交易所简称和日期，不回填历史可知时刻。"""
    records = payload["result"]
    meta = payload["pageHelp"]
    if (
        not records
        or stock_type not in {"1", "8"}
        or meta["total"] != len(records)
        or meta["pageNo"] != 1
        or meta["pageCount"] != 1
        or payload.get("actionErrors")
        or payload.get("fieldErrors")
    ):
        raise ValueError("SSE_EXIT_COVERAGE：退市目录不完整")
    rows = []
    for number, item in enumerate(records, 1):
        code = item["A_STOCK_CODE"]
        name = item["COMPANY_ABBR"]
        if (
            item["STOCK_TYPE"] != stock_type
            or item["STATE_CODE"] != "3"
            or str(item["NUM"]) != str(number)
            or not isinstance(code, str)
            or not code.isascii()
            or not code.isdigit()
            or len(code) != 6
            or not isinstance(name, str)
            or name.strip() in {"", "-"}
        ):
            raise ValueError("SSE_EXIT_IDENTITY：证券身份或终止状态不符")
        start, end = (
            datetime.strptime(item[field], "%Y%m%d").date()
            for field in ("LIST_DATE", "DELIST_DATE")
        )
        if start >= end:
            raise ValueError("SSE_EXIT_INTERVAL：退市区间无效")
        rows.append(
            dict(
                symbol=code + ".SSE",
                source_name=name,
                source_listing_type=stock_type,
                listing_date=start.isoformat(),
                delisted_at=end.isoformat(),
            )
        )
    frame = pd.DataFrame(rows)
    if frame.symbol.duplicated().any():
        raise ValueError("SSE_EXIT_IDENTITY：重复代码需核对主体")
    return frame
