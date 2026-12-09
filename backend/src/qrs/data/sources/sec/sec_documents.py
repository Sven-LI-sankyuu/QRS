"""解析 SEC 原文中的财务上下文、精确数值和可定位文本表格。

解析保留原始位置、维度、单位和未知数字转换；公司事实与内嵌事实独立保存，
通过逐值对照验证标准核心指标，错误与未支持转换进入审计报告。
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pandas as pd
from lxml import etree, html

from .sec import stable_id

INLINE_COLUMNS = [
    "cik",
    "accession_number",
    "document_name",
    "taxonomy",
    "concept",
    "context_ref",
    "period_start",
    "period_end",
    "dimensions",
    "unit",
    "value",
    "decimals",
    "source_locator",
    "status",
    "original_text",
]
TEXT_COLUMNS = [
    "cik",
    "accession_number",
    "document_name",
    "section",
    "kind",
    "source_locator",
    "content",
    "content_sha256",
    "parser_version",
    "preliminary",
]


def _local(tag: str) -> str:
    """读取 HTML 或命名空间标签的本地名字。"""
    return tag.rsplit("}", 1)[-1].split(":")[-1].lower()


def _child_text(node: Any, name: str) -> str | None:
    """按本地名字读取上下文子字段，不补造缺失字段。"""
    matches = [
        child
        for child in node.iter()
        if isinstance(child.tag, str) and _local(child.tag) == name
    ]
    return "".join(matches[0].itertext()).strip() if len(matches) == 1 else None


def resources(document: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """提取原文上下文和单位，供同一内嵌报告文档集共享。"""
    contexts, units = {}, {}
    for node in document.iter():
        if not isinstance(node.tag, str):
            continue
        name = _local(node.tag)
        if name == "context":
            dimensions = {
                child.get("dimension"): "".join(child.itertext()).strip()
                for child in node.iter()
                if isinstance(child.tag, str)
                and _local(child.tag) in {"explicitmember", "typedmember"}
            }
            contexts[node.get("id")] = {
                "period_start": _child_text(node, "startdate"),
                "period_end": _child_text(node, "instant")
                or _child_text(node, "enddate"),
                "dimensions": json.dumps(dimensions, sort_keys=True),
            }
        elif name == "unit":
            measures = [
                "".join(child.itertext()).strip().split(":")[-1]
                for child in node.iter()
                if isinstance(child.tag, str) and _local(child.tag) == "measure"
            ]
            units[node.get("id")] = "/".join(measures)
    return contexts, units


def parse_document(
    root: Path,
    entry: dict[str, Any],
    parser_version: str,
    shared_resources: tuple[dict[str, Any], dict[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """解析单份 HTML 或文本并保存原文定位，未知数字转换保持明确失败状态。"""
    content = (root / entry["path"]).read_bytes()
    is_xml = entry["document_name"].endswith(".xml")
    document = (
        etree.fromstring(
            content, etree.XMLParser(resolve_entities=False, no_network=True)
        )
        if is_xml
        else html.fromstring(content)
    )
    tree = document.getroottree()
    own_contexts, own_units = resources(document)
    shared_contexts, shared_units = shared_resources or ({}, {})
    contexts, units = {**shared_contexts, **own_contexts}, {**shared_units, **own_units}
    facts, texts = [], []
    section = "document"
    for node in document.iter():
        if not isinstance(node.tag, str):
            continue
        name = _local(node.tag)
        context_ref = node.get("contextref") or node.get("contextRef")
        if name == "nonfraction" or (is_xml and context_ref and node.get("unitRef")):
            context = contexts.get(context_ref)
            if context is None or not context["period_end"]:
                raise ValueError(f"SEC 内嵌事实缺少有效上下文: {entry['path']}")
            raw = "".join(node.itertext()).strip()
            format_name = (node.get("format") or "").split(":")[-1].lower()
            text = re.sub(r"[\s,\u00a0$]", "", raw)
            value, status = None, "valid"
            try:
                if node.get("xsi:nil") == "true":
                    status = "nil"
                elif format_name not in {
                    "",
                    "num-dot-decimal",
                    "numdotdecimal",
                    "numcommadot",
                    "num-dash",
                    "zerodash",
                    "fixed-zero",
                }:
                    status = f"unsupported_transformation:{format_name}"
                else:
                    if text in {"-", "—", "–"} and format_name in {
                        "num-dash",
                        "zerodash",
                        "fixed-zero",
                    }:
                        text = "0"
                    number = Decimal(text.strip("()")) * (
                        Decimal(10) ** int(node.get("scale", "0"))
                    )
                    if node.get("sign") == "-" or text.startswith("("):
                        number = -number
                    if not number.is_finite():
                        raise InvalidOperation
                    value = str(number)
            except (InvalidOperation, ValueError):
                status = "unrecognized_numeric_text"
            tag = (
                f"{node.prefix}:{node.tag.rsplit('}', 1)[-1]}"
                if is_xml
                else node.get("name", "")
            )
            taxonomy, separator, concept = tag.partition(":")
            if not separator:
                raise ValueError("SEC 内嵌事实缺少分类标签")
            facts.append(
                {
                    "cik": entry["cik"],
                    "accession_number": entry["accession_number"],
                    "document_name": entry["document_name"],
                    "taxonomy": taxonomy,
                    "concept": concept,
                    "context_ref": context_ref,
                    **context,
                    "unit": units.get(node.get("unitref") or node.get("unitRef")),
                    "value": value,
                    "decimals": node.get("decimals"),
                    "source_locator": tree.getpath(node),
                    "status": status,
                    "original_text": raw,
                }
            )
        if is_xml:
            continue
        if name in {"h1", "h2", "h3"}:
            section = " ".join(node.text_content().split())[:300] or section
        if name not in {"p", "table"} and not (name == "div" and not len(node)):
            continue
        if name != "table" and any(
            _local(parent.tag) == "table"
            for parent in node.iterancestors()
            if isinstance(parent.tag, str)
        ):
            continue
        text = " ".join(node.text_content().split())
        if not text:
            continue
        texts.append(
            {
                "cik": entry["cik"],
                "accession_number": entry["accession_number"],
                "document_name": entry["document_name"],
                "section": section,
                "kind": "table" if name == "table" else "paragraph",
                "source_locator": tree.getpath(node),
                "content": text,
                "content_sha256": stable_id(text),
                "parser_version": parser_version,
                "preliminary": entry["preliminary"],
            }
        )
    if not texts and not is_xml:
        text = " ".join(document.text_content().split())
        if not text:
            raise ValueError(f"SEC 文档没有可解析文本: {entry['path']}")
        texts.append(
            {
                "cik": entry["cik"],
                "accession_number": entry["accession_number"],
                "document_name": entry["document_name"],
                "section": "document",
                "kind": "paragraph",
                "source_locator": "/",
                "content": text,
                "content_sha256": stable_id(text),
                "parser_version": parser_version,
                "preliminary": entry["preliminary"],
            }
        )
    return facts, texts


def parse_documents(
    root: Path, payload: dict[str, Any], version: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """逐份原文解析，返回原始内嵌事实与可追溯文本表。"""
    facts, texts = [], []
    shared = {}
    for entry in payload["documents"]:
        if entry["document_name"].endswith(".xml"):
            document = etree.fromstring(
                (root / entry["path"]).read_bytes(),
                etree.XMLParser(resolve_entities=False, no_network=True),
            )
            shared[entry["accession_number"]] = resources(document)
    for entry in payload["documents"]:
        numbers, paragraphs = parse_document(
            root, entry, version, shared.get(entry["accession_number"])
        )
        facts.extend(numbers)
        texts.extend(paragraphs)
    return pd.DataFrame(facts, columns=INLINE_COLUMNS), pd.DataFrame(
        texts, columns=TEXT_COLUMNS
    )
