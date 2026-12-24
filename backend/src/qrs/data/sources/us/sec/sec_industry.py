"""将 SEC 季度及月度 SUB 原文接入快照，提供按申报日期重建的行业读取。

读取官方季度 ZIP 及明确选择的月度附注 ZIP，保存完整 SUB 和归档摘要；
其他财务表不进入本行业数据集。公共获取器负责冻结、恢复、发布和登记，
公共审计从原文重算本模块的表。可用时刻使用申报日后纽约零点的明确假设，
不把季度包下载或发布时间写成历史申报的实际传播时间。
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import time
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from qrs.config import Settings
from qrs.data.sources.provider_contracts import (
    IngestRequest,
    RequestChunk,
    SecIndustryQuery,
)
from qrs.data.transport.provider_transport import wait_for_slot
from qrs.io import read_json, sha256_file

from .sec_transport import SecHttp

URL_ROOT = "https://www.sec.gov/files/dera/data/financial-statement-data-sets"
NOTES_URL_ROOT = (
    "https://www.sec.gov/files/dera/data/financial-statement-notes-data-sets"
)
FIELDS = ("adsh", "cik", "name", "sic", "form", "filed", "accepted")


def _archive_spec(chunk: RequestChunk) -> tuple[str, str]:
    """根据明确归档标识返回官方地址和完整申报成员名。"""
    if re.fullmatch(r"20\d{2}q[1-4]", chunk.subject):
        return f"{URL_ROOT}/{chunk.subject}.zip", "sub.txt"
    if re.fullmatch(r"20\d{2}_(0[1-9]|1[0-2])_notes", chunk.subject):
        return f"{NOTES_URL_ROOT}/{chunk.subject}.zip", "sub.tsv"
    raise ValueError("SEC 行业归档标识无效")


def _cached_archive(settings: Settings, chunk: RequestChunk) -> dict[str, Any] | None:
    """复用已直连下载并附大小、摘要及来源记录的完整月度归档。"""
    url, member = _archive_spec(chunk)
    if member != "sub.tsv":
        return None
    target = (
        settings.data_sources_root / "sec/raw_monthly_notes" / f"{chunk.subject}.zip"
    )
    checkpoint = target.with_suffix(".zip.download.json")
    if not target.exists() and not checkpoint.exists():
        return None
    if not target.is_file() or not checkpoint.is_file():
        raise ValueError("SEC 月度归档缓存或下载记录缺失")
    record = read_json(checkpoint)
    if (
        record["source_url"] != url
        or record["bytes"] != target.stat().st_size
        or record["sha256"] != sha256_file(target)
    ):
        raise ValueError("SEC 月度归档缓存的来源、大小或摘要失配")
    result = archive_payload(target.read_bytes(), chunk)
    result["retrieved_at"] = record["downloaded_at"]
    result["download_record_sha256"] = sha256_file(checkpoint)
    result["response_headers"] = record.get("head")
    return result


def archive_payload(content: bytes, chunk: RequestChunk) -> dict[str, Any]:
    """检查成员CRC和大小，完整保留SUB原始字节，禁止部分行截取。"""
    url, member_name = _archive_spec(chunk)
    if not content or len(content) > 400_000_000:
        raise ValueError("SEC 行业 ZIP 为空或超过 400MB 上限")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        entries = archive.infolist()
        members = [entry for entry in entries if entry.filename == member_name]
        if len(members) != 1 or members[0].file_size > 50_000_000:
            raise ValueError(f"SEC 归档必须恰有一个大小合规的 {member_name}")
        member = members[0]
        raw = archive.read(member)
    if len(raw) != member.file_size or zlib.crc32(raw) != member.CRC:
        raise ValueError("SEC SUB成员字节数或CRC不符")
    return {
        "capture_level": "complete_archive_member",
        "source_url": url,
        "archive_sha256": hashlib.sha256(content).hexdigest(),
        "archive_bytes": len(content),
        "archive_members": [
            {"name": x.filename, "bytes": x.file_size, "crc32": x.CRC} for x in entries
        ],
        "member": member_name,
        "member_sha256": hashlib.sha256(raw).hexdigest(),
        "member_base64": base64.b64encode(raw).decode("ascii"),
        "warnings": [],
    }


def fetch_industry(
    settings: Settings, request: IngestRequest, chunk: RequestChunk
) -> dict[str, Any]:
    """复用SEC请求身份与共享限流；仅网络/API暂时错误可有界重试。"""
    query = request.query
    if not isinstance(query, SecIndustryQuery):
        raise TypeError("行业获取仅接受SecIndustryQuery")
    from qrs.data.sources.provider_contracts import plan_chunks

    if chunk not in plan_chunks(request):
        raise ValueError("SEC 行业分块不属于冻结请求")
    cached = _cached_archive(settings, chunk)
    if cached is not None:
        return cached
    client = SecHttp(
        settings,
        settings.data_sources_root,
        query.contact_email,
        request.timeout_seconds,
        request.max_attempts,
    )
    url, _ = _archive_spec(chunk)
    try:
        for attempt in range(request.max_attempts):
            wait_for_slot(settings, "sec", 0.5)
            try:
                response = client.session.get(
                    url, timeout=request.timeout_seconds, allow_redirects=False
                )
            except (requests.Timeout, requests.ConnectionError):
                if attempt + 1 == request.max_attempts:
                    raise RuntimeError(f"SEC季度包网络请求失败: {url}") from None
                time.sleep(min(2**attempt, 30))
                continue
            if (
                response.status_code in {429, 500, 502, 503, 504}
                and attempt + 1 < request.max_attempts
            ):
                delay = max(
                    min(2**attempt, 30), float(response.headers.get("Retry-After", 0))
                )
                if delay > 60:
                    raise RuntimeError("SEC要求等待超过60秒，请稍后显式恢复")
                time.sleep(delay)
                continue
            if response.status_code != 200:
                raise RuntimeError(f"SEC季度包HTTP {response.status_code}: {url}")
            media = response.headers.get("Content-Type", "").split(";")[0].lower()
            if media not in {
                "application/zip",
                "application/x-zip-compressed",
                "application/octet-stream",
            }:
                raise ValueError(f"SEC季度包媒体类型不符: {media}")
            result = archive_payload(response.content, chunk)
            result["retrieved_at"] = datetime.now(UTC).isoformat()
            result["response_last_modified"] = response.headers.get("Last-Modified")
            return result
    finally:
        client.close()
    raise RuntimeError("SEC季度包未完成")


def normalize_industry(
    request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> pd.DataFrame:
    """从完整SUB重算发行人行业，缺失代码保留原文及明确状态。"""
    query = request.query
    if not isinstance(query, SecIndustryQuery):
        raise TypeError("行业转换仅接受SecIndustryQuery")
    from qrs.data.sources.provider_contracts import plan_chunks

    if chunk not in plan_chunks(request):
        raise ValueError("SEC 行业分块不属于冻结请求")
    url, member_name = _archive_spec(chunk)
    if (
        payload["source_url"] != url
        or payload["member"] != member_name
        or payload["capture_level"] != "complete_archive_member"
    ):
        raise ValueError("SEC行业来源身份不符")
    raw = base64.b64decode(payload["member_base64"], validate=True)
    if hashlib.sha256(raw).hexdigest() != payload["member_sha256"]:
        raise ValueError("SEC行业原文摘要不符")
    members = [x for x in payload["archive_members"] if x["name"] == member_name]
    if (
        len(members) != 1
        or members[0]["bytes"] != len(raw)
        or members[0]["crc32"] != zlib.crc32(raw)
    ):
        raise ValueError("SEC行业成员清单不符")
    data = pd.read_csv(io.BytesIO(raw), sep="\t", dtype=str, keep_default_na=False)
    if not set(FIELDS).issubset(data.columns):
        raise ValueError("SEC SUB缺少必要字段")
    if not data.cik.str.fullmatch(r"\d{1,10}").all():
        raise ValueError("SEC SUB发行人身份格式不符")
    data["cik"] = data.cik.str.zfill(10)
    data = data.loc[data.cik.isin({x.cik for x in query.issuers}), list(FIELDS)].copy()
    if (
        not data.adsh.str.fullmatch(r"\d{10}-\d{2}-\d{6}").all()
        or data.duplicated(["cik", "adsh"]).any()
    ):
        raise ValueError("SEC行业申报身份重复或格式不符")
    filed = pd.to_datetime(data.filed, format="%Y%m%d", errors="raise")
    data = data.loc[
        (filed >= pd.Timestamp(query.start))
        & (filed < pd.Timestamp(query.end_exclusive))
    ].copy()
    if data.empty and not request.allow_empty_chunks:
        raise ValueError("SEC行业季度没有所请求发行人的记录，未允许空块")
    filed = filed.loc[data.index]
    data["filing_date"] = filed.dt.strftime("%Y-%m-%d")
    data["available_at"] = (
        (filed + pd.Timedelta(days=1))
        .dt.tz_localize("America/New_York")
        .dt.tz_convert("UTC")
    )
    data["sic_raw"] = data.sic
    valid = data.sic.str.fullmatch(r"\d{1,4}") & ~data.sic.isin(
        ["0", "00", "000", "0000"]
    )
    invalid = ~valid & ~data.sic.isin(["", "0", "00", "000", "0000"])
    if invalid.any():
        raise ValueError("SEC行业代码存在未支持的格式")
    data["status"] = valid.map({True: "valid", False: "missing_sic"})
    data["sic"] = data["sic"].astype("string").mask(~valid).str.zfill(4)
    data["classification"] = "SEC-SIC"
    data["quarter"] = chunk.subject
    if member_name == "sub.tsv":
        data["quarter"] = f"{chunk.start.year}q{(chunk.start.month - 1) // 3 + 1}"
    data["source_url"] = payload["source_url"]
    data["retrieved_at"] = payload["retrieved_at"]
    data["member_sha256"] = payload["member_sha256"]
    data = data.rename(
        columns={"adsh": "accession_number", "accepted": "accepted_raw"}
    ).drop(columns="filed")
    return data.sort_values(["cik", "available_at", "accession_number"]).reset_index(
        drop=True
    )


def audit_industry(path: Path, request: IngestRequest) -> list[dict[str, Any]]:
    """逐发行人汇总缺失和分类变更，不把缺少事实误报成完整覆盖。"""
    from qrs.data.sources.provider_contracts import plan_chunks

    query = request.query
    if not isinstance(query, SecIndustryQuery):
        raise TypeError("行业审计仅接受SecIndustryQuery")
    frame = pd.concat(
        [
            pd.read_parquet(path / "chunks" / f"{c.key}.parquet")
            for c in plan_chunks(request)
        ],
        ignore_index=True,
    )
    if frame.empty or frame.duplicated(["cik", "accession_number"]).any():
        raise ValueError("SEC行业全表为空或跨季度申报重复")
    rows = []
    for cik in sorted({x.cik for x in query.issuers}):
        part = frame.loc[frame.cik == cik]
        valid = part.loc[part.status == "valid"]
        rows.append(
            {
                "cik": cik,
                "rows": len(part),
                "valid_rows": len(valid),
                "missing_rows": len(part) - len(valid),
                "codes": sorted(valid.sic.unique()),
                "first_filing": part.filing_date.min() if len(part) else None,
                "last_filing": part.filing_date.max() if len(part) else None,
            }
        )
    return rows


def load_industry(path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    """一次读取已审计行业表，供多个历史决策复用同一份冻结输入。"""
    from qrs.data.pipelines.ingestion import _validated_snapshot, iter_snapshot_frames

    manifest, report = _validated_snapshot(path)
    if report.get("scope") != "sec_industry_date_research" or not report.get(
        "research_ready"
    ):
        raise ValueError("SEC行业数据未取得专用研究资格")
    SecIndustryQuery.model_validate(manifest["request"]["query"])
    return pd.concat(iter_snapshot_frames(path), ignore_index=True), manifest


def select_industry(
    frame: pd.DataFrame,
    manifest: dict[str, Any],
    decision_at: str | datetime,
    symbols: list[str],
    max_age_days: int = 400,
) -> pd.DataFrame:
    """选择历史已知行业事实；冲突和过旧失败，无申报时显式返回未知。"""
    query = SecIndustryQuery.model_validate(manifest["request"]["query"])
    decision = pd.Timestamp(decision_at)
    if (
        decision.tzinfo is None
        or not 1 <= max_age_days <= 730
        or not symbols
        or len(symbols) != len(set(symbols))
    ):
        raise ValueError("行业读取要求含时区决策、唯一证券和有效陈旧上限")
    local_date = decision.tz_convert("America/New_York").date()
    if not query.start <= local_date < query.end_exclusive:
        raise ValueError("行业决策超出数据申报覆盖区间，请正式更新数据")
    relation = {x.instrument_id.split(":", 1)[1]: x for x in query.issuers}
    if set(symbols) - set(relation):
        raise ValueError("行业读取缺少冻结发行人关系")
    frame = frame.loc[frame.available_at <= decision].copy()
    output = []
    for symbol in symbols:
        issuer = relation[symbol]
        part = frame.loc[frame.cik == issuer.cik]
        if part.empty:
            output.append(
                {
                    "symbol": symbol,
                    "instrument_id": issuer.instrument_id,
                    "cik": issuer.cik,
                    "sic": None,
                    "classification": query.classification,
                    "available_at": pd.NaT,
                    "status": "no_filing_as_of",
                    "mapping_status": issuer.mapping_status,
                    "decision_at": decision,
                }
            )
            continue
        latest = part.loc[part.available_at == part.available_at.max()]
        statuses = set(latest.status)
        if len(statuses) != 1 or not statuses <= {"valid", "missing_sic"}:
            raise ValueError(f"{symbol} 最新申报行业状态同日冲突")
        if "valid" in statuses and latest.sic.nunique() != 1:
            raise ValueError(f"{symbol} 最新申报 SIC 同日冲突")
        if "missing_sic" in statuses and latest.sic.notna().any():
            raise ValueError(f"{symbol} SIC 缺失状态与原始值冲突")
        row = latest.sort_values("accession_number").iloc[-1].to_dict()
        if decision - row["available_at"] > pd.Timedelta(days=max_age_days):
            raise ValueError(f"{symbol} 行业事实超过陈旧上限")
        row.update(
            symbol=symbol,
            instrument_id=issuer.instrument_id,
            mapping_status=issuer.mapping_status,
            decision_at=decision,
        )
        output.append(row)
    return pd.DataFrame(output)


def read_industry(
    path: Path, decision_at: str | datetime, symbols: list[str], max_age_days: int = 400
) -> pd.DataFrame:
    """为CLI提供校验并读取一个历史时点的公共便捷入口。"""
    frame, manifest = load_industry(path)
    return select_industry(frame, manifest, decision_at, symbols, max_age_days)


def select_known_industry(
    frame: pd.DataFrame, decision_at, symbols: list[str]
) -> pd.DataFrame:
    """为已规范化的行业事件选择可知标签；同时刻矛盾仍明确拒绝。"""
    decision = pd.Timestamp(decision_at)
    if decision.tzinfo is None:
        raise ValueError("行业决策时刻必须包含时区")
    known = frame.loc[
        frame.symbol.isin(symbols)
        & pd.to_datetime(frame.available_at, utc=True).le(decision)
    ].copy()
    if known.empty:
        return known
    latest = known.groupby("symbol").available_at.transform("max")
    selected = known.loc[known.available_at.eq(latest)]
    if selected.groupby("symbol").sic.nunique().gt(1).any():
        raise ValueError("行业同时刻标签冲突")
    if (
        "status" in selected
        and not selected.status.isin(["valid", "missing_sic"]).all()
    ):
        raise ValueError("行业事实状态冲突")
    return (
        selected.sort_values(["symbol", "available_at"])
        .drop_duplicates("symbol", keep="last")
        .reset_index(drop=True)
    )
