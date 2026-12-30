"""网页和命令行共用本地资产状态，只读索引、冻结清单与获准范围的键列。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Literal

from pydantic import BaseModel

from qrs.config import Settings
from qrs.data.assets.access import manifest_view, visible_symbols
from qrs.data.assets.feed_evidence import feed_manifest, read_operation, read_projection
from qrs.data.assets.feeds import pipeline_feed_id, workspace_feeds
from qrs.data.assets.index import ReadonlyDataIndex
from qrs.data.pipelines.ops_store import ACTIVE_RUN
from qrs.data.universe.service import list_universes

from .access import AccessGuide, access_guide
from .data_feeds import DataFeedQuery
from .data_operations import DataOperationsQuery, maintenance_issues


class PublicDataStatus(BaseModel):
    """公网只返回公开目录，且不读取工作区。"""

    access: AccessGuide


class Source(BaseModel):
    """未发布源也有身份和口径，但没有版本和覆盖。"""

    feed_id: str
    name: str
    provider: str
    market: str
    data_kind: str
    frequency: str
    price_adjustment: str
    update_failed: bool


class Available(Source):
    """已发布源当前版本，或精确查到的某个历史版本。"""

    revision: str
    reference: str
    start: date
    end_exclusive: date
    subject_count: int
    updated_at: str
    status: Literal[
        "research_ready", "display_only", "restricted", "needs_audit", "conflict"
    ]


class SymbolMatch(Available):
    """日期为标的自身的实际首末日边界，期间仍可能存在缺口。"""

    symbol: str


class Issue(BaseModel):
    """仅输出问题身份和处置建议，不回显供应商异常正文。"""

    feed_id: str
    code: str
    action: str


class UniverseVersion(BaseModel):
    """动态历史标的池引用，不包含本机目录和原始来源。"""

    universe_id: str
    revision: str
    symbol_count: int


class DataStatus(PublicDataStatus):
    """本机只读投影，未指定标的时不加载历史清单。"""

    available: list[Available]
    unpublished: list[Source]
    symbol_matches: list[SymbolMatch] | None = None
    issues: list[Issue]
    universes: list[UniverseVersion]


_CONFLICT = "HISTORICAL_REVISION_CONFLICT"
_ACTIONS = {
    _CONFLICT: "核对冲突样本和历史版本，确认修订口径后重新合并",
    "SCHEDULER_HEARTBEAT_STALE": "检查数据调度服务状态与最近心跳",
    "FEED_LAGGING": "核对目标交易日与逐标的水位，补齐缺失区间",
    "FEED_NEVER_PUBLISHED": "检查首次采集和发布记录",
    "MANIFEST_INVALID": "检查版本清单与登记摘要，修复前暂停使用",
    "AUDIT_REQUIRED": "核对版本审计与研究资格",
    "AUTH_ERROR": "核对数据源准入配置与订阅权限",
    "ACQUISITION_INCOMPLETE": "按当前分片进度继续采集",
    "LEGACY_SCOPE_REQUIRED": (
        "核对旧数据在本工作区的使用记录和许可，只恢复已获准的用途"
    ),
    "FEED_READ_RESTRICTED": "核对当前工作区的读取许可与授权范围，保留原版本",
}


def _failed_updates(feeds: DataFeedQuery) -> set[str]:
    """按标准源汇合定时与手工尝试，较旧的失败只留在待处理列表。"""
    latest = {}
    for key, run in feeds._attempts().items():
        if key.startswith("feed:"):
            feed = key[5:]
        elif run["pipeline_id"]:
            feed = pipeline_feed_id(run["pipeline_id"], run["source_id"])
        else:
            continue
        if feed not in latest or run["started_at"] > latest[feed]["started_at"]:
            latest[feed] = run
    return {feed for feed, run in latest.items() if run["state"] == "failed"}


def _issues(operations: DataOperationsQuery, versions) -> set[tuple[str, str]]:
    """按源和原因合并未解除的失败，同范围成功后账本会将旧失败标为 superseded。"""
    result = set()
    store = operations.store
    if not store.path.is_file():
        return result
    from .market_watch import indexed_sessions

    definitions = store.pipelines()
    if definitions:
        clock = datetime.now(UTC)
        current = {v["feed_id"]: v for v in reversed(versions)}
        sessions = {}
        for pipeline in definitions:
            if not pipeline["enabled"] or pipeline["kind"] != "market_watch":
                continue
            key = pipeline["pipeline_id"]
            feed = pipeline_feed_id(key, pipeline["source_id"])
            row = current.get(feed)
            if not row or row["audit_state"] != "passed":
                continue
            try:
                manifest = manifest_view(operations.settings, feed_manifest(row))
                sessions[key] = indexed_sessions(
                    operations.settings, pipeline, row, manifest, clock
                )
            except (ValueError, KeyError, TypeError, OSError):
                result.add((feed, "MANIFEST_INVALID"))
        view = operations.pipelines(
            sessions=sessions,
            now=clock,
            versions=[v for v in current.values() if v["audit_state"] == "passed"],
        )
        result.update(
            (feed, code)
            for feed, code in maintenance_issues(view)
            if code != "FEED_NEVER_PUBLISHED" or feed not in current
        )
    return result | _failure_issues(store)


def _failure_issues(store) -> set[tuple[str, str]]:
    """读取仍未解除的来源故障，不查询行情。"""
    result = set()
    if not store.path.is_file():
        return result
    with store.connect(readonly=True) as db:
        from qrs.data.assets.access import install_run_visibility

        visible = install_run_visibility(db, store.settings)
        failures = db.execute(f"""
            SELECT DISTINCT pipeline_id, source_id, dataset_key, error_code,
                json_extract(metadata_json,'$.feed_id') feed_id
            FROM data_runs WHERE pipeline_id IS NULL AND state='failed'
                AND {ACTIVE_RUN} AND {visible}
        """).fetchall()
    for row in failures:
        feed = row["feed_id"]
        if not feed and row["dataset_key"].startswith("feed:"):
            feed = row["dataset_key"][5:]
        result.add(
            (feed or row["source_id"], row["error_code"] or "ACQUISITION_FAILED")
        )
    return result


def _source(identity, name, contract, failed):
    """按冻结市场日历和主题表达市场范围，避免从代码前缀推断。"""
    calendar = contract["calendar"]
    return Source(
        feed_id=identity,
        update_failed=failed,
        name=name,
        provider=contract["provider"],
        market=contract["topic"] if calendar in ("24/7", "per_record") else calendar,
        data_kind=contract["data_kind"],
        frequency=contract["frequency"],
        price_adjustment=contract["price_adjustment"],
    )


def _version(row, name, issues, current, symbol, failed, settings, *, coverage=False):
    """核验冻结口径、版本资格和标的覆盖，当前失败不改变历史版本资格。"""
    identity = row["feed_id"]
    from qrs.data.assets.access import access_rule

    header_only = coverage and access_rule(settings, identity).symbols is None
    manifest = feed_manifest(row, coverage=header_only)
    for key in (
        "feed_id",
        "revision",
        "start",
        "end_exclusive",
        "eligibility",
        "audit_state",
        "subject_count",
        "row_count",
        "created_at",
    ):
        if row[key] != manifest[key]:
            raise ValueError("标准源清单与登记字段不一致")
    contract = manifest["contract"]
    if contract["feed_id"] != identity:
        raise ValueError("标准源清单与登记字段不一致")
    view = manifest_view(settings, manifest)
    row = {
        **row,
        **{
            key: view[key]
            for key in ("start", "end_exclusive", "subject_count", "eligibility")
        },
    }
    lagging = any(
        v["status"] == "deferred" for v in view.get("symbol_freshness", {}).values()
    )
    ranges = [
        p["symbol_ranges"][symbol]
        for p in ([] if symbol is None else manifest["partitions"])
        if p["rows"] and symbol in p["symbol_ranges"]
    ]
    bounds = None
    if ranges and symbol in visible_symbols(settings, identity, manifest):
        bounds = (
            min(r["first"] for r in ranges),
            date.fromisoformat(max(r["last"] for r in ranges)) + timedelta(days=1),
        )
    source = _source(identity, name, contract, current and failed)
    if current and lagging:
        issues.add((identity, "FEED_LAGGING"))
    if row["audit_state"] != "passed":
        state = "needs_audit"
        if current:
            issues.add((identity, "AUDIT_REQUIRED"))
    elif row["eligibility"] == "none":
        state = "restricted"
    else:
        state = "research_ready" if row["eligibility"] == "research" else "display_only"
    if current and (identity, _CONFLICT) in issues:
        state = "conflict"
    asset = Available(
        **source.model_dump(),
        revision=row["revision"],
        reference=identity + "@" + row["revision"],
        start=row["start"],
        end_exclusive=row["end_exclusive"],
        subject_count=row["subject_count"],
        updated_at=row["created_at"],
        status=state,
    )
    if bounds is None:
        return asset, None
    match = SymbolMatch(
        **{
            **asset.model_dump(),
            "symbol": symbol,
            "start": bounds[0],
            "end_exclusive": bounds[1],
        }
    )
    return asset, match


@read_projection
def data_status(settings: Settings, symbol: str | None = None) -> DataStatus:
    """每源只列最新版本，反查另遍历所有已发布版本，逐个核对标的边界。"""
    if symbol is not None and not symbol.strip():
        raise ValueError("标的代码不得为空")
    index = ReadonlyDataIndex(settings)
    feeds = DataFeedQuery(settings, index)
    versions = feeds.revisions()
    current_keys = {(r["feed_id"], r["revision"]) for r in versions}
    candidates = (
        feeds.revisions(history=True, symbol=symbol) if symbol is not None else []
    )
    versions = versions + [
        r for r in candidates if (r["feed_id"], r["revision"]) not in current_keys
    ]
    failed = _failed_updates(feeds)
    issues = _issues(DataOperationsQuery(settings, index), versions)
    for feed, code in feeds.access_issues(versions):
        issues.discard((feed, "FEED_NEVER_PUBLISHED"))
        issues.add((feed, code))
    definitions = {d.feed_id: d for d in workspace_feeds(settings)}
    seen, available, matches = set(), [], []
    for row in versions:
        identity = row["feed_id"]
        current = (identity, row["revision"]) in current_keys
        seen.add(identity)
        definition = definitions.get(identity)
        try:
            asset, match = _version(
                row,
                definition.name if definition else identity,
                issues,
                current,
                symbol,
                identity in failed,
                settings,
            )
        except (OSError, KeyError, ValueError, TypeError):
            issues.add((identity, "MANIFEST_INVALID"))
            continue
        if current:
            available.append(asset)
        if match is not None:
            matches.append(match)
    return DataStatus(
        available=available,
        unpublished=[
            _source(d.feed_id, d.name, d.contract(), d.feed_id in failed)
            for d in definitions.values()
            if d.feed_id not in seen
        ],
        issues=[
            Issue(
                feed_id=feed,
                code=code,
                action=_ACTIONS.get(code, "查看最近运行的失败步骤和来源，修复后重试"),
            )
            for feed, code in sorted(issues)
        ],
        symbol_matches=matches if symbol is not None else None,
        access=access_guide(settings),
        universes=[
            UniverseVersion.model_validate(u)
            for u in list_universes(settings)
            if u.get("membership_mode") == "point_in_time_intervals"
        ],
    )


@read_operation
def research_coverage(settings: Settings) -> tuple[int, str | None]:
    """仅核验每个标准源的当前版本。复用数据页清单缓存与未解除冲突，跳过历史、标的和运维展开。"""
    count, updated, _ = asset_health(settings)
    return count, updated


@read_projection
def asset_health(settings):
    """单次核对目录的准入、标的水位与研究覆盖，保留可见问题证据。"""
    ready = []
    index = ReadonlyDataIndex(settings)
    feeds = DataFeedQuery(settings, index)
    versions = feeds.revisions(coverage=True)
    issues = _failure_issues(DataOperationsQuery(settings, index).store)
    issues.update(feeds.access_issues(versions))
    current = {}
    for row in versions:
        identity = row["feed_id"]
        current[identity] = row
        try:
            asset, _ = _version(
                row, identity, issues, True, None, False, settings, coverage=True
            )
            if asset.status == "research_ready":
                ready.append(asset.updated_at)
        except (OSError, KeyError, ValueError, TypeError):
            issues.add((identity, "MANIFEST_INVALID"))
    records = []
    for feed, code in sorted(issues):
        version = current.get(feed, {})
        evidence = []
        if code == "FEED_LAGGING" and version:
            from qrs.data.assets.access import access_rule

            view = manifest_view(
                settings,
                feed_manifest(
                    version, coverage=access_rule(settings, feed).symbols is None
                ),
            )
            evidence = [
                f"{symbol} · {fact['actual_date']} / {fact['target_date']}"
                for symbol, fact in view.get("symbol_freshness", {}).items()
                if fact["status"] == "deferred"
            ]
        records.append(
            dict(
                feed_id=feed,
                code=code,
                detail=_ACTIONS.get(code, "检查失败步骤与来源"),
                revision=version.get("revision"),
                at=version.get("created_at"),
                evidence=evidence,
            )
        )
    return len(ready), max(ready, default=None), records
