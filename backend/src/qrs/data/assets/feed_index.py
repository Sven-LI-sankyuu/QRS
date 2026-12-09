"""登记标准源版本、映射历史快照并显式重建索引，所有旧原件保持只读。"""

from __future__ import annotations

import json
from pathlib import Path

from qrs.io import read_json, sha256_file

from .feeds import PIPELINE_FEEDS, get_feed, register_feed_definitions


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
    digest = sha256_file(path / "manifest.json")
    get_feed(manifest["feed_id"], registry.settings)
    with registry._connect() as connection:
        existing = connection.execute(
            "SELECT manifest_sha256,path FROM feed_revisions "
            "WHERE feed_id=? AND revision=?",
            (manifest["feed_id"], manifest["revision"]),
        ).fetchone()
        if existing and (existing[0] != digest or Path(existing[1]) != path):
            raise ValueError("标准源版本索引与不可变清单不一致")
        connection.execute(
            "INSERT OR IGNORE INTO feed_revisions "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
            ),
        )


def index_feed_revisions(registry) -> dict:
    """按现行不可变清单重建分区索引，旧来源须通过显式合并发布。"""
    register_feed_definitions(registry)
    count = 0
    for path in sorted(
        (registry.settings.storage_root / "data_feeds").glob(
            "*/revisions/*/manifest.json"
        )
    ):
        register_revision(registry, read_json(path), path.parent)
        count += 1
    from .feeds import workspace_feeds

    return {
        "feeds": len(workspace_feeds(registry.settings)),
        "indexed_versions": count,
    }


def feed_version(registry, feed_id: str, revision: str | None = None) -> dict:
    """精确旧版本缺失即失败，当前版本优先选已合并的标准源。"""
    get_feed(feed_id, registry.settings)
    where = "storage_kind='partitioned' AND feed_id=?" + (
        " AND revision=?" if revision else ""
    )
    values = (feed_id, revision) if revision else (feed_id,)
    rows = registry._rows(
        "SELECT * FROM feed_revisions WHERE "
        + where
        + " ORDER BY created_at DESC LIMIT 1",
        values,
    )
    if not rows:
        raise ValueError(f"标准数据源尚无该版本：{feed_id}@{revision or 'latest'}")
    row = rows[0]
    if sha256_file(Path(row["path"]) / "manifest.json") != row["manifest_sha256"]:
        raise ValueError("标准源清单与已登记摘要不一致")
    return row
