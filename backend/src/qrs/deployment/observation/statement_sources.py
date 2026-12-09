"""登记账户报表原件引用，供既有部署观察和报告复用同一条财务解析路径。

来源清单只保存摘要与接收身份；解析结果是有界内存缓存，可随时重建。
发布前合并验账，观察进程仍是部署历史的唯一写者。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from qrs.brokers.adapters.ibkr.flex_account import adapt_activity
from qrs.brokers.adapters.ibkr.statements import (
    AccountActivity,
    combine_activities,
    parse_activity,
)
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.io import read_json, sha256_file
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock

PROJECTION_SCHEMA = 1


def cash_flow_evidence(
    activity: AccountActivity, start: datetime, end: datetime, timezone: str
) -> dict[str, Any]:
    """以完整官方期间及逐笔现金活动证明无外部资金流，净额为零不能替代逐笔核验。"""
    if start.tzinfo is None or end.tzinfo is None or end < start:
        raise ValueError("资金流核验期间必须有效且带时区")
    first = start.astimezone(ZoneInfo(timezone)).date()
    last = end.astimezone(ZoneInfo(timezone)).date()
    cursor = first
    result = dict(
        verified=False,
        source="ibkr_flex",
        reason="官方报表未完整覆盖观察期",
        start=first.isoformat(),
        end=last.isoformat(),
        source_sha256=activity.raw_sha256,
        official_through=max(
            (period.end.isoformat() for period in activity.periods), default=None
        ),
        verified_through=None,
    )
    unclassified_transfers = {
        "accountTransfers",
        "internalTransfers",
        "linkingAdjustments",
        "paxosTransfers",
        "excessFundSweep",
        "debitCardActivity",
        "billPay",
    }
    for period in sorted(activity.periods, key=lambda item: item.start):
        if period.end < first or period.start > last:
            continue
        if period.start > cursor:
            return result
        if period.movements is None:
            return {**result, "reason": "官方报表缺少 CashTransactions 现金活动分区"}
        if any(
            row.kind == "Deposits/Withdrawals"
            and row.amount != 0
            and first <= row.day <= last
            for row in period.movements
        ):
            return {**result, "reason": "观察期存在官方确认的外部入出金"}
        if any(
            field in unclassified_transfers and amount != 0
            for balance in period.cash
            for field, amount in balance.changes
        ):
            return {**result, "reason": "官方现金汇总含尚未定位期间的转账项目"}
        cursor = max(cursor, period.end + timedelta(days=1))
        result["verified_through"] = min(period.end, last).isoformat()
    return (
        {
            **result,
            "verified": True,
            "reason": "官方报表完整覆盖，逐笔确认无外部资金进出",
        }
        if cursor > last
        else result
    )


def _root(settings: Settings, instance: Deployment) -> Path:
    """复用既有按环境和账户隔离的报表归档。"""
    return (
        settings.storage_root
        / "trading_statements"
        / instance.environment
        / instance.account_digest
    )


@lru_cache(maxsize=16)
def _parse_cached(
    path: Path, digest: str, stamp: tuple[int, int], account: str
) -> AccountActivity:
    """按原件摘要和文件身份缓存不可变记录；改写文件会触发重新核验。"""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("已登记报表原件发生改写")
    if (path.stat().st_mtime_ns, path.stat().st_size) != stamp:
        raise ValueError("报表原件正在改变")
    return parse_activity(raw, account)


def selected_sources(settings: Settings, instance: Deployment) -> list[dict[str, str]]:
    """读取显式登记的摘要引用，不扫描或自动接纳下载目录中的其他报表。"""
    values = []
    for path in sorted((_root(settings, instance) / "sources").glob("*.json")):
        value = read_json(path)
        if set(value) != {"sha256", "received_at"} or value["sha256"] != path.stem:
            raise ValueError("报表来源引用损坏")
        values.append(value)
    return sorted(values, key=lambda value: (value["received_at"], value["sha256"]))


def load_activity(
    settings: Settings, instance: Deployment, sources: list[dict[str, str]]
) -> AccountActivity:
    """校验固定来源集合及原件清单，合并全部日期并拒绝历史修订冲突。"""
    activities = []
    for source in sources:
        if not re.fullmatch(r"[0-9a-f]{64}", source["sha256"]):
            raise ValueError("报表原件摘要格式无效")
        path = _root(settings, instance) / "reports" / source["sha256"] / "report.xml"
        receipt = read_json(path.parent / "manifest.json")
        if (
            receipt["sha256"] != source["sha256"]
            or receipt["received_at"] != source["received_at"]
            or receipt["account_digest"] != instance.account_digest
        ):
            raise ValueError("报表来源与原始接收清单不符")
        activity = _parse_cached(
            path,
            source["sha256"],
            (path.stat().st_mtime_ns, path.stat().st_size),
            instance.account_digest,
        )
        if (activity.environment, activity.currency) != (
            instance.environment,
            instance.currency,
        ):
            raise ValueError("报表环境或基础币种与部署不符")
        activities.append(activity)
    return combine_activities(tuple(activities))


def publish_statement_source(
    settings: Settings, deployment_id: str, xml_file: Path
) -> dict[str, Any]:
    """先验账再原子登记原件引用，不写部署历史、运行账本或订单权限。"""
    instance = Deployments(settings).get(deployment_id)
    root = _root(settings, instance)
    path = xml_file.resolve()
    if (
        not path.is_relative_to((root / "reports").resolve())
        or path.name != "report.xml"
    ):
        raise ValueError("报表必须位于所属账户的内容寻址归档")
    receipt = read_json(path.parent / "manifest.json")
    if sha256_file(path) != receipt["sha256"] or path.parent.name != receipt["sha256"]:
        raise ValueError("报表原件摘要或路径不符")
    source = {key: receipt[key] for key in ("sha256", "received_at")}
    target = root / "sources" / (source["sha256"] + ".json")
    with exclusive_lock(root / "history-sources.lock", wait=True):
        sources = selected_sources(settings, instance)
        parsed = load_activity(
            settings, instance, sources if source in sources else [*sources, source]
        )
        if target.exists():
            if read_json(target) != source:
                raise ValueError("同一原件接收身份改变")
            return dict(
                status="reused",
                deployment_id=deployment_id,
                source_sha256=source["sha256"],
            )
        atomic_json(target, source)
    return dict(
        status="source_published",
        deployment_id=deployment_id,
        source_sha256=source["sha256"],
        reporting_days=len(parsed.periods),
        orders_enabled=False,
    )


def observe_statement_sources(
    settings: Settings, instance: Deployment, state: dict[str, Any]
) -> dict[str, Any]:
    """在现有观察锁内处理来源变化，保留真实接收时刻及同代来源引用。"""
    sources = selected_sources(settings, instance)
    previous = state.get("statement_sources", {})
    if not sources and not previous:
        return dict(changed=False, rows=[], digests=[], sources=[])
    old = previous.get("sources", [])
    if any(source not in sources for source in old):
        raise ValueError("已接入的报表来源被删除或改写")
    parsed = load_activity(settings, instance, sources)
    if sources == old and previous.get("projection_schema") == PROJECTION_SCHEMA:
        return dict(
            changed=False, rows=[], digests=previous["digests"], sources=sources
        )
    received = {source["sha256"]: source["received_at"] for source in sources}
    rows = []
    for snapshot in adapt_activity(parsed, instance.calendar)["snapshots"]:
        if datetime.fromisoformat(snapshot["at"]) < instance.baseline_at:
            continue
        fact = dict(
            snapshot,
            kind="snapshot",
            source_sequence=0,
            recorded_at=received[snapshot["statement_sha256"]],
        )
        digest = hashlib.sha256(json.dumps(fact, sort_keys=True).encode()).hexdigest()
        fact.update(source_digest=digest, event_id="statement:" + digest)
        rows.append(fact)
    digests = [row["source_digest"] for row in rows]
    state["statement_sources"] = dict(
        sources=sources, digests=digests, projection_schema=PROJECTION_SCHEMA
    )
    return dict(changed=True, rows=rows, digests=digests, sources=sources)
