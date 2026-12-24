"""按各市场的日历独立维护收盘观察，网页与通知只读已发布资料。"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.config import Settings, get_settings
from qrs.data.assets.feed_references import latest_feed
from qrs.data.assets.index import DataIndex
from qrs.data.assets.market_watch import MARKETS, MarketWatchSnapshot, WatchMarket
from qrs.data.pipelines.display_feeds import (
    display_frames,
    display_source,
    publish_display_batch,
)
from qrs.data.pipelines.market_watch import (
    WatchCalendar,
    build_market_watch,
    previous_session,
)
from qrs.data.sources.benchmark import (
    BenchmarkDefinition,
    _revision,
    load_benchmark_catalog,
    same_benchmark_identity,
)
from qrs.data.sources.feed_sources import source_frame
from qrs.data.sources.registry import get_data_source
from qrs.io import read_json, sha256_file, write_json


def refresh_market_watch(
    session: str | None = None,
    settings: Settings | None = None,
    *,
    market: WatchMarket = WatchMarket.CN,
) -> MarketWatchSnapshot:
    """更新并审计正式来源；已有目标范围时只核对来源和构建观察。"""
    settings = settings or get_settings()
    dataset = MARKETS[market].dataset
    target = session or previous_session(market=market, settings=settings)
    if WatchCalendar(market, settings).close(target) > datetime.now(UTC):
        raise ValueError("请求交易日尚未收盘")
    source = display_source(settings, dataset)
    if source is not None:
        root, manifest = source
        if all(
            target in set(frame.date)
            for frame in display_frames(root, manifest, settings).values()
        ):
            return build_market_watch(
                target, dataset, manifest["revision"], settings, market=market
            )
    from .scheduler import run_pipeline

    report = run_pipeline(settings, market.value, target_date=target)
    if report["state"] != "succeeded":
        raise RuntimeError(report["error_summary"] or "行情更新失败")
    return build_market_watch(target, dataset, settings=settings, market=market)


def review_market_watch_rebuild(
    candidate: Path,
    session: str,
    output: Path,
    *,
    market: WatchMarket,
    settings: Settings | None = None,
    parent_revision: str | None = None,
) -> dict[str, Any]:
    """离线比较全量候选和正式父版，保留历史差异、新增和坏价证据。"""
    settings = settings or get_settings()
    dataset = MARKETS[market].dataset
    source = display_source(settings, dataset, parent_revision)
    if source is None:
        raise ValueError("缺少已发布的看盘父版")
    parent, old = source
    if old["upstream_source_id"] != "yahoo_finance":
        raise ValueError("候选供应商必须与父版相同")
    manifest = read_json(candidate / "manifest.json")
    catalog = load_benchmark_catalog(settings, dataset)
    definitions = {row.benchmark_id: row for row in catalog.benchmarks}
    identity = {
        key: manifest[key]
        for key in (
            "source_id",
            "upstream_source_id",
            "dataset_id",
            "source_adapter",
            "catalog_schema_version",
            "request",
            "symbols",
            "files",
        )
    }
    if (
        manifest.get("source_id") != "benchmark_library"
        or manifest.get("upstream_source_id") != "yahoo_finance"
        or manifest.get("dataset_id") != dataset
        or manifest.get("update_mode") != "initial_full_download"
        or manifest.get("revision") != _revision(identity)
        or manifest["request"]["start_inclusive"] > old["start"]
        or min((row["first_date"] for row in manifest["files"]), default=None)
        != old["start"]
        or manifest["request"]["end_exclusive"]
        != (date.fromisoformat(session) + timedelta(days=1)).isoformat()
        or manifest["request"]["price_field"] != catalog.price_field
        or set(manifest["symbols"]) != set(old["symbols"])
        or set(manifest["symbols"]) != set(definitions)
        or datetime.fromisoformat(manifest["created_at"])
        <= datetime.fromisoformat(old["created_at"])
        or len(manifest["files"]) != len(definitions)
        or {row["benchmark_id"] for row in manifest["files"]} != set(definitions)
    ):
        raise ValueError("全量候选的范围、目录或来源身份与正式父版不一致")
    schedule = WatchCalendar(market, settings)
    if schedule.close(session) > datetime.now(UTC):
        raise ValueError("全量候选目标交易日尚未收盘")
    previous_session_date = schedule.on_or_before(
        pd.Timestamp(session) - pd.Timedelta(days=1)
    )
    previous_frames = display_frames(parent, old, settings)
    results = []
    for entry in manifest["files"]:
        identifier = entry["benchmark_id"]
        if not same_benchmark_identity(
            BenchmarkDefinition.from_manifest(entry), definitions[identifier]
        ):
            raise ValueError(f"全量候选的证券或交易日历定义改变: {identifier}")
        after = _rebuild_prices(candidate, entry)
        before = previous_frames[identifier].set_index("date")[after.columns]
        both = before.index.intersection(after.index)
        changes = [
            {
                "date": day,
                "field": field,
                "old": float(before.at[day, field]),
                "new": float(after.at[day, field]),
            }
            for field in before.columns
            for day in both[before.loc[both, field].ne(after.loc[both, field])]
        ]
        added, removed = (
            after.index.difference(before.index),
            before.index.difference(after.index),
        )
        bad_prices = _invalid_watch_prices(after)
        affected = (
            set(added)
            | {row["date"] for row in changes}
            | {session, previous_session_date}
        )
        results.append(
            {
                "benchmark_id": identifier,
                "changes": changes,
                "added": added.tolist(),
                "removed": removed.tolist(),
                "invalid_prices": sorted(set(after.index[bad_prices]) & affected),
                "missing_required_sessions": sorted(
                    {session, previous_session_date} - set(after.index)
                ),
            }
        )
    quality = get_data_source("benchmark_library").audit(candidate)
    accepted = quality["status"] == "passed" and not any(
        row["invalid_prices"] or row["missing_required_sessions"] or row["removed"]
        for row in results
    )
    review = {
        "schema_version": 1,
        "status": "passed" if accepted else "rejected",
        "market": market.value,
        "target_session": session,
        "parent_revision": old["revision"],
        "parent_manifest_sha256": sha256_file(parent / "manifest.json"),
        "candidate_revision": manifest["revision"],
        "candidate_manifest_sha256": sha256_file(candidate / "manifest.json"),
        "quality_sha256": sha256_file(candidate / "quality_report.json"),
        "benchmarks": results,
    }
    write_json(output, review)
    return review


def _rebuild_prices(root: Path, entry: dict[str, Any]) -> pd.DataFrame:
    """读取审阅用定版完整证券文件，逐项保留供应商数值。"""
    path = (root / entry["file"]).resolve()
    if not path.is_relative_to(root.resolve()) or sha256_file(path) != entry["sha256"]:
        raise ValueError("看盘重建文件路径或摘要不一致")
    result = pd.read_csv(path).drop(columns="symbol").set_index("date")
    if not result.index.is_unique:
        raise ValueError("看盘重建有重复的交易日")
    return result


def _invalid_watch_prices(frame: pd.DataFrame) -> pd.Series:
    """验证看盘会使用的价格有效，且开盘和收盘在真实最高最低之间。"""
    prices = frame[["open", "high", "low", "close", "adjclose"]]
    return (
        frame["high"].lt(frame[["open", "low", "close"]].max(axis=1))
        | frame["low"].gt(frame[["open", "high", "close"]].min(axis=1))
        | prices.le(0).any(axis=1)
        | prices.isna().any(axis=1)
    )


def publish_market_watch_rebuild(
    candidate: Path,
    review_path: Path,
    approved_sha256: str,
    *,
    settings: Settings | None = None,
) -> MarketWatchSnapshot:
    """在正式父版不变时提升已明确审阅的候选，保留原版和既有收盘报告。"""
    settings = settings or get_settings()
    approved = read_json(review_path)
    if sha256_file(review_path) != approved_sha256 or approved["status"] != "passed":
        raise ValueError("看盘重建缺少核准的通过审阅摘要")
    market = WatchMarket(approved["market"])
    dataset = MARKETS[market].dataset
    target = approved["target_session"]
    source = display_source(settings, dataset)
    if source is None:
        raise ValueError("缺少已发布的看盘父版")
    source_path, current = source
    if (
        current["revision"] != approved["parent_revision"]
        or sha256_file(source_path / "manifest.json")
        != approved["parent_manifest_sha256"]
    ):
        raise ValueError("正式看盘父版已经变化")
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        reproduced = review_market_watch_rebuild(
            candidate,
            target,
            Path(directory) / "review.json",
            market=market,
            settings=settings,
            parent_revision=current["revision"],
        )
        if reproduced != approved:
            raise ValueError("候选或审查证据与批准版本不一致")
    feed_id = current["feed_id"]
    parent = latest_feed(DataIndex(settings), feed_id)
    if parent["revision"] != approved["parent_revision"]:
        raise ValueError("发布期间正式看盘父版已变化")
    batch = source_frame(candidate, feed_id)
    evidence = settings.storage_root / "data_ops/manual-reviews" / approved_sha256
    evidence.mkdir(parents=True, exist_ok=True)
    write_json(evidence / "candidate-review.json", approved)
    result = publish_display_batch(
        settings,
        {
            "pipeline_id": market.value,
            "source_id": current["upstream_source_id"],
            "dataset_key": f"benchmark_library:{dataset}",
        },
        target,
        parent,
        batch,
        evidence,
        [],
    )
    return build_market_watch(
        target, dataset, result["feed_revision"], settings, market=market
    )


def maintain_market_watch(
    settings: Settings | None = None,
    *,
    market: WatchMarket = WatchMarket.CN,
    once: bool = False,
    poll_seconds: int = 300,
) -> dict[str, Any]:
    """兼容显式单次市场补跑，旧独立维护循环已退场。"""
    if not once:
        raise ValueError("长期维护已统一，请运行 qrs data maintain-all")
    if not 60 <= poll_seconds <= 3600:
        raise ValueError("维护间隔参数必须位于60至3600秒")
    from .scheduler import run_pipeline

    result = run_pipeline(settings or get_settings(), market.value)
    if result["state"] != "succeeded" or result["worker_exit_code"] != 0:
        raise RuntimeError(result["error_summary"] or "数据工作进程未正常完成")
    return result
