"""登记标准源版本、映射历史快照并显式重建索引，所有旧原件保持只读。"""

from __future__ import annotations

import json
from pathlib import Path

from qrs.io import read_json, sha256_file

from .feed_evidence import (
    coverage_checksum,
    coverage_record,
    feed_header,
    feed_manifest,
    read_operation,
    verify_operation_inputs,
)
from .feeds import PIPELINE_FEEDS, get_feed, register_feed_definitions


def visible_selection(settings, feed_ids, *, has_scope=True):
    """在 SQL 选候选之前限制源、当前范围和逐版旧许可，不存授权结论。"""
    from .access import access_rule, authorization_scope

    owner = (settings.workspace_root or settings.backend_root).resolve()
    private = settings.storage_root.resolve().is_relative_to(owner)
    conditions, values = [], []
    for feed_id in feed_ids:
        rule = access_rule(settings, feed_id)
        if not rule.read:
            continue
        legacy = [
            revision for revision, grant in rule.legacy_grants.items() if grant.read
        ]
        old = (
            "1"
            if private
            else "revision IN (" + ",".join("?" for _ in legacy) + ")"
            if legacy
            else "0"
        )
        if has_scope:
            conditions.append(
                "(feed_id=? AND (authorization_scope=? OR "
                f"(authorization_scope IS NULL AND {old})))"
            )
            values.extend([feed_id, authorization_scope(settings, feed_id)])
        else:
            conditions.append(f"(feed_id=? AND ({old}))")
            values.append(feed_id)
        if not private:
            values.extend(legacy)
    return " OR ".join(conditions) or "0", values


def classify_dataset(manifest: dict) -> tuple[str | None, str]:
    """按实际来源、类型、频率和口径归类，策略派生包与旧碎片独立归档。"""
    source, dataset = manifest["source_id"], manifest["dataset_id"]
    if source in {"derived", "factor_values"}:
        return None, "derived"
    query = manifest.get("request", {}).get("query", manifest.get("request", {}))
    if source == "benchmark_library":
        if dataset == "cn-market-watch-1d":
            return (
                "eastmoney.cn_core.1d"
                if manifest.get("upstream_source_id") == "eastmoney"
                else "market_watch.cn.1d",
                "legacy_slices",
            )
        mapping = {
            "cn-market-watch-1d": "cn",
            "us-market-watch-1d": "us",
            "commodity-market-watch-1d": "commodities",
            "core-global-benchmarks-1d-5y": "benchmark",
        }
        return PIPELINE_FEEDS.get(mapping.get(dataset)), "legacy_slices"
    if source in {"yahoo_finance", "openbb_yfinance"}:
        return "yahoo.us_equity.1d.adj", "legacy_slices"
    kind = query.get("kind")
    if source == "massive" and kind == "massive_security_master":
        return "massive.us_security_master.1d", "legacy_slices"
    if source == "alpaca" and kind in {"alpaca_bars", "alpaca_window_bars"}:
        interval, adjustment = query["interval"], query["adjustment"]
        identity = f"alpaca.us_equity.{interval}.{adjustment}"
        if query.get("feed") == "iex":
            identity += "_iex"
        from .feeds import FEEDS

        return (identity if identity in FEEDS else None), "legacy_slices"
    if source == "sec":
        return {
            "sec_industry": "sec.us_industry_sic",
            "sec_financial": "sec.us_financial_facts",
        }.get(kind), "legacy_slices"
    if source == "fred" and kind == "fred_history":
        return "fred.us_macro", "legacy_slices"
    if source == "ibkr" and kind == "ibkr_bars":
        return "ibkr.market_bars.1m", "legacy_slices"
    if source == "deribit" and kind == "deribit_option_chain":
        return "deribit.btc_options.snapshot", "legacy_slices"
    return None, "legacy_slices"


def register_revision(registry, manifest: dict, path: Path) -> None:
    """从已提交清单更新可重建索引，重复登记必须保持同一内容摘要。"""
    digest = verify_publication(registry.settings, manifest, path)
    get_feed(manifest["feed_id"], registry.settings)
    with registry._connect() as connection:
        _register_verified(connection, registry, manifest, path, digest=digest)


def _register_verified(connection, registry, manifest, path, *, digest=None):
    """同一短事务登记已核验版本，冲突时整次索引更新回滚。"""
    digest = digest or verify_publication(registry.settings, manifest, path)
    get_feed(manifest["feed_id"], registry.settings)
    existing = connection.execute(
        "SELECT manifest_sha256,path FROM feed_revisions "
        "WHERE feed_id=? AND revision=?",
        (manifest["feed_id"], manifest["revision"]),
    ).fetchone()
    if existing and (existing[0] != digest or Path(existing[1]) != path):
        raise ValueError("标准源版本索引与不可变清单不一致")
    connection.execute(
        "INSERT OR IGNORE INTO feed_revisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            manifest["feed_id"],
            manifest["revision"],
            manifest.get("parent_revision"),
            manifest.get("start"),
            manifest.get("end_exclusive"),
            manifest["subject_count"],
            manifest["row_count"],
            manifest["audit_state"],
            manifest["eligibility"],
            json.dumps(manifest.get("merge_summary", {}), ensure_ascii=False),
            manifest["created_at"],
            "partitioned",
            str(path),
            json.dumps(manifest.get("source_refs", [])),
            digest,
            manifest.get("authorization_scope"),
        ),
    )
    _register_subjects(connection, manifest)
    connection.execute(
        "INSERT OR REPLACE INTO feed_coverage VALUES(?,?,?,?,?)",
        coverage_record(
            feed_header(path / "manifest.json", digest, coverage=True), digest
        ),
    )


@read_operation
def index_feed_coverage(registry):
    """在短事务外核验当前可见原件，提交时复核登记和输入，旧版本仍可直接核验。"""
    from qrs.data.query.data_feeds import DataFeedQuery

    rows = DataFeedQuery(registry.settings, registry).revisions(coverage=True)
    records = []
    for row in rows:
        original = feed_manifest(
            {k: v for k, v in row.items() if k != "_coverage"}, coverage=True
        )
        records.append(coverage_record(original, row["manifest_sha256"]))
    with registry._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for record in records:
            if not db.execute(
                "SELECT 1 FROM feed_revisions WHERE feed_id=? AND revision=? "
                "AND manifest_sha256=?",
                record[:3],
            ).fetchone():
                raise ValueError("重建期间版本登记变化")
            db.execute("INSERT OR REPLACE INTO feed_coverage VALUES(?,?,?,?,?)", record)
        verify_operation_inputs()
    return {"indexed_coverage_versions": len(records)}


def _register_subjects(connection, manifest):
    """从已核验清单维护标的反查投影，空标记表示该版本已完整建索引。"""
    ranges = {}
    for entry in manifest["partitions"]:
        if not entry["rows"]:
            continue
        for symbol, bounds in entry["symbol_ranges"].items():
            prior = ranges.get(symbol, bounds)
            ranges[symbol] = dict(
                first=min(prior["first"], bounds["first"]),
                last=max(prior["last"], bounds["last"]),
            )
    connection.executemany(
        "INSERT OR REPLACE INTO feed_subjects VALUES(?,?,?,?,?)",
        [
            (manifest["feed_id"], manifest["revision"], symbol, b["first"], b["last"])
            for symbol, b in ranges.items()
        ]
        + [(manifest["feed_id"], manifest["revision"], "", None, None)],
    )


def index_feed_subjects(registry):
    """显式升级已登记版本的反查投影，不签发审计或补登记未知版本。"""
    rows = registry._rows(
        "SELECT * FROM feed_revisions WHERE storage_kind='partitioned'"
    )
    manifests = []
    for row in rows:
        manifest = feed_manifest(row)
        if any(
            manifest[field] != row[field]
            for field in (
                "feed_id",
                "revision",
                "row_count",
                "subject_count",
                "audit_state",
                "eligibility",
            )
        ):
            raise ValueError("标的索引升级遇到清单与原登记不一致")
        manifests.append(manifest)
    with registry._connect() as connection:
        for manifest in manifests:
            _register_subjects(connection, manifest)
    return dict(indexed_subject_versions=len(manifests))


def index_feed_revisions(registry) -> dict:
    """按现行不可变清单重建分区索引，旧来源须通过显式合并发布。"""
    validated = []
    for path in sorted(
        (registry.settings.storage_root / "data_feeds").glob(
            "*/revisions/*/manifest.json"
        )
    ):
        manifest = read_json(path)
        verify_publication(registry.settings, manifest, path.parent)
        validated.append((manifest, path.parent))
    register_feed_definitions(registry)
    count = 0
    with registry._connect() as connection:
        for manifest, path in validated:
            # 先完成全体原审计核对，再进入同一个索引事务。
            _register_verified(connection, registry, manifest, path)
            count += 1
    from .feeds import workspace_feeds

    return {
        "feeds": len(workspace_feeds(registry.settings)),
        "indexed_versions": count,
    }


def verify_publication(settings, manifest, path):
    """索引重建信任原质量报告的摘要与身份，禁止根据待查清单重新签发审计。"""
    digest = sha256_file(path / "manifest.json")
    report = read_json(path / "quality_report.json")
    expected = ("data_feed", manifest["feed_id"], path.name)
    for record in (manifest, report):
        actual = tuple(
            record.get(key) for key in ("source_id", "dataset_id", "revision")
        )
        if actual != expected:
            raise ValueError("发布清单或原质量报告身份不符")
    if (
        report.get("manifest_sha256") != digest
        or report.get("status") != "passed"
        or manifest.get("audit_state") != "passed"
        or report.get("rows") != manifest["row_count"]
        or sum(entry["rows"] for entry in manifest["partitions"])
        != manifest["row_count"]
    ):
        raise ValueError("发布清单与原质量报告的摘要、行数或审计状态不符")
    target = (
        settings.storage_root
        / "data_feeds"
        / manifest["feed_id"]
        / "revisions"
        / manifest["revision"]
    )
    if path.resolve() != target.resolve():
        raise ValueError("发布版本身份与物理目录不符")
    return digest


def recover_publication(registry, feed_id):
    """显式写入入口持同源锁恢复目录已提交、索引尚未登记的那一次发布。"""
    root = registry.settings.storage_root / "data_feeds" / feed_id
    journal = root / "publication.json"
    if not journal.exists():
        return None
    pending = read_json(journal)
    path = root / "revisions" / pending["revision"]
    if not path.exists():
        journal.unlink()
        return None
    manifest = read_json(path / "manifest.json")
    digest = verify_publication(registry.settings, manifest, path)
    if digest != pending["manifest_sha256"] or manifest["feed_id"] != feed_id:
        raise ValueError("中断发布的回执与已提交目录不符")
    register_revision(registry, manifest, path)
    journal.unlink()
    return manifest["revision"]


@read_operation
def feed_version(registry, feed_id: str, revision: str | None = None) -> dict:
    """精确旧版本缺失即失败，当前版本优先选已合并的标准源。"""
    get_feed(feed_id, registry.settings)
    if revision is None:
        assert_index_current(registry, feed_id)
    where = "storage_kind='partitioned' AND feed_id=?" + (
        " AND revision=?" if revision else ""
    )
    values = (feed_id, revision) if revision else (feed_id,)
    if revision is None:
        condition, permitted = visible_selection(registry.settings, [feed_id])
        where += f" AND ({condition})"
        values = (*values, *permitted)
    rows = registry._rows(
        "SELECT * FROM feed_revisions WHERE " + where + " ORDER BY created_at DESC",
        values,
    )
    if not rows:
        if revision is None and registry._rows(
            "SELECT 1 FROM feed_revisions WHERE feed_id=? LIMIT 1", (feed_id,)
        ):
            raise PermissionError(f"标准源没有当前授权范围内的可读版本：{feed_id}")
        raise ValueError(f"标准数据源尚无该版本：{feed_id}@{revision or 'latest'}")
    from .access import check_feed_access

    row = None
    for candidate in rows:
        try:
            check_feed_access(
                registry.settings,
                feed_id,
                "read",
                manifest={
                    key: candidate.get(key)
                    for key in ("authorization_scope", "revision")
                },
                dependencies=False,
            )
        except PermissionError:
            if revision is not None:
                raise
            continue
        manifest = feed_manifest(candidate)
        check_feed_access(
            registry.settings, feed_id, "read", manifest=manifest, dependencies=False
        )
        row = candidate
        break
    if row is None:
        raise PermissionError(f"标准源没有当前授权范围内的可读版本：{feed_id}")
    return row


def visible_feed_revisions(registry, rows, *, coverage=False):
    """目录在取最新版本前按当前授权过滤，避免暴露其他工作区的版本。"""
    from .access import check_feed_access

    visible = []
    summaries = {}
    if (
        coverage
        and rows
        and registry._rows(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feed_coverage'"
        )
    ):
        for offset in range(0, len(rows), 300):
            chunk = rows[offset : offset + 300]
            params = tuple(
                k for row in chunk for k in (row["feed_id"], row["revision"])
            )
            pairs = ",".join("(?,?)" for _ in chunk)
            for item in registry._rows(
                "SELECT * FROM feed_coverage WHERE (feed_id,revision) IN (VALUES "
                + pairs
                + ")",
                params,
            ):
                summaries[item["feed_id"], item["revision"]] = item
    for row in rows:
        item = summaries.get((row["feed_id"], row["revision"]))
        if (
            item
            and item["manifest_sha256"] == row["manifest_sha256"]
            and isinstance(item["header"], str)
            and coverage_checksum(item["header"], row["manifest_sha256"])
            == item["checksum"]
        ):
            row = dict(row, _coverage=item["header"])
        manifest = feed_manifest(row, coverage=coverage)
        try:
            check_feed_access(
                registry.settings,
                row["feed_id"],
                "read",
                manifest=manifest,
                dependencies=False,
            )
        except PermissionError:
            continue
        visible.append(row)
    return visible


def publication_versions(registry, feed_id):
    """选择当前发布范围内可继承的父版，读取许可不授予旧版共享发布权。"""
    from .access import authorization_scope, check_feed_access

    check_feed_access(registry.settings, feed_id, "read")
    target = authorization_scope(registry.settings, feed_id)
    condition, values = visible_selection(registry.settings, [feed_id])
    if target.startswith("shared:"):
        condition += " AND authorization_scope=?"
        values.append(target)
    return registry._rows(
        "SELECT * FROM feed_revisions WHERE storage_kind='partitioned' "
        f"AND ({condition}) "
        "ORDER BY created_at DESC,revision DESC",
        tuple(values),
    )


def assert_index_current(registry, feed_id):
    """只读入口遇到本范围已提交但未登记的事实时明确等待恢复，禁止沿用旧水位。"""
    from .access import authorization_scope

    root = registry.settings.storage_root / "data_feeds" / feed_id
    journal = root / "publication.json"
    if not journal.exists():
        return
    pending = read_json(journal)
    if pending.get("authorization_scope") != authorization_scope(
        registry.settings, feed_id
    ):
        return
    if not (root / "revisions" / pending["revision"]).exists():
        return
    rows = registry._rows(
        "SELECT manifest_sha256 FROM feed_revisions WHERE feed_id=? AND revision=?",
        (feed_id, pending["revision"]),
    )
    if len(rows) != 1 or rows[0]["manifest_sha256"] != pending["manifest_sha256"]:
        raise ValueError("FEED_INDEX_RECOVERY_REQUIRED：目录已提交，须先恢复版本登记")
