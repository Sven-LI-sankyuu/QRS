"""核对深交所现行目录与指定日期的证券分类统计。

工作簿是不可分下载单位。下载前后核对目录日期、总数和首行成员，逐代码
核对完整表；历史公司身份、历史状态和交易资格均需另行取得证据。
"""

import io
import json
import re
import warnings
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from html.parser import HTMLParser

import pandas as pd

from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.pipelines.snapshot_collection import collect_snapshot
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import write_json

FEED_ID = "szse.cn_stock_listing.snapshot"
URL = "https://www.szse.cn/api/report/ShowReport"
REFERER = "https://www.szse.cn/market/product/stock/list/index.html"


class _Name(HTMLParser):
    """只读取目录链接显示的简称，不执行或保留链接HTML。"""

    def __init__(self):
        """建立文本片段。"""
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        """保留链接内的原始名称文字。"""
        self.parts.append(data)


def _plain_name(value):
    """按HTML语义比较简称，保留Unicode名称与特殊字符。"""
    parser = _Name()
    parser.feed(value)
    return "".join(parser.parts).strip()


def _metadata(raw):
    """选择唯一A股页签，拒绝空目录和非法页信息。"""
    payload = json.loads(raw)
    matches = [item for item in payload if item["metadata"]["tabkey"] == "tab1"]
    if len(matches) != 1:
        raise ValueError("SZSE_LISTING_SCHEMA：A股目录页签不唯一")
    result = matches[0]
    meta = result["metadata"]
    if (
        type(meta["recordcount"]) is not int
        or not 0 < meta["recordcount"] <= 10000
        or meta["pageno"] != 1
        or type(meta["pagesize"]) is not int
        or not 0 < meta["pagesize"] <= 10000
        or len(result["data"]) != min(meta["pagesize"], meta["recordcount"])
        or not result["data"]
    ):
        raise ValueError("SZSE_INCOMPLETE_LISTING：目录元数据不完整")
    stamp = pd.to_datetime(meta["subname"].strip(), format="%Y-%m-%d", errors="raise")
    return result, stamp.date().isoformat()


def _workbook(raw, sheet):
    """用现成 Excel 读取器解码指定表，检查压缩包和解析告警。"""
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if (
            sum(item.file_size for item in archive.infolist()) > 32 * 1024 * 1024
            or archive.testzip() is not None
        ):
            raise ValueError("SZSE_INVALID_WORKBOOK：工作簿过大或校验失败")
    with warnings.catch_warnings(record=True) as notices:
        warnings.simplefilter("always")
        try:
            table = pd.read_excel(
                io.BytesIO(raw), sheet_name=sheet, engine="openpyxl", dtype=str
            )
        except ImportError as error:
            raise ValueError("解析深交所工作簿需要安装data扩展中的openpyxl") from error
    notes = [str(notice.message) for notice in notices]
    if any(
        message != "Workbook contains no default style, apply openpyxl's default"
        for message in notes
    ):
        raise ValueError("SZSE_WORKBOOK_WARNING：工作簿出现未核实的解析警告")
    return table, notes


def normalize_listing(raw, metadata):
    """核对全部代码和元数据首行。"""
    table, notes = _workbook(raw, "A股列表")
    required = {"A股代码", "A股简称", "A股上市日期", "公司全称", "板块"}
    if not required <= set(table) or len(table) != metadata["metadata"]["recordcount"]:
        raise ValueError("SZSE_INCOMPLETE_WORKBOOK：完整目录行数或字段不符")
    if table[list(required)].isna().any().any():
        raise ValueError("SZSE_LISTING_IDENTITY：必需的名称或上市日期为空")
    codes = table["A股代码"]
    if (
        codes.isna().any()
        or not codes.str.fullmatch(r"[0-9]{6}").all()
        or codes.duplicated().any()
    ):
        raise ValueError("SZSE_LISTING_IDENTITY：证券代码缺失、重复或格式错误")
    dates = pd.to_datetime(
        table["A股上市日期"], format="%Y-%m-%d", errors="raise"
    ).dt.strftime("%Y-%m-%d")
    for number, item in enumerate(metadata["data"]):
        row = table.iloc[number]
        if (row["A股代码"], row["A股简称"], dates.iloc[number], row["板块"]) != (
            item["agdm"],
            _plain_name(item["agjc"]),
            item["agssrq"],
            item["bk"],
        ):
            raise ValueError("SZSE_CHANGED_LISTING：目录元数据与完整工作簿成员不一致")
    return pd.DataFrame(
        dict(
            symbol=codes + ".SZSE",
            source_code=codes,
            source_name=table["A股简称"],
            source_company_name=table["公司全称"],
            source_board=table["板块"],
            listing_date=dates,
        )
    ), notes


def collect_listing(settings, session_date, *, refresh_reason=None):
    """取完整工作簿并前后核对同版目录，按实际收件时刻发布观察。"""

    def fetch(began, evidence):
        """元数据、完整工作簿和复核元数据均留原件。"""
        from importlib.metadata import version
        from importlib.util import find_spec

        if find_spec("openpyxl") is None:
            raise ValueError("解析深交所完整目录需要安装data扩展中的openpyxl")
        sources = []
        with build_http_session("szse", settings) as client:

            def request(url, params):
                """保存每次实际响应及规范参数。"""
                with client.get(
                    url, params=params, headers={"Referer": REFERER}
                ) as response:
                    response.raise_for_status()
                    raw = response.content
                if len(raw) > 16 * 1024 * 1024:
                    raise ValueError("SZSE_RESPONSE_BUDGET：目录响应超过预算")
                sources.append(
                    retain_raw_response(
                        settings,
                        FEED_ID,
                        raw,
                        dict(
                            provider="szse",
                            url=url,
                            request=params,
                            collection_started_at=began.isoformat(),
                            retrieved_at=datetime.now(UTC).isoformat(),
                            parser_version="szse-listing-1",
                        ),
                    )
                )
                write_json(evidence / "pages.json", dict(sources=sources))
                return raw

            params = dict(CATALOGID="1110", TABKEY="tab1", PAGENO=1)
            first, business_date = _metadata(request(URL + "/data", params))
            raw = request(URL, dict(CATALOGID="1110", TABKEY="tab1", SHOWTYPE="xlsx"))
            last, last_date = _metadata(request(URL + "/data", params))
        if (
            business_date != last_date
            or first["metadata"]["recordcount"] != last["metadata"]["recordcount"]
            or first["data"] != last["data"]
            or business_date > session_date
        ):
            raise ValueError("SZSE_CHANGED_LISTING：采集中目录日期、成员或总数变化")
        frame, notes = normalize_listing(raw, first)
        frame["source_business_date"] = business_date
        return (
            frame,
            sources,
            dict(
                scope="深交所1110目录A股页签现行上市名单",
                source_business_date=business_date,
                business_date_evidence="下载前后目录日期与首行核对；工作簿没有独立的版本时刻",
                normalization_notes=notes,
                parsing_libraries={
                    "pandas": pd.__version__,
                    "openpyxl": version("openpyxl"),
                },
                historical_membership="not_verified",
                permanent_identity="not_verified",
                publication_time="collection_only",
            ),
        )

    return collect_snapshot(
        settings, FEED_ID, session_date, fetch, refresh_reason=refresh_reason
    )


def _amount(text):
    """按原表的两位小数读取非负金额，拒绝错位分组和空值。"""
    if not isinstance(text, str) or not re.fullmatch(
        r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)\.[0-9]{2}", text
    ):
        raise ValueError("SZSE_TOTAL_AMOUNT：成交金额格式错误")
    return Decimal(text.replace(",", ""))


def normalize_daily_totals(raw, payload, business_date):
    """用带日期的市场总貌核对同次下载的工作簿，按元保留两块 A 股的成交额。"""
    reports = [v for v in payload if v["metadata"]["tabkey"] == "tab1"]
    if len(reports) != 1 or reports[0].get("error"):
        raise ValueError("SZSE_TOTAL_REPORT：证券类别统计缺失或不唯一")
    meta = reports[0]["metadata"]
    if (
        meta["catalogid"] != "1803_sczm"
        or meta["name"] != "证券类别统计"
        or meta["subname"] != date.fromisoformat(business_date).isoformat()
        or meta["pagesize"] != -1
        or meta["cols"]["zqsl"] != "数量<br>(只)"
        or meta["cols"]["cjje"] != "成交金额<br>(亿元)"
    ):
        raise ValueError("SZSE_TOTAL_SCHEMA：报告日期、分页或单位不符")
    table, _ = _workbook(raw, "证券类别统计")
    columns = ["证券类别", "数量(只)", "成交金额(元)"]
    if not set(columns) <= set(table):
        raise ValueError("SZSE_TOTAL_SCHEMA：工作簿字段或单位不符")
    groups = ("股票", "主板A股", "主板B股", "创业板A股")
    page = {}
    for item in reports[0]["data"]:
        label = _plain_name(item["lbmc"])
        if label in groups:
            if label in page:
                raise ValueError("SZSE_TOTAL_DUPLICATE：网页重复股票类别")
            page[label] = (item["zqsl"], _amount(item["cjje"]))
    values = {}
    for label, count, amount in table[columns].itertuples(index=False, name=None):
        label = str(label).strip()
        if label not in groups:
            continue
        yuan = _amount(amount)
        # 网页以亿元截到两位小数，原表以元保留到分。只用网页识别同一版。
        if (
            label in values
            or not re.fullmatch(r"[0-9]+", str(count))
            or page.get(label) != (count, yuan // 1_000_000 / 100)
        ):
            raise ValueError("SZSE_TOTAL_EDITION：类别重复或网页与工作簿不一致")
        values[label] = (int(count), yuan)
    if set(values) != set(groups) or any(
        values["股票"][i] != sum(values[k][i] for k in groups[1:]) for i in range(2)
    ):
        raise ValueError("SZSE_TOTAL_COVERAGE：分类缺失或数量、成交额合计不符")
    return pd.DataFrame(
        [
            (business_date, k, *values[k], Decimal("0.01"))
            for k in ("主板A股", "创业板A股")
        ],
        columns=[
            "source_business_date",
            "board",
            "listed_count",
            "turnover_cny",
            "turnover_step_cny",
        ],
    )


def normalize_delisted(pages):
    """逐页验证终止上市页签，保留深市不同股类，不把暂停上市空表当作退市表。"""
    rows = []
    total = None
    for number, payload in enumerate(pages, 1):
        reports = [v for v in payload if v["metadata"]["tabkey"] == "tab2"]
        if len(reports) != 1 or reports[0].get("error"):
            raise ValueError("SZSE_EXIT_REPORT：终止上市报告不唯一")
        meta, records = reports[0]["metadata"], reports[0]["data"]
        if total is None:
            total = meta["recordcount"]
        if (
            meta["catalogid"] != "1793_ssgs"
            or meta["name"] != "终止上市"
            or type(total) is not int
            or not 0 < total <= 10000
            or meta["recordcount"] != total
            or meta["pageno"] != number
            or meta["pagesize"] != 20
            or meta["pagecount"] != (total + 19) // 20
            or not records
            or len(records) != min(20, total - len(rows))
        ):
            raise ValueError("SZSE_EXIT_COVERAGE：终止上市目录缺页或总数变化")
        for item in records:
            code = item["zqdm"]
            start, end = (
                datetime.strptime(item[field], "%Y-%m-%d").date()
                for field in ("ssrq", "zzrq")
            )
            if (
                not isinstance(code, str)
                or not code.isascii()
                or not code.isdigit()
                or len(code) != 6
                or not item["zqjc"].strip()
                or start >= end
            ):
                raise ValueError("SZSE_EXIT_IDENTITY：退市证券身份或区间无效")
            rows.append(
                dict(
                    symbol=code + ".SZSE",
                    source_name=item["zqjc"],
                    listing_date=start.isoformat(),
                    delisted_at=end.isoformat(),
                )
            )
    if not rows or len(rows) != total or len({row["symbol"] for row in rows}) != total:
        raise ValueError("SZSE_EXIT_COVERAGE：重复或遗漏终止上市记录")
    return pd.DataFrame(rows)
