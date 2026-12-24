"""按业务日获取上交所两融明细，完整分页核对后保留当前标的范围。

日期逐行由 opDate 证明；历史公开时刻没有独立证据，available_at 使用本次
实际取得时刻。明细包括非股票产品，数量单位依证券类型变化，缺失融券金额
保留为空。明细合计不代表交易所汇总，研究资格须另行取得历史成员与时间证据。
"""

import json
import math
import re
from datetime import UTC, datetime

import pandas as pd

from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.pipelines.snapshot_collection import collect_snapshot
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import write_json

FEED_ID = "sse.cn_margin.1d.report"
URL = "https://query.sse.com.cn/marketdata/tradedata/queryMargin.do"
PAGE_SIZE = 2000
FIELDS = {
    "rzye": "financing_balance",
    "rzmre": "financing_purchase_amount",
    "rzche": "financing_repayment_amount",
    "rqyl": "source_securities_lending_quantity",
    "rqmcl": "source_securities_lending_sold_quantity",
    "rqchl": "source_securities_lending_repaid_quantity",
    "rqylje": "securities_lending_balance_amount",
}


def normalize_page(payload, business_date, page, *, expected_total=None):
    """核对页数、总数和逐行报告日期，已知金额与未分类数量分别保留。"""
    compact = business_date.replace("-", "")
    metadata, records = payload["pageHelp"], payload["result"]
    total = metadata["total"]
    if (
        type(total) is not int
        or not 0 < total <= 10000
        or (expected_total is not None and total != expected_total)
        or metadata["pageNo"] != page
        or metadata["pageSize"] != PAGE_SIZE
        or metadata["pageCount"] != (total + PAGE_SIZE - 1) // PAGE_SIZE
        or payload["detailsDate"] != compact
        or payload["tabType"] != "mxtype"
        or len(records) != min(PAGE_SIZE, total - (page - 1) * PAGE_SIZE)
        or any(payload.get(key) for key in ("actionErrors", "fieldErrors"))
    ):
        raise ValueError("SSE_MARGIN_COVERAGE：业务日期、页次或完整总数不符")
    rows = []
    for item in records:
        if not {"stockCode", "securityAbbr", "opDate", *FIELDS} <= item.keys():
            raise ValueError("SSE_MARGIN_SCHEMA：缺少报告必需字段")
        code = item["stockCode"]
        if (
            not isinstance(code, str)
            or not re.fullmatch(r"[0-9]{6}", code)
            or item["opDate"] != compact
            or not isinstance(item["securityAbbr"], str)
            or not item["securityAbbr"].strip()
        ):
            raise ValueError("SSE_MARGIN_IDENTITY：明细代码、简称或实际业务日期不符")
        row = dict(
            symbol=code + ".SSE",
            timestamp=pd.Timestamp(business_date, tz="Asia/Shanghai"),
            source_code=code,
            source_name=item["securityAbbr"],
            source_business_date=business_date,
            security_type="unverified",
            time_precision="date",
        )
        for source, target in FIELDS.items():
            value = item[source]
            if value is not None and (
                type(value) not in (int, float) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("SSE_MARGIN_VALUE：金额或数量格式无效")
            row[target] = value
        rows.append(row)
    frame = pd.DataFrame(rows)
    if frame.symbol.duplicated().any():
        raise ValueError("SSE_MARGIN_DUPLICATE：明细页内代码重复")
    return frame, total


def collect_margin(settings, business_date, *, refresh_reason=None):
    """按需取单日全部明细页；缺页、错日和跨页重复均保留失败且不发布。"""

    def fetch(began, evidence):
        """以响应的总数确定页数，每页完整保留原件与脱敏请求。"""
        calendar = calendar_for_range("XSHG", business_date, business_date)
        if not calendar.is_session(business_date):
            raise ValueError("SSE_MARGIN_CLOSED：已知日历确认该日休市")
        sources, frames, total, page = [], [], None, 1
        with build_http_session("sse", settings) as client:
            while total is None or (page - 1) * PAGE_SIZE < total:
                params = dict(
                    isPagination="true",
                    tabType="mxtype",
                    detailsDate=business_date.replace("-", ""),
                    **{
                        "pageHelp.pageSize": PAGE_SIZE,
                        "pageHelp.pageNo": page,
                        "pageHelp.beginPage": page,
                        "pageHelp.cacheSize": 1,
                        "pageHelp.endPage": page,
                    },
                )
                with client.get(
                    URL, params=params, headers={"Referer": "https://www.sse.com.cn/"}
                ) as response:
                    response.raise_for_status()
                    raw = response.content
                if len(raw) > 8 * 1024 * 1024:
                    raise ValueError("SSE_MARGIN_BUDGET：明细响应超过预算")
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
                            parser_version="sse-margin-1",
                            historical_publication_time="unknown",
                        ),
                    )
                )
                write_json(evidence / "pages.json", dict(sources=sources))
                frame, total = normalize_page(
                    json.loads(raw), business_date, page, expected_total=total
                )
                frames.append(frame)
                page += 1
        frame = pd.concat(frames, ignore_index=True)
        if frame.symbol.duplicated().any() or len(frame) != total:
            raise ValueError("SSE_MARGIN_DUPLICATE：完整明细跨页重复或缺记录")
        return (
            frame,
            sources,
            dict(
                scope="上交所响应中该业务日的两融明细标的，含非股票产品",
                pages=len(sources),
                total_records=total,
                publication_time="actual_receipt_only",
                historical_eligible_membership="not_verified",
                quantity_unit="shares_or_units_or_lots_by_security_type_not_verified",
                missing_lending_amount=int(
                    frame.securities_lending_balance_amount.isna().sum()
                ),
                aggregation="detail_sum_is_not_official_summary",
            ),
        )

    return collect_snapshot(
        settings, FEED_ID, business_date, fetch, refresh_reason=refresh_reason
    )
