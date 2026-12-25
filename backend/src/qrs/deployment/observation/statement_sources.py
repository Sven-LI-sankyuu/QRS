"""登记账户报表原件引用，供既有部署观察和报告复用同一条财务解析路径。

来源清单只保存摘要与接收身份；解析结果是有界内存缓存，可随时重建。
发布前合并验账，观察进程仍是部署历史的唯一写者。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from qrs.brokers.adapters.ibkr.flex_account import (
    activity_return_periods,
    adapt_activity,
    cash_flow_evidence,
    statement_executions,
)
from qrs.brokers.adapters.ibkr.statements import (
    AccountActivity,
    combine_activities,
    parse_activity,
)
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.io import FileIdentity, file_identity, read_json, sha256_file
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock

PROJECTION_SCHEMA = 1


def _root(settings: Settings, instance: Deployment) -> Path:
    """复用既有按环境和账户隔离的报表归档。"""
    return (
        settings.storage_root
        / "trading_statements"
        / instance.environment
        / instance.account_digest
    )


@lru_cache(maxsize=128)
def _parse_cached(
    path: Path, digest: str, stamp: FileIdentity, account: str
) -> AccountActivity:
    """按原件摘要和文件身份缓存不可变记录；改写文件会触发重新核验。"""
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("已登记报表原件发生改写")
    if file_identity(path) != stamp:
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
            file_identity(path),
            instance.account_digest,
        )
        if (activity.environment, activity.currency) != (
            instance.environment,
            instance.currency,
        ):
            raise ValueError("报表环境或基础币种与部署不符")
        activities.append(activity)
    return _combined_activity(tuple(activities))


@lru_cache(maxsize=16)
def _combined_activity(activities: tuple[AccountActivity, ...]) -> AccountActivity:
    """不可变报表集合只合并验账一次；各次读取仍先核对全部来源原件。"""
    return combine_activities(activities)


def _stage_execution_source(settings, instance, path, digest):
    """同账户原件先登记待核范围，绩效合并失败也不能隐藏可信反证。"""
    import sqlite3
    from contextlib import closing
    from datetime import UTC
    from zoneinfo import ZoneInfo

    from qrs.brokers.accounts import evidence
    from qrs.brokers.adapters.ibkr.execution_evidence import inspect_report

    from .broker_observation import account_database

    database = account_database(settings, instance)
    if not database.is_file():
        return
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as db:
        if not evidence.exists(db):
            return
        zones = db.execute(
            "SELECT DISTINCT zone FROM ibkr_execution_reports"
        ).fetchall()
        if len(zones) != 1:
            return
        signature, parts = inspect_report(
            path, digest, instance.account_digest, ZoneInfo(zones[0][0])
        )
        now = datetime.now(UTC)
        with db:
            db.execute("BEGIN IMMEDIATE")
            for start, end, _ in parts:
                if not db.execute(
                    "SELECT 1 FROM execution_checks WHERE document=? AND lo=? AND "
                    "stamp=?",
                    (digest, evidence.instant(start), signature),
                ).fetchone():
                    evidence.record(
                        db,
                        digest,
                        start,
                        end,
                        "pending",
                        "新报表待核",
                        now,
                        instance.account_digest,
                        path=path,
                        signature=signature,
                    )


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
        if receipt["account_digest"] != instance.account_digest:
            raise ValueError("原件账户不一致")
        _stage_execution_source(settings, instance, path, source["sha256"])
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


def performance_facts(settings, instance, sources):
    """将已经按取得时间筛选的账户原件一次转换为标准收益区间与成交。"""
    if not sources:
        return (), ()
    activity = load_activity(settings, instance, sources)
    periods, executions = _performance_facts(
        activity,
        tuple((row["sha256"], row["received_at"]) for row in sources),
        instance.calendar,
    )
    return list(periods), list(executions)


@lru_cache(maxsize=16)
def _performance_facts(activity, sources, calendar):
    """仅缓存已验证不可变原件导出的事实，取得时间与日历独立参与身份。"""
    references = [{"sha256": sha, "received_at": at} for sha, at in sources]
    return tuple(activity_return_periods(activity, references, calendar)), tuple(
        statement_executions(activity)
    )


def period_cash_evidence(settings, instance, sources, end):
    """返回来源可核验的外部资金期间、截止和缺口。"""
    if not sources:
        return None
    return cash_flow_evidence(
        load_activity(settings, instance, sources),
        instance.baseline_at,
        end,
        instance.timezone,
    )


def execution_events(instance, events):
    """对已存的原生事件应用当前账户的来源转换，其余标准事件直接通过。"""
    if instance.metadata.get("broker_kind") == "ibkr":
        from qrs.brokers.adapters.ibkr.flex_account import normalized_execution_event

        return [normalized_execution_event(event) for event in events]
    return events


def expected_report_date(instance, now):
    """给只读报表部署提供来源的应到日，其他来源按自身行情日历核对。"""
    if (
        instance.metadata.get("observation_source") == "statement"
        and instance.metadata.get("broker_kind") == "ibkr"
    ):
        from qrs.brokers.adapters.ibkr.ibkr_statements import target_date

        return target_date(now)
    return None
