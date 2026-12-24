"""把已审计供应商快照转换为标准源批次，保留精确父身份及真实可用时间。

优先接通既有 Yahoo、Alpaca、证券主档和看盘入口；旧快照无需改写。
查询抽屉也可按此边界有界读取历史基线，来源资格始终由原审计决定。
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from qrs.data.assets.feeds import get_feed
from qrs.data.assets.paths import open_verified_dataset_file
from qrs.io import read_json


def source_frame(
    path: Path, feed_id: str, *, symbols: list[str] | None = None
) -> pd.DataFrame:
    """只读取审计通过且摘要一致的明确文件，实际来源必须符合标准源合同。"""
    definition = get_feed(feed_id)
    manifest = read_json(path / "manifest.json")
    quality = read_json(path / "quality_report.json")
    if (
        quality.get("status") != "passed"
        or quality.get("revision") != manifest["revision"]
    ):
        raise ValueError("标准源合并要求原始来源通过完整审计")
    actual = manifest.get("upstream_source_id", manifest["source_id"])
    if actual == "openbb_yfinance":
        actual = "yahoo_finance"
    if actual != definition.provider:
        raise ValueError("FEED_CONTRACT_MISMATCH：原始供应商与标准源定义不一致")
    frames = []
    if manifest.get("schema_version") == "provider-snapshot-1.0":
        from qrs.data.pipelines.ingestion import (
            _validated_snapshot,
            open_verified_chunk_table,
        )

        _validated_snapshot(path)
        query = manifest["request"]["query"]
        if (
            definition.provider == "alpaca"
            and query.get("feed") != definition.market_data_feed
        ):
            raise ValueError(
                "FEED_CONTRACT_MISMATCH：Alpaca 行情范围与标准源定义不一致"
            )
        for entry in manifest["entries"]:
            if (
                symbols is not None
                and query["kind"] == "openbb_equity"
                and entry["chunk"]["subject"] not in symbols
            ):
                continue
            suffix = ".metrics" if query["kind"] == "sec_financial" else ""
            with open_verified_chunk_table(path, entry, suffix) as handle:
                frames.append(pd.read_parquet(handle))
    else:
        for entry in manifest["files"]:
            identity = entry.get("symbol", entry.get("benchmark_id"))
            if symbols is not None and identity is not None and identity not in symbols:
                continue
            with open_verified_dataset_file(
                path, entry["file"], entry["sha256"]
            ) as handle:
                frame = (
                    pd.read_csv(handle, compression="gzip")
                    if entry["file"].endswith(".gz")
                    else pd.read_parquet(handle)
                )
            if manifest["source_id"] == "benchmark_library":
                frame["symbol"] = entry["benchmark_id"]
                if definition.currency == "per_record":
                    frame["currency"] = entry["currency"]
                if definition.calendar == "per_record":
                    frame["calendar"], frame["timezone"] = (
                        entry["calendar"],
                        entry["timezone"],
                    )
                frame["calendar_exclusions"] = json.dumps(
                    entry["known_market_closures"]
                )
            frames.append(frame)
    if not frames:
        raise ValueError("标准源批次缺少有记录的数据文件")
    result = pd.concat(frames, ignore_index=True)
    return normalize_source_frame(result, definition, manifest)


def normalize_source_frame(
    frame: pd.DataFrame, definition, manifest: dict
) -> pd.DataFrame:
    """新增统一身份和时刻列，原始字段保留；复权转换沿用已有比例口径。"""
    result = frame.copy()
    if "symbol" not in result:
        key = next(
            (
                name
                for name in (
                    "source_symbol",
                    "source_series_id",
                    "series_id",
                    "cik",
                    "instrument_name",
                )
                if name in result
            ),
            None,
        )
        if not key:
            raise ValueError("标准源批次缺少可核对的主体身份")
        result["symbol"] = result[key].astype(str)
    if definition.time_basis == "bar_start":
        result["timestamp"] = pd.to_datetime(result.bar_start, utc=True)
    elif definition.time_basis in {
        "session_date",
        "reference_date",
        "observation_date",
    }:
        column = (
            "reference_date" if definition.time_basis == "reference_date" else "date"
        )
        if definition.calendar == "per_record":
            result["timestamp"] = [
                pd.Timestamp(value).tz_localize(zone).tz_convert("UTC")
                for value, zone in zip(result[column], result.timezone, strict=True)
            ]
        else:
            result["timestamp"] = (
                pd.to_datetime(result[column])
                .dt.tz_localize(definition.timezone)
                .dt.tz_convert("UTC")
            )
    elif definition.time_basis == "observed_at":
        result["timestamp"] = pd.to_datetime(result.observed_at, utc=True)
    elif definition.time_basis == "available_at":
        result["timestamp"] = pd.to_datetime(result.available_at, utc=True)
    else:
        raise ValueError("标准源尚未实现该时间口径")
    if "available_at" not in result:
        result["available_at"] = manifest.get("completed_at", manifest["created_at"])
    if definition.price_adjustment == "total_return":
        factor = result.adjclose / result.close
        for field in ("open", "high", "low", "close"):
            result["raw_" + field] = result[field]
            result[field] = result[field] * factor
        fields = [
            "symbol",
            "timestamp",
            "available_at",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "adjclose",
            "raw_open",
            "raw_high",
            "raw_low",
            "raw_close",
            "dividends",
            "split_numerator",
            "split_denominator",
        ]
        # 同一 Yahoo 上游的直连与 OpenBB 入口采用同一字段合同，来源原文仍由父引用保存。
        result = result[fields]
        no_split = result.split_numerator.eq(0) & result.split_denominator.eq(0)
        result.loc[no_split, ["split_numerator", "split_denominator"]] = 1.0
    if "record_id" in definition.key_columns:
        if definition.provider == "fred":
            fields = ["realtime_start"]
        elif definition.topic == "us_industry_sic":
            fields = ["accession_number"]
        else:
            fields = [
                name
                for name in (
                    "accession_number",
                    "metric",
                    "concept",
                    "unit",
                    "period_start",
                    "period_end",
                    "frame",
                )
                if name in result
            ]
        if not fields:
            raise ValueError("标准源事实缺少完整自然键，拒绝按日期误去重")
        result["record_id"] = result[fields].astype(str).agg("|".join, axis=1)
    from qrs.data.assets.canonical_schema import coerce_ohlcv_frame

    return coerce_ohlcv_frame(result, definition)


def merge_registered_dataset(
    registry,
    manifest: dict,
    path: Path,
    *,
    accept_historical_revision: bool = False,
    preserve_daily_gaps: bool = False,
):
    """新获取入口通过已审计来源进入同源合并，未知类型继续作为历史快照登记。"""
    from qrs.data.assets.feed_index import classify_dataset
    from qrs.data.assets.feed_merge import merge_feed
    from qrs.data.assets.feeds import feed_enabled

    if not feed_enabled(registry):
        return None
    feed_id, _ = classify_dataset(manifest)
    if feed_id is None:
        return None
    from qrs.data.assets.reference_access import check_dataset_access

    check_dataset_access(
        registry.settings,
        manifest["source_id"],
        manifest["dataset_id"],
        manifest["revision"],
        "derive",
    )
    definition = get_feed(feed_id)
    quality = read_json(path / "quality_report.json")
    frame = source_frame(path, feed_id)
    eligibility = (
        "research"
        if quality.get("research_ready")
        else "exploration"
        if quality.get("exploration_ready")
        else "none"
    )
    if manifest["source_id"] in {"yahoo_finance", "benchmark_library"}:
        eligibility = "research"
    receipt = merge_feed(
        registry.settings,
        feed_id,
        frame,
        definition.contract(),
        registry=registry,
        source_refs=[
            {
                "kind": "dataset_revision",
                **{
                    key: manifest[key]
                    for key in ("source_id", "dataset_id", "revision")
                },
            }
        ],
        accept_historical_revision=accept_historical_revision,
        eligibility=eligibility,
        preserve_daily_gaps=preserve_daily_gaps,
    )
    if manifest.get("schema_version") == "provider-snapshot-1.0":
        from qrs.data.pipelines.feed_maintenance import reconcile_daily_merge

        reconcile_daily_merge(registry, receipt, manifest, frame)
    return receipt
