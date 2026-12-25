"""逐页核验深交所两融明细的日期、单位和范围，完整后按收件时刻发布。

仅使用同一响应内含报告日期的明细页。显示两位小数，换算为元、股或份
不会恢复被舍去的精度。汇总、历史公开时刻与永久身份均不从明细推断。
"""

import json
import re
from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd

from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.pipelines.snapshot_collection import collect_snapshot
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import write_json

FEED_ID = "szse.cn_margin.1d.report"
URL = "https://www.szse.cn/api/report/ShowReport/data"
PAGE_SIZE = 20
FIELDS = {
    "jrrzmr": ("融资买入额<br>(亿元)", "financing_purchase_amount", 100_000_000),
    "jrrzye": ("融资余额<br>(亿元)", "financing_balance", 100_000_000),
    "jrrjmc": (
        "融券卖出量<br>(万股/万份)",
        "source_securities_lending_sold_quantity",
        10_000,
    ),
    "jrrjyl": ("融券余量<br>(万股/万份)", "source_securities_lending_quantity", 10_000),
    "jrrjye": ("融券余额<br>(万元)", "securities_lending_balance_amount", 10_000),
    "jrrzrjye": ("融资融券余额<br>(亿元)", "margin_balance", 100_000_000),
}


def normalize_page(payload, business_date, page, *, expected_total=None):
    """拒绝旧缓存、错发页、口径改变与残页，按列名验证单位再换算。"""
    if len(payload) != 1 or payload[0].get("error"):
        raise ValueError("SZSE_MARGIN_REPORT：未取得唯一明细报告")
    meta, records = payload[0]["metadata"], payload[0]["data"]
    total = meta["recordcount"]
    if (
        meta["catalogid"] != "1837_xxpl"
        or meta["tabkey"] != "tab2"
        or meta["name"] != "融资融券交易明细"
        or meta.get("subname") != business_date
        or type(total) is not int
        or not 0 < total <= 10000
        or expected_total is not None
        and expected_total != total
        or meta["pagesize"] != PAGE_SIZE
        or type(meta["pageno"]) is not int
        or meta["pageno"] != page
        or meta["pagecount"] != (total + PAGE_SIZE - 1) // PAGE_SIZE
        or not 1 <= page <= meta["pagecount"]
        or len(records) != min(PAGE_SIZE, total - (page - 1) * PAGE_SIZE)
    ):
        raise ValueError("SZSE_MARGIN_COVERAGE：报告日期、页次或记录总数不符")
    columns = {
        "zqdm": "证券代码",
        "zqjc": "证券简称",
        **{key: v[0] for key, v in FIELDS.items()},
    }
    if meta["cols"] != columns:
        raise ValueError("SZSE_MARGIN_UNITS：列名或披露单位改变")
    rows = []
    for item in records:
        code, name = item.get("zqdm"), item.get("zqjc")
        if (
            set(item) != set(columns)
            or not isinstance(code, str)
            or not re.fullmatch("[0-9]{6}", code)
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise ValueError("SZSE_MARGIN_IDENTITY：证券身份或字段不符")
        row = dict(
            symbol=code + ".SZSE",
            timestamp=pd.Timestamp(business_date, tz="Asia/Shanghai"),
            source_business_date=business_date,
            source_name=name,
            source_code=code,
            security_type="unverified",
            time_precision="date",
            financing_balance_resolution=1_000_000,
        )
        for key, (_, target, scale) in FIELDS.items():
            value = item[key]
            if not isinstance(value, str) or not re.fullmatch(
                r"(?:[0-9]{1,3}(?:,[0-9]{3})*)\.[0-9]{2}", value
            ):
                raise ValueError("SZSE_MARGIN_VALUE：数字分组或精度未核实")
            row[target] = int(Decimal(value.replace(",", "")) * scale)
        rows.append(row)
    return pd.DataFrame(rows), total


def collect_margin(settings, business_date, *, refresh_reason=None):
    """按同一报告日取全明细，逐页留存原件，短页、重页和乱序均不发布。"""

    def fetch(began, evidence):
        """核对请求和响应日期，按首页总数准确取到末页。"""
        calendar = calendar_for_range("XSHG", business_date, business_date)
        if not calendar.is_session(business_date):
            raise ValueError("SZSE_MARGIN_CLOSED：已知日历确认该日休市")
        sources, frames, total = [], [], None
        with build_http_session("szse", settings) as client:
            while total is None or len(frames) * PAGE_SIZE < total:
                page = len(frames) + 1
                params = dict(
                    CATALOGID="1837_xxpl",
                    TABKEY="tab2",
                    txtDate=business_date,
                    PAGENO=page,
                )
                with client.get(
                    URL, params=params, headers={"Referer": "https://www.szse.cn/"}
                ) as response:
                    response.raise_for_status()
                    raw = response.content
                if len(raw) > 256 * 1024:
                    raise ValueError("SZSE_MARGIN_SIZE：单页超过预算")
                sources.append(
                    retain_raw_response(
                        settings,
                        FEED_ID,
                        raw,
                        dict(
                            provider="szse",
                            url=URL,
                            request=params,
                            collection_started_at=began.isoformat(),
                            retrieved_at=datetime.now(UTC).isoformat(),
                            parser_version="szse-margin-1",
                            historical_publication_time="unknown",
                        ),
                    )
                )
                write_json(evidence / "pages.json", dict(sources=sources))
                frame, total = normalize_page(
                    json.loads(raw), business_date, page, expected_total=total
                )
                if (
                    not frame.symbol.is_monotonic_increasing
                    or frame.symbol.duplicated().any()
                    or frames
                    and frame.symbol.iloc[0] <= frames[-1].symbol.iloc[-1]
                ):
                    raise ValueError("SZSE_MARGIN_ORDER：证券代码重复或分页失序")
                frames.append(frame)
        return (
            pd.concat(frames, ignore_index=True),
            sources,
            dict(
                pages=len(frames),
                total_records=total,
                date_evidence="metadata.subname",
                scope="深交所该日融资融券明细，含非股票产品，不含已调出标的汇总",
                publication_time="actual_receipt_only",
                financing_balance_resolution_cny=1_000_000,
                zero_means="displayed_zero_only",
            ),
        )

    return collect_snapshot(
        settings, FEED_ID, business_date, fetch, refresh_reason=refresh_reason
    )
