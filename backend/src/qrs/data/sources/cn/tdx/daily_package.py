"""读取通达信沪深京日期整包，逐文件核对映射并保留未核实的原始数值。

该整包含指数、基金等非股票产品，报告日期来自包内文件名；记录头、数量、
金额单位和逐产品币种尚未核实。输出属于探索观察，不能直接作为股票日线、
历史成员或可执行报价。日期文件支持在强ETag不变时续传，原件按授权范围留存。
"""

import io
import math
import re
import struct
import zipfile
from datetime import UTC, date, datetime
from hashlib import sha256
from uuid import uuid4

import pandas as pd

from qrs.data.assets.access import authorization_scope
from qrs.data.assets.feed_merge import feed_root
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.data.instruments.calendar import calendar_for_range
from qrs.data.pipelines.ingestion import retain_raw_response
from qrs.data.pipelines.snapshot_collection import collect_snapshot
from qrs.data.transport.transport_policy import build_http_session
from qrs.io import read_json, write_json

FEED_ID = "tdx.cn_daily_package.snapshot"
BASE_URL = "https://www.tdx.com.cn/products/data/data/g4day/"
MAX_BYTES = 16 * 1024 * 1024


def normalize_package(raw, business_date):
    """核对三地成对文件、索引双射和有限数值，零值与未知品种原样保留。"""
    day = date.fromisoformat(business_date)
    if not 2000 <= day.year <= 2099:
        raise ValueError("TDX_DATE_RANGE：当前包内两位年份合同仅支持2000至2099年")
    suffix = day.strftime("%y%m%d")
    expected = {
        market + suffix + extension
        for market in ("sh", "sz", "bj")
        for extension in (".cod", ".md1")
    }
    rows, counts = [], {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if (
            len(entries) != 6
            or {item.filename for item in entries} != expected
            or sum(item.file_size for item in entries) > 128 * 1024 * 1024
            or archive.testzip() is not None
        ):
            raise ValueError("TDX_PACKAGE_MEMBERS：包内市场、日期、大小或完整性不符")
        for market in ("sh", "sz", "bj"):
            codes = archive.read(market + suffix + ".cod")
            values = archive.read(market + suffix + ".md1")
            count = len(codes) // 150
            if (
                not count
                or len(codes) % 150
                or len(values) % 512
                or len(values) // 512 != count
            ):
                raise ValueError("TDX_PACKAGE_LAYOUT：目录与数值记录不成对")
            seen, indices, positive = set(), set(), 0
            for offset in range(0, len(codes), 150):
                code = codes[offset : offset + 6].decode("ascii")
                index = struct.unpack_from("<H", codes, offset + 32)[0]
                if (
                    not re.fullmatch(r"[A-Za-z0-9]{6}", code)
                    or code in seen
                    or index in indices
                    or index >= count
                ):
                    raise ValueError("TDX_PACKAGE_IDENTITY：证券代码或目录映射不唯一")
                seen.add(code)
                indices.add(index)
                position = index * 512
                reference, opened, high, low, closed = struct.unpack_from(
                    "<5d", values, position + 4
                )
                quantity, amount = struct.unpack_from("<Q8xd", values, position + 56)
                if not all(
                    math.isfinite(value)
                    for value in (reference, opened, high, low, closed, amount)
                ):
                    raise ValueError("TDX_INVALID_VALUE：整包包含非有限数值")
                positive += int(closed > 0)
                rows.append(
                    dict(
                        symbol=market + code,
                        timestamp=pd.Timestamp(day, tz="Asia/Shanghai"),
                        source_business_date=business_date,
                        source_code=code,
                        source_market=market,
                        source_record_header=struct.unpack_from("<I", values, position)[
                            0
                        ],
                        source_reference=reference,
                        source_open=opened,
                        source_high=high,
                        source_low=low,
                        source_close=closed,
                        source_quantity=quantity,
                        source_amount=amount,
                        security_type="unverified",
                        currency=None,
                        time_precision="date",
                    )
                )
            if positive == 0:
                raise ValueError("TDX_NO_PRICES：一个市场的全部记录均无正数收盘值")
            counts[market] = dict(records=count, positive_source_close=positive)
    return pd.DataFrame(rows), counts


def _download(settings, business_date, began, evidence):
    """核对远程大小和ETag，恢复同一资源的残件，完整后留存一次原件。"""
    scope = sha256(authorization_scope(settings, FEED_ID).encode()).hexdigest()[:16]
    staging = feed_root(settings, FEED_ID) / "acquisitions" / scope / business_date
    staging.mkdir(parents=True, exist_ok=True)
    marker = staging / "download.json"
    partial = staging / "archive.zip.part"
    previous = read_json(marker) if marker.exists() else {}
    if previous.get("state") == "complete":
        source = previous["source"]
        with open_verified_dataset_file(
            settings.storage_root, source["raw_path"], source["sha256"]
        ) as handle:
            raw = handle.read()
        return raw, source, {"reused_complete_raw": True}
    url = BASE_URL + business_date.replace("-", "") + ".zip"
    with build_http_session("tdx", settings) as client:
        with client.head(url, headers={"Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            expected = (
                int(response.headers["Content-Length"])
                if response.headers.get("Content-Length")
                else None
            )
            etag = response.headers.get("ETag")
            ranges = response.headers.get("Accept-Ranges") == "bytes"
        if expected is not None and not 0 < expected <= MAX_BYTES:
            raise ValueError("TDX_DOWNLOAD_BUDGET：整包大小超出预算")
        offset = partial.stat().st_size if partial.exists() else 0
        matched = (
            offset
            and expected is not None
            and ranges
            and etag
            and not etag.startswith("W/")
            and etag == previous.get("etag")
            and expected == previous.get("expected")
            and offset <= expected
        )
        if offset and not matched:
            partial.rename(staging / ("replaced-" + uuid4().hex + ".part"))
            offset = 0
        original_start = (
            previous.get("started_at", began.isoformat())
            if matched
            else began.isoformat()
        )
        write_json(
            marker,
            dict(
                state="downloading",
                url=url,
                expected=expected,
                etag=etag,
                started_at=original_start,
            ),
        )
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers.update(Range=f"bytes={offset}-", **{"If-Range": etag})
        if offset != expected:
            with client.get(url, headers=headers, stream=True) as response:
                response.raise_for_status()
                if offset and (
                    response.status_code != 206
                    or response.headers.get("Content-Range")
                    != f"bytes {offset}-{expected - 1}/{expected}"
                ):
                    raise ValueError(
                        "TDX_RESUME_MISMATCH：响应不是原资源的预期残余范围"
                    )
                if not offset and response.status_code != 200:
                    raise ValueError("TDX_DOWNLOAD_RANGE：完整整包请求没有返回完整正文")
                with partial.open("ab" if offset else "wb") as handle:
                    for chunk in response.iter_content(65536):
                        handle.write(chunk)
                        if handle.tell() > MAX_BYTES:
                            raise ValueError("TDX_DOWNLOAD_BUDGET：实际整包超过预算")
        raw = partial.read_bytes()
        if expected is not None and len(raw) != expected:
            raise ValueError("TDX_DOWNLOAD_LENGTH：实际大小与源头声明不符")
    source = retain_raw_response(
        settings,
        FEED_ID,
        raw,
        dict(
            provider="tdx",
            url=url,
            request={"business_date": business_date},
            collection_started_at=original_start,
            retrieved_at=datetime.now(UTC).isoformat(),
            etag=etag,
            parser_version="tdx-package-1",
            date_evidence="archive_member_names",
        ),
    )
    write_json(marker, dict(state="complete", source=source))
    partial.unlink()
    write_json(evidence / "pages.json", dict(sources=[source]))
    return raw, source, dict(resumed_bytes=offset, expected_length=expected)


def collect_package(settings, business_date, *, refresh_reason=None):
    """按报告日期取一个完整整包，历史不可得和确认休市明确区分。"""

    def fetch(began, evidence):
        """报告日期须为已知交易日，原件可恢复，规范表整批发布。"""
        calendar = calendar_for_range("XSHG", business_date, business_date)
        if not calendar.is_session(business_date):
            raise ValueError("TDX_CLOSED_SESSION：已知日历确认该日休市")
        if refresh_reason:
            scope = sha256(authorization_scope(settings, FEED_ID).encode()).hexdigest()[
                :16
            ]
            marker = (
                feed_root(settings, FEED_ID)
                / "acquisitions"
                / scope
                / business_date
                / "download.json"
            )
            if marker.exists():
                marker.rename(marker.with_name("reviewed-" + uuid4().hex + ".json"))
        raw, source, transfer = _download(settings, business_date, began, evidence)
        frame, markets = normalize_package(raw, business_date)
        return (
            frame,
            [source],
            dict(
                scope="沪深京整包中的全部产品，含非股票与零值记录",
                markets=markets,
                transfer=transfer,
                date_evidence="包内三地文件名一致的日期；没有逐行交易时钟",
                quantity_unit="not_verified_per_product",
                amount_unit="not_verified_per_product",
                currency="not_verified_per_product",
                stock_bar_eligibility="not_verified",
            ),
        )

    return collect_snapshot(
        settings, FEED_ID, business_date, fetch, refresh_reason=refresh_reason
    )
