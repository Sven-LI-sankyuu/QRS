"""将 SEC 申报、公司事实及 P0 文档接入公共来源快照。

按冻结发行人遍历当前目录和目标范围历史分片，保存原始 JSON、原文和附件；
公司事实保留申报版本和十进制数值，额外表由同一完成清单与哈希保护。
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd
from lxml import html

from qrs.config import Settings
from qrs.data.sources.provider_contracts import (
    IngestRequest,
    RequestChunk,
    SecFinancialQuery,
)
from qrs.io import read_json, write_yaml

from .sec_transport import SecHttp, load_api

METRICS = {
    "revenue": [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ],
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "operating_cash_flow": ["NetCashProvidedByUsedInOperatingActivities"],
    "capital_expenditure": ["PaymentsToAcquirePropertyPlantAndEquipment"],
    "total_assets": ["Assets"],
    "total_liabilities": ["Liabilities"],
    "equity": [
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ],
    "cash": ["CashAndCashEquivalentsAtCarryingValue"],
    "eps_basic": ["EarningsPerShareBasic"],
    "eps_diluted": ["EarningsPerShareDiluted"],
}
FACT_COLUMNS = [
    "fact_id",
    "cik",
    "taxonomy",
    "concept",
    "unit",
    "period_start",
    "period_end",
    "instant_or_duration",
    "accession_number",
    "value",
    "dimensions",
    "context_ref",
    "context_status",
    "filing_date",
    "accepted_at",
    "available_at",
    "form",
    "is_amendment",
    "fiscal_year",
    "fiscal_period",
    "frame",
    "source_url",
    "retrieved_at",
]


def stable_id(value: Any) -> str:
    """为精确事实内容计算稳定身份，冲突值分别保留。"""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def prepare_universe(
    settings: Settings,
    universe_id: str,
    revision: str,
    start: str,
    end: str,
    email: str,
    output: Path,
) -> dict[str, Any]:
    """以官方当前代码表核对既有池，冻结逐股关系和无法映射的候选。"""
    universe = settings.universes_root / universe_id / "revisions" / revision
    manifest = read_json(universe / "manifest.json")
    members = pd.read_parquet(universe / "members.parquet")
    if (
        manifest["universe_id"] != universe_id
        or manifest["revision"] != revision
        or len(members) != manifest["symbol_count"]
    ):
        raise ValueError("Universe 版本与成员不一致")
    root = settings.storage_root / "sec-discovery" / f"{universe_id}-{revision}"
    client = SecHttp(settings, root, email, 60, 3)
    try:
        entry = client.get(
            "https://www.sec.gov/files/company_tickers.json", "company_tickers.json"
        )
        tickers = load_api(root, entry)
    finally:
        client.close()
    mapping: dict[str, list[str]] = {}
    for row in tickers.values():
        mapping.setdefault(row["ticker"].replace(".", "-"), []).append(
            str(row["cik_str"]).zfill(10)
        )
    issuers, missing = [], {}
    for symbol in members["symbol"]:
        matches = sorted(set(mapping.get(symbol, [])))
        if len(matches) != 1:
            missing[symbol] = (
                "official_current_ticker_not_found"
                if not matches
                else "ambiguous_official_ticker"
            )
            continue
        issuers.append(
            {
                "cik": matches[0],
                "instrument_id": f"us_equity:{symbol}",
                "valid_from": start,
                "valid_to": end,
                "mapping_status": "current_sample",
                "evidence": (
                    f"SEC company_tickers.json sha256={entry['sha256']}; "
                    "当前代码关系用于现存样本，未核验历史变更"
                ),
            }
        )
    request = IngestRequest.model_validate(
        {
            "dataset_id": "us-sp500-nasdaq100-current-union-sec-financial-5y",
            "description": (
                f"SEC 官方五年财务版本及 P0 文档；完整候选池 {universe_id}@{revision}，"
                "现存样本含幸存者偏差"
            ),
            "allow_empty_chunks": True,
            "timeout_seconds": 60,
            "max_attempts": 3,
            "query": {
                "kind": "sec_financial",
                "contact_email": email,
                "ciks": sorted({item["cik"] for item in issuers}),
                "issuers": issuers,
                "symbols": members["symbol"].tolist(),
                "unmapped_symbols": missing,
                "universe_id": universe_id,
                "universe_revision": revision,
                "start": start,
                "end_exclusive": end,
            },
        }
    )
    if output.exists():
        raise FileExistsError("SEC 配置已存在，拒绝覆盖冻结关系")
    write_yaml(output, request.model_dump(mode="json"))
    return {
        "config": str(output),
        "candidate_count": len(members),
        "issuer_count": len(request.query.ciks),
        "mapped_security_count": len(issuers),
        "unmapped_symbols": missing,
        "evidence": entry,
    }


def _filings(columns: dict[str, Any]) -> list[dict[str, Any]]:
    """严格展开 SEC 列式目录，拒绝字段长度不一致。"""
    count = len(columns["accessionNumber"])
    if any(len(values) != count for values in columns.values()):
        raise ValueError("SEC 目录各列长度不一致")
    return [{key: values[i] for key, values in columns.items()} for i in range(count)]


def filing_records(
    payload: dict[str, Any], query: SecFinancialQuery
) -> list[dict[str, Any]]:
    """从已冻结的完整目录按表单和日期选择申报，接受时间要求显式时区。"""
    rows = _filings(payload["submissions"]["filings"]["recent"])
    for history in payload["history"]:
        rows.extend(_filings(history["data"]))
    found = {}
    for row in rows:
        if (
            not str(query.start) <= row["filingDate"] < str(query.end_exclusive)
            or row["form"] not in query.form_types
        ):
            continue
        accepted = pd.Timestamp(row["acceptanceDateTime"])
        if accepted.tzinfo is None:
            raise ValueError("SEC 接受时间缺少明确时区")
        accepted = accepted.tz_convert("UTC")
        accession = row["accessionNumber"]
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
            raise ValueError("SEC accession 格式错误")
        record = {
            "cik": payload["cik"],
            "accession_number": accession,
            "form": row["form"],
            "report_period": row.get("reportDate") or None,
            "filing_date": row["filingDate"],
            "accepted_at": accepted.isoformat(),
            "available_at": (accepted + pd.Timedelta(hours=1)).isoformat(),
            "primary_document": row["primaryDocument"],
            "is_amendment": row["form"].endswith("/A"),
            "items": row.get("items", ""),
            "time_precision": "second",
        }
        if accession in found and found[accession] != record:
            raise ValueError("SEC 当前与历史目录存在冲突申报")
        found[accession] = record
    return sorted(
        found.values(), key=lambda row: (row["accepted_at"], row["accession_number"])
    )


def _document_selection(
    content: bytes, filing: dict[str, Any]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """从官方申报索引选择主文档和文本 EX-99 附件，其他文档记录排除理由。"""
    document = html.fromstring(content)
    selected, excluded = [], []
    for row in document.xpath('//table[contains(@class,"tableFile")]/tr'):
        cells = row.xpath("./td")
        if len(cells) < 4:
            continue
        links = cells[2].xpath(".//a/@href")
        if not links:
            continue
        name = links[0].split("/")[-1]
        document_type = cells[3].text_content().strip()
        is_instance = (
            document_type in {"XML", "EX-101.INS"}
            and name.lower().endswith(".xml")
            and (
                document_type == "EX-101.INS"
                or "XBRL INSTANCE" in cells[1].text_content().upper()
            )
        )
        if (
            name == filing["primary_document"]
            or (
                document_type.startswith("EX-99")
                and name.lower().endswith((".htm", ".html", ".txt"))
            )
            or is_instance
        ):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                raise ValueError("SEC 文档名不符合路径白名单")
            selected.append({"document_name": name, "document_type": document_type})
        elif document_type.startswith("EX-99"):
            excluded.append(
                {
                    "document_name": name,
                    "document_type": document_type,
                    "reason": "outside_frozen_text_attachment_policy",
                }
            )
    if not any(row["document_name"] == filing["primary_document"] for row in selected):
        raise ValueError("SEC 申报索引缺少主文档")
    return selected, excluded


def fetch_financial(
    settings: Settings, request: IngestRequest, chunk: RequestChunk, root: Path
) -> dict[str, Any]:
    """获取一个发行人的冻结原始输入，逐文件检查点支持断点恢复。"""
    query = request.query
    if not isinstance(query, SecFinancialQuery):
        raise TypeError("SEC 财务获取器要求 SecFinancialQuery")
    client = SecHttp(
        settings,
        root,
        query.contact_email,
        request.timeout_seconds,
        request.max_attempts,
    )
    files, documents, excluded = [], [], []
    prefix = f"sec/{chunk.subject}"
    if request.parent_revision is not None:
        from .sec_updates import reuse_parent_documents

        reuse_parent_documents(root, request, chunk.subject)
    try:
        main = client.get(
            f"https://data.sec.gov/submissions/CIK{chunk.subject}.json",
            f"{prefix}/submissions.json",
        )
        files.append(main)
        submissions = load_api(root, main)
        if str(submissions["cik"]).zfill(10) != chunk.subject:
            raise ValueError("SEC 目录发行人身份冲突")
        history = []
        for item in submissions["filings"]["files"]:
            if item["filingFrom"] < str(chunk.end_exclusive) and item[
                "filingTo"
            ] >= str(chunk.start):
                if not re.fullmatch(r"CIK\d{10}-submissions-\d+\.json", item["name"]):
                    raise ValueError("SEC 历史分片名称不符合白名单")
                entry = client.get(
                    f"https://data.sec.gov/submissions/{item['name']}",
                    f"{prefix}/{item['name']}",
                )
                files.append(entry)
                history.append({"name": item["name"], "data": load_api(root, entry)})
        facts = client.get(
            f"https://data.sec.gov/api/xbrl/companyfacts/CIK{chunk.subject}.json",
            f"{prefix}/companyfacts.json",
        )
        files.append(facts)
        payload = {
            "capture_level": "raw_response",
            "warnings": [],
            "cik": chunk.subject,
            "submissions": submissions,
            "history": history,
            "companyfacts": load_api(root, facts),
            "retrieved_at": facts["retrieved_at"],
        }
        if str(payload["companyfacts"]["cik"]).zfill(10) != chunk.subject:
            raise ValueError("SEC 公司事实发行人身份冲突")
        filings = filing_records(payload, query)
        for filing in filings:
            accession = filing["accession_number"]
            base = (
                f"https://www.sec.gov/Archives/edgar/data/{int(chunk.subject)}/"
                f"{accession.replace('-', '')}"
            )
            folder = f"{prefix}/{accession}"
            index = client.get(f"{base}/{accession}-index.html", f"{folder}/index.html")
            files.append(index)
            chosen, skipped = _document_selection(
                (root / index["path"]).read_bytes(), filing
            )
            excluded.extend({**row, "accession_number": accession} for row in skipped)
            for row in chosen:
                entry = client.get(
                    f"{base}/{row['document_name']}", f"{folder}/{row['document_name']}"
                )
                files.append(entry)
                documents.append(
                    {
                        **row,
                        **entry,
                        "cik": chunk.subject,
                        "accession_number": accession,
                        "is_primary": row["document_name"]
                        == filing["primary_document"],
                        "preliminary": filing["form"].startswith("8-K"),
                    }
                )
        payload.update(
            documents=documents, excluded_documents=excluded, artifact_files=files
        )
        return payload
    finally:
        client.close()


def normalize_financial(
    request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> pd.DataFrame:
    """保留全部所选申报的标准分类事实，原始上下文缺失显式标记。"""
    query = request.query
    if not isinstance(query, SecFinancialQuery):
        raise TypeError("SEC 事实转换要求财务查询")
    filings = {row["accession_number"]: row for row in filing_records(payload, query)}
    rows = {}
    for taxonomy, concepts in payload["companyfacts"]["facts"].items():
        for concept, metadata in concepts.items():
            for unit, values in metadata["units"].items():
                for fact in values:
                    filing = filings.get(fact["accn"])
                    if filing is None:
                        continue
                    value = str(fact["val"])
                    if not Decimal(value).is_finite():
                        raise ValueError("SEC 原始事实含非有限数值")
                    if (
                        fact["form"] != filing["form"]
                        or fact["filed"] != filing["filing_date"]
                    ):
                        raise ValueError("SEC 公司事实与申报目录的表单或日期冲突")
                    start = fact.get("start")
                    end = fact["end"]
                    core_concepts = {
                        name for choices in METRICS.values() for name in choices
                    }
                    if (start and start > end) or (
                        end > filing["filing_date"] and concept in core_concepts
                    ):
                        raise ValueError(
                            f"SEC 核心事实期间非法: {concept} {fact['accn']} "
                            f"{start}..{end}"
                        )
                    identity = [
                        chunk.subject,
                        taxonomy,
                        concept,
                        unit,
                        start,
                        end,
                        fact["accn"],
                        value,
                    ]
                    key = stable_id(identity)
                    row = {
                        "fact_id": key,
                        "cik": chunk.subject,
                        "taxonomy": taxonomy,
                        "concept": concept,
                        "unit": unit,
                        "period_start": start,
                        "period_end": end,
                        "instant_or_duration": "duration" if start else "instant",
                        "accession_number": fact["accn"],
                        "value": value,
                        "dimensions": None,
                        "context_ref": None,
                        "context_status": "companyfacts_context_unavailable",
                        "filing_date": filing["filing_date"],
                        "accepted_at": filing["accepted_at"],
                        "available_at": filing["available_at"],
                        "form": filing["form"],
                        "is_amendment": filing["is_amendment"],
                        "fiscal_year": fact.get("fy"),
                        "fiscal_period": fact.get("fp"),
                        "frame": fact.get("frame"),
                        "source_url": next(
                            d["source_url"]
                            for d in payload["documents"]
                            if d["accession_number"] == fact["accn"] and d["is_primary"]
                        ),
                        "retrieved_at": payload["retrieved_at"],
                    }
                    if key not in rows:
                        rows[key] = row
    frame = pd.DataFrame(rows.values(), columns=FACT_COLUMNS)
    return frame.sort_values(
        ["accession_number", "taxonomy", "concept", "period_end", "fact_id"]
    ).reset_index(drop=True)


def clean_metrics(
    facts: pd.DataFrame, payload: dict[str, Any], query: SecFinancialQuery
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """按版本化概念优先级映射指标，保留期间口径、冲突和明确缺失原因。"""
    rows, missing = [], []
    for filing in filing_records(payload, query):
        if filing["form"].startswith("8-K"):
            continue
        table = facts.loc[
            facts["accession_number"].eq(filing["accession_number"])
            & facts["taxonomy"].eq("us-gaap")
        ]
        for metric, concepts in METRICS.items():
            selected = table.loc[table["concept"].isin(concepts)].copy()
            expected_unit = "USD/shares" if metric.startswith("eps_") else "USD"
            selected = selected.loc[selected["unit"].eq(expected_unit)]
            if selected.empty:
                missing.append(
                    {
                        "cik": payload["cik"],
                        "accession_number": filing["accession_number"],
                        "metric": metric,
                        "reason": "standard_concept_or_required_unit_absent",
                        "mapping_version": query.mapping_version,
                    }
                )
                continue
            selected["priority"] = selected["concept"].map(
                {concept: i for i, concept in enumerate(concepts)}
            )
            for (start, end, unit), group in selected.groupby(
                ["period_start", "period_end", "unit"], dropna=False
            ):
                group = group.loc[group["priority"].eq(group["priority"].min())]
                values = {Decimal(value) for value in group["value"]}
                value = str(next(iter(values))) if len(values) == 1 else None
                start = None if pd.isna(start) else start
                days = (
                    (pd.Timestamp(end) - pd.Timestamp(start)).days + 1 if start else 0
                )
                basis = (
                    "instant"
                    if not start
                    else "quarter"
                    if 70 <= days <= 105
                    else "annual"
                    if 350 <= days <= 385
                    else "year_to_date"
                    if 150 <= days <= 300
                    else "other_duration"
                )
                rows.append(
                    {
                        "metric_id": stable_id(
                            [
                                payload["cik"],
                                filing["accession_number"],
                                metric,
                                start,
                                end,
                                unit,
                            ]
                        ),
                        "cik": payload["cik"],
                        "metric": metric,
                        "value": value,
                        "currency": "USD",
                        "unit": unit,
                        "period_start": start,
                        "period_end": end,
                        "period_basis": basis,
                        "accession_number": filing["accession_number"],
                        "filing_version": filing["accession_number"],
                        "form": filing["form"],
                        "available_at": filing["available_at"],
                        "accepted_at": filing["accepted_at"],
                        "mapping_version": query.mapping_version,
                        "raw_fact_ids": json.dumps(sorted(group["fact_id"].tolist())),
                        "derivation": "reported",
                        "status": "valid"
                        if value is not None
                        else "conflicting_source_values",
                        "preliminary": False,
                        "source_url": group.iloc[0]["source_url"],
                    }
                )
    columns = [
        "metric_id",
        "cik",
        "metric",
        "value",
        "currency",
        "unit",
        "period_start",
        "period_end",
        "period_basis",
        "accession_number",
        "filing_version",
        "form",
        "available_at",
        "accepted_at",
        "mapping_version",
        "raw_fact_ids",
        "derivation",
        "status",
        "preliminary",
        "source_url",
    ]
    return pd.DataFrame(rows, columns=columns), pd.DataFrame(
        missing,
        columns=["cik", "accession_number", "metric", "reason", "mapping_version"],
    )


def build_tables(
    root: Path, request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> dict[str, pd.DataFrame]:
    """由原始输入确定性生成多表，全部工件共用一次发布清单。"""
    from .sec_documents import parse_documents

    query = request.query
    if not isinstance(query, SecFinancialQuery):
        raise TypeError("SEC 多表要求财务查询")
    facts = normalize_financial(request, chunk, payload)
    metrics, missing = clean_metrics(facts, payload, query)
    inline, texts = parse_documents(root, payload, query.parser_version)
    relations = pd.DataFrame(
        [
            item.model_dump(mode="json")
            for item in query.issuers
            if item.cik == chunk.subject
        ]
    )
    return {
        "filings": pd.DataFrame(
            filing_records(payload, query),
            columns=[
                "cik",
                "accession_number",
                "form",
                "report_period",
                "filing_date",
                "accepted_at",
                "available_at",
                "primary_document",
                "is_amendment",
                "items",
                "time_precision",
            ],
        ),
        "documents": pd.DataFrame(
            payload["documents"],
            columns=[
                "document_name",
                "document_type",
                "path",
                "source_url",
                "sha256",
                "bytes",
                "media_type",
                "retrieved_at",
                "cik",
                "accession_number",
                "is_primary",
                "preliminary",
            ],
        ),
        "metrics": metrics,
        "missing_metrics": missing,
        "inline_facts": inline,
        "texts": texts,
        "issuer_relations": relations,
    }


def materialize_tables(
    root: Path, request: IngestRequest, chunk: RequestChunk, payload: dict[str, Any]
) -> list[dict[str, str]]:
    """落盘 SEC 额外表并登记所有来源原文的哈希。"""
    from qrs.io import sha256_file

    paths = []
    for name, frame in build_tables(root, request, chunk, payload).items():
        target = root / "chunks" / f"{chunk.key}.{name}.parquet"
        frame.to_parquet(target, index=False, compression="zstd")
        paths.append(
            {"path": str(target.relative_to(root)), "sha256": sha256_file(target)}
        )
    paths.extend(
        {"path": entry["path"], "sha256": entry["sha256"]}
        for entry in payload["artifact_files"]
    )
    return paths


def audit_tables(
    root: Path,
    request: IngestRequest,
    chunk: RequestChunk,
    payload: dict[str, Any],
    files: list[dict[str, Any]],
) -> dict[str, Any]:
    """从原文重算全部表并对照核心财务数值，隔离来源冲突。"""
    artifacts = {entry["path"]: entry for entry in payload["artifact_files"]}
    prefix = f"sec/{chunk.subject}"
    if (
        load_api(root, artifacts[f"{prefix}/submissions.json"])
        != payload["submissions"]
    ):
        raise ValueError("SEC 保存目录与原始响应不一致")
    if (
        load_api(root, artifacts[f"{prefix}/companyfacts.json"])
        != payload["companyfacts"]
    ):
        raise ValueError("SEC 公司事实与原始响应不一致")
    expected_history = {
        item["name"]
        for item in payload["submissions"]["filings"]["files"]
        if item["filingFrom"] < str(chunk.end_exclusive)
        and item["filingTo"] >= str(chunk.start)
    }
    if expected_history != {item["name"] for item in payload["history"]}:
        raise ValueError("SEC 目标范围历史分片未完整遍历")
    for item in payload["history"]:
        if load_api(root, artifacts[f"{prefix}/{item['name']}"]) != item["data"]:
            raise ValueError("SEC 历史分片与原始响应不一致")
    for filing in filing_records(payload, request.query):
        index = root / prefix / filing["accession_number"] / "index.html"
        chosen, _ = _document_selection(index.read_bytes(), filing)
        actual = [
            {key: item[key] for key in ("document_name", "document_type")}
            for item in payload["documents"]
            if item["accession_number"] == filing["accession_number"]
        ]
        if chosen != actual:
            raise ValueError("SEC 申报主文档或所选附件清单不完整")
    expected = build_tables(root, request, chunk, payload)
    allowed = {f"chunks/{chunk.key}.json.gz", f"chunks/{chunk.key}.parquet"}
    allowed.update(f"chunks/{chunk.key}.{name}.parquet" for name in expected)
    allowed.update(entry["path"] for entry in payload["artifact_files"])
    if allowed != {item["path"] for item in files}:
        raise ValueError("SEC 多工件完成清单不完整")
    for name, frame in expected.items():
        pd.testing.assert_frame_equal(
            frame, pd.read_parquet(root / "chunks" / f"{chunk.key}.{name}.parquet")
        )
    facts = normalize_financial(request, chunk, payload)
    inline = expected["inline_facts"]
    lookup = {}
    for row in inline.loc[
        inline["status"].eq("valid") & inline["dimensions"].eq("{}")
    ].to_dict("records"):
        key = (
            row["accession_number"],
            row["taxonomy"],
            row["concept"],
            row["period_start"],
            row["period_end"],
            row["unit"],
        )
        lookup.setdefault(key, set()).add(Decimal(row["value"]))
    core = facts.loc[
        facts["concept"].isin(
            {concept for concepts in METRICS.values() for concept in concepts}
        )
    ]
    matched, unmatched = [], []
    for row in core.to_dict("records"):
        key = (
            row["accession_number"],
            row["taxonomy"],
            row["concept"],
            row["period_start"],
            row["period_end"],
            row["unit"],
        )
        if Decimal(row["value"]) in lookup.get(key, set()):
            matched.append(row["fact_id"])
        else:
            unmatched.append(row["fact_id"])
    required_forms = expected["filings"]["form"].str.startswith(("10-K", "10-Q"))
    empty_p0 = []
    for accession in expected["filings"].loc[required_forms, "accession_number"]:
        if not facts["accession_number"].eq(accession).any():
            empty_p0.append(accession)
    conflicts = (
        expected["metrics"]
        .loc[expected["metrics"]["status"].ne("valid"), "metric_id"]
        .tolist()
    )
    return {
        "cik": chunk.subject,
        "filings": len(expected["filings"]),
        "documents": len(expected["documents"]),
        "metrics": len(expected["metrics"]),
        "texts": len(expected["texts"]),
        "inline_facts": len(inline),
        "core_facts_checked": len(core),
        "core_facts_matched": len(matched),
        "unmatched_core_fact_ids": unmatched,
        "conflicting_metric_ids": conflicts,
        "empty_p0_filings": empty_p0,
        "unknown_inline_transforms": inline.loc[
            ~inline["status"].isin(["valid", "nil"]), "status"
        ]
        .value_counts()
        .to_dict(),
        "missing_metrics": expected["missing_metrics"]
        .groupby("metric")
        .size()
        .to_dict(),
        "excluded_documents": payload["excluded_documents"],
        "history_files": [row["name"] for row in payload["history"]],
        "future_period_noncore_fact_ids": facts.loc[
            facts["period_end"].gt(facts["filing_date"]), "fact_id"
        ].tolist(),
    }
