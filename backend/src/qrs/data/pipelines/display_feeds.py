"""看盘与比较基准直接读写标准DataFeed，历史Dataset仅供精确旧版本兼容。

新数据按目录身份取完整价格范围，审阅坏价、缺日、删行和历史变化后原子发布。
消费端从同一分区读取，不创建第二份基准库数据、版本清单或质量报告。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

import pandas as pd
import requests

from qrs.config import Settings
from qrs.data.assets.access import check_feed_access
from qrs.data.assets.feed_evidence import evidence_json, feed_manifest, read_operation
from qrs.data.assets.feed_index import feed_version
from qrs.data.assets.feed_merge import _merge_rows, merge_feed, read_partition
from qrs.data.assets.feed_read import read_feed_frame
from qrs.data.assets.feed_references import latest_feed
from qrs.data.assets.feeds import get_feed, pipeline_feed_id
from qrs.data.assets.index import DataIndex, ReadonlyDataIndex
from qrs.data.quality.feed_validation import validate_batch
from qrs.data.sources.benchmark import BenchmarkDefinition, load_benchmark_catalog
from qrs.data.sources.feed_sources import normalize_source_frame
from qrs.io import (
    FileIdentity,
    file_identity,
    read_json,
    sha256_file,
    write_json,
)

from .ops_store import DataOpsStore


@read_operation
def display_source(
    settings: Settings,
    dataset: str,
    revision: str | None = None,
    *,
    registry: DataIndex | None = None,
    source_id: str | None = None,
    pipeline_id: str | None = None,
):
    """定位已审计的标准分区版本，尚未发布时返回空结果。"""
    from qrs.data.assets.market_watch import MARKETS

    pipeline = pipeline_id or next(
        (key.value for key, value in MARKETS.items() if value.dataset == dataset),
        "benchmark",
    )
    registry = registry if registry is not None else ReadonlyDataIndex(settings)
    if not registry._rows("SELECT feed_id FROM data_feeds LIMIT 1"):
        return None
    configured = next(
        (
            row
            for row in DataOpsStore(settings, initialize=False).pipelines()
            if row["pipeline_id"] == pipeline
        ),
        None,
    )
    selected_source = source_id or (configured["source_id"] if configured else None)
    feed_id = pipeline_feed_id(pipeline, selected_source)
    from qrs.data.query.data_feeds import DataFeedQuery

    rows = (
        [feed_version(registry, feed_id, revision)]
        if revision
        else DataFeedQuery(settings, registry).revisions(feed_id=feed_id)
    )
    if not rows:
        return None
    row = rows[0]
    root = Path(row["path"])
    if row["audit_state"] != "passed":
        raise ValueError("看盘标准源清单或审计身份不一致")
    manifest = feed_manifest(row)
    catalog = load_benchmark_catalog(settings, dataset)
    if selected_source == "csi":
        from .pipeline_catalog import validate_csi_catalog

        catalog = validate_csi_catalog(settings, dataset)
    selected = {item.benchmark_id for item in catalog.benchmarks}
    check_feed_access(
        settings, feed_id, "read", manifest=manifest, symbols=sorted(selected)
    )
    if not selected <= set(manifest["symbols"]):
        raise ValueError("看盘标准源与完整目录成员不一致")
    return root, {
        **manifest,
        "symbols": sorted(selected),
        "partitions": [
            entry
            for entry in manifest["partitions"]
            if entry["rows"] and selected.intersection(entry["symbols"])
        ],
        "source_id": "data_feed",
        "manifest_sha256": row["manifest_sha256"],
        "upstream_source_id": get_feed(feed_id).provider,
        "dataset_id": dataset,
        "files": [item.model_dump(mode="json") for item in catalog.benchmarks],
    }


def ordered_daily_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """分区按发布批次组织。单标的展示序列按交易日唯一、升序交付。"""
    days = pd.to_datetime(frame["date"], errors="raise").dt.strftime("%Y-%m-%d")
    if days.isna().any():
        raise ValueError("展示日线缺少交易日")
    if days.duplicated().any():
        raise ValueError("展示日线含重复交易日")
    return frame.assign(date=days).sort_values("date", ignore_index=True)


def _overlaps(entry, symbols, period):
    """仅在分区明确给出标的交易日边界时排除区间外的数据。"""
    if not entry["rows"]:
        return False
    for symbol in set(symbols).intersection(entry["symbols"]):
        span = entry.get("symbol_ranges", {}).get(symbol)
        if (
            not period
            or not span
            or (span["first"] <= period[1] and span["last"] >= period[0])
        ):
            return True
    return False


@lru_cache(maxsize=24)
def _frames(
    root: Path,
    identities: tuple[FileIdentity, ...],
    symbols: tuple[str, ...],
    period: tuple[str, str] | None,
) -> dict[str, pd.DataFrame]:
    """每个不可变分区版本只核验并解码一次，文件身份变化后重新验证。"""
    manifest = evidence_json(root / "manifest.json")
    frame = pd.concat(
        [
            read_partition(root.parents[1], entry, symbols=symbols, lineage=True)
            for entry in manifest["partitions"]
            if _overlaps(entry, symbols, period)
        ],
        ignore_index=True,
    )
    if "date" not in frame:
        contract = manifest["contract"]
        if contract["data_kind"] != "index_bars" or contract["frequency"] != "1d":
            raise ValueError("看盘来源缺少已声明的交易日期")
        frame["date"] = frame.timestamp.dt.tz_convert(contract["timezone"])
    return {
        str(symbol): ordered_daily_frame(group)
        for symbol, group in frame.groupby("symbol", sort=False)
    }


@read_operation
def display_frames(
    root: Path,
    manifest: dict,
    settings: Settings,
    *,
    symbols: tuple[str, ...] | None = None,
    period: tuple[str, str] | None = None,
) -> dict[str, pd.DataFrame]:
    """从标准分区提供逐标的视图，读取层不落第二份原始价格文件。"""
    selected = tuple(manifest["symbols"]) if symbols is None else symbols
    if not selected or not set(selected).issubset(manifest["symbols"]):
        raise ValueError("请求标的不在已审核的展示目录中")
    check_feed_access(
        settings,
        manifest["feed_id"],
        "read",
        manifest=manifest,
        symbols=list(selected),
    )
    identities = tuple(
        file_identity(path)
        for path in [
            root / "manifest.json",
            *[
                root.parents[1] / row["file"]
                for row in manifest["partitions"]
                if _overlaps(row, selected, period)
            ],
        ]
    )
    return _frames(root, identities, selected, period) if len(identities) > 1 else {}


def _fetch_yahoo_display_frame(
    client: requests.Session,
    item: BenchmarkDefinition,
    start: date,
    end: date,
    evidence: Path,
    *,
    enforce_ohlc: bool,
) -> pd.DataFrame:
    """先取完整目标范围，仅按目录已声明的尾部延迟重新取得完整日线。"""
    from qrs.data.sources.benchmark import _is_temporary_upstream_failure, _sessions
    from qrs.data.sources.multi.yahoo.daily import (
        YahooPartialDailyError,
        _fetch_frame,
        safe_filename,
    )

    def fetch(until: date) -> pd.DataFrame:
        """所有请求均使用原日线解析及价格检查，不填补缺失字段。"""
        return _fetch_frame(
            client,
            item.upstream_symbol,
            int(pd.Timestamp(start, tz=item.timezone).timestamp()),
            int(pd.Timestamp(until, tz=item.timezone).timestamp()),
            max_attempts=2,
            timeout=30,
            enforce_ohlc=enforce_ohlc,
            evidence_directory=evidence,
        )

    try:
        return fetch(end)
    except YahooPartialDailyError as error:
        lag = item.freshness_lag_sessions
        expected = sorted(
            _sessions(
                item.calendar,
                start.isoformat(),
                end.isoformat(),
                item.known_market_closures,
            )
        )
        if (
            lag <= 0
            or len(expected) <= lag
            or error.source_evidence.get("date") not in expected[-lag:]
            or not _is_temporary_upstream_failure(error)
        ):
            raise
        required_last = expected[-lag - 1]
        deferred = {
            "symbol": item.benchmark_id,
            "allowed_trailing_sessions": lag,
            "required_last": required_last,
            "unavailable_date": error.source_evidence["date"],
            "reason": str(error),
        }
        path = evidence / f"{safe_filename(item.benchmark_id)}.deferred.json"
        write_json(path, {**deferred, "source_evidence": error.source_evidence})
        required_end = date.fromisoformat(required_last) + timedelta(days=1)
        frame = fetch(required_end)
        frame = frame.loc[frame.date.dt.date.lt(required_end)].copy()
        deferred.update(evidence_path=str(path), evidence_sha256=sha256_file(path))
        frame.attrs["source_deferrals"] = [deferred]
        return frame


def _display_parent(registry, feed_id, parent, symbols):
    """回用和比对只取源字段。修订可知时间由分区证据生成，保留在查询结果中。"""
    frame = read_feed_frame(
        registry,
        feed_id,
        parent["revision"],
        symbols=symbols,
        start=parent["start"],
        end_exclusive=parent["end_exclusive"],
        # 逐标的核对休市与尾部延迟，发布时另查历史删行。
        fixed_membership=False,
    )
    if len(frame) != parent["row_count"]:
        raise ValueError("展示源父版回读行数与登记不符，停止更新")
    if "revision_available_at" in frame:
        return frame.drop(columns="revision_available_at")
    return frame


def _display_repairs(
    item: BenchmarkDefinition, frame: pd.DataFrame, evidence: Path
) -> list[dict]:
    """按原始代码、交易日和修复方式核对原文，分别保留单日查询和小时聚合。"""
    from qrs.data.sources.multi.yahoo.daily import safe_filename

    rows = [
        {**row, "symbol": item.benchmark_id}
        for row in frame.attrs.get("repaired_daily_rows", [])
    ]
    pending = {row["date"]: row for row in rows}
    if len(pending) != len(rows):
        raise ValueError(f"{item.benchmark_id} 同日重复声明修复原文")
    for kind, fields in (
        (
            "partial",
            ("broad_request", "broad_response", "narrow_request", "narrow_response"),
        ),
        ("hourly", ("request", "response")),
    ):
        records = frame.attrs.get(f"{kind}_repair_evidence", [])
        if not records:
            continue
        path = evidence / f"{safe_filename(item.benchmark_id)}.{kind}-repairs.json"
        write_json(path, records)
        digest = sha256_file(path)
        for record in records:
            row = pending.pop(record.get("date"), None)
            if (
                row is None
                or record.get("symbol") != item.upstream_symbol
                or record.get("method") != row["method"]
                or not all(record.get(field) for field in fields)
            ):
                raise ValueError(f"{item.benchmark_id} 修复原文重复、不完整或身份不符")
            row.update(evidence_path=str(path), evidence_sha256=digest)
    if pending:
        raise ValueError(f"{item.benchmark_id} 缺少对应的修复原文")
    return rows


def refresh_display_feed(
    settings: Settings, pipeline: dict, target: str, run_id: str
) -> dict:
    """只读展示源完整审阅后发布；研究训练源继续执行原历史冲突拒绝规则。"""
    from qrs.data.sources.multi.yahoo.daily import USER_AGENT, safe_filename
    from qrs.data.transport.transport_policy import build_http_session

    from .pipeline_sources import eastmoney_frame

    identifier = pipeline["pipeline_id"]
    if identifier not in {"benchmark", "cn", "us", "commodities"}:
        raise ValueError("自动展示修订只允许已登记的四项看盘与比较基准")
    feed_id = pipeline_feed_id(identifier, pipeline["source_id"])
    definition = get_feed(feed_id)
    registry = DataIndex(settings)
    if pipeline["source_id"] == "csi":
        from qrs.data.assets.market_watch import WatchMarket
        from qrs.data.sources.cn.csi.history import collect_history

        from .market_watch import WatchCalendar
        from .pipeline_catalog import validate_csi_catalog

        dataset = pipeline["dataset_key"].split(":", 1)[1]
        catalog = validate_csi_catalog(settings, dataset)
        calendar = WatchCalendar(WatchMarket.CN, settings, first=target)
        previous = calendar.on_or_before(pd.Timestamp(target) - pd.Timedelta(days=1))
        result = collect_history(
            settings,
            [item.benchmark_id for item in catalog.benchmarks],
            previous,
            str(date.fromisoformat(target) + timedelta(days=1)),
        )
        return dict(
            feed_id=feed_id,
            feed_revision=result["revision"],
            historical_changes=0,
            reused_bytes=0,
        )
    parent = latest_feed(registry, feed_id)
    dataset = pipeline["dataset_key"].split(":", 1)[1]
    catalog = load_benchmark_catalog(settings, dataset)
    end = date.fromisoformat(target) + timedelta(days=1)
    start = date.fromisoformat(parent["start"])
    if parent["end_exclusive"] > end.isoformat():
        raise ValueError("展示源当前版本已经包含目标之后的数据，禁止回退")
    root = settings.storage_root / "data_ops/runs" / run_id
    evidence = root / "source_responses"
    evidence.mkdir(parents=True, exist_ok=True)
    tables, repairs, deferrals = [], [], []
    collected = datetime.now(UTC).isoformat()
    previous = _display_parent(
        registry, feed_id, parent, [item.benchmark_id for item in catalog.benchmarks]
    )
    write_json(
        root / "scope.json",
        dict(
            provider=definition.provider,
            feed_id=feed_id,
            start=start.isoformat(),
            end_exclusive=end.isoformat(),
            symbols=[item.benchmark_id for item in catalog.benchmarks],
        ),
    )
    client = build_http_session(definition.provider, settings)
    with client:
        client.headers.update(
            {
                "User-Agent": "Mozilla/5.0"
                if definition.provider == "eastmoney"
                else USER_AGENT,
                "Accept": "application/json",
            }
        )
        for item in catalog.benchmarks:
            from qrs.data.sources.benchmark import _is_temporary_upstream_failure

            provider = definition.provider
            try:
                if definition.provider == "eastmoney":
                    client.headers["Referer"] = "https://quote.eastmoney.com/"
                    frame = eastmoney_frame(client, item, start, end, evidence)
                else:
                    frame = _fetch_yahoo_display_frame(
                        client,
                        item,
                        start,
                        end,
                        evidence,
                        enforce_ohlc=definition.price_adjustment
                        != "adjusted_close_only",
                    )
            except Exception as error:
                if not _is_temporary_upstream_failure(error):
                    raise
                if item.fallback_providers:
                    from qrs.data.sources.multi.stooq.stooq import fetch_daily

                    frame = fetch_daily(
                        settings, item.upstream_symbol, start, end, evidence
                    )
                    provider = "stooq"
                else:
                    old = previous.loc[previous.symbol.eq(item.benchmark_id)].copy()
                    from qrs.data.sources.benchmark import _sessions

                    expected = sorted(
                        _sessions(
                            item.calendar,
                            start.isoformat(),
                            end.isoformat(),
                            item.known_market_closures,
                        )
                    )
                    last = (
                        pd.to_datetime(old.date if "date" in old else old.timestamp)
                        .max()
                        .date()
                        .isoformat()
                    )
                    lag = sum(day > last for day in expected)
                    if old.empty or lag > item.freshness_lag_sessions:
                        raise
                    old["date"] = pd.to_datetime(
                        old.date
                        if "date" in old
                        else old.timestamp.dt.tz_convert(item.timezone).dt.date
                    )
                    provider = (
                        str(old.provider_used.iloc[0])
                        if "provider_used" in old
                        else definition.provider
                    )
                    old = old.drop(
                        columns=["timestamp", "available_at", "provider_used"],
                        errors="ignore",
                    )
                    frame = old
                    deferrals.append(
                        {
                            "symbol": item.benchmark_id,
                            "reason": str(error),
                            "required_last": last,
                            "allowed_trailing_sessions": item.freshness_lag_sessions,
                        }
                    )
            frame["provider_used"] = provider
            if frame.attrs.get("normalization_notes"):
                write_json(
                    evidence / f"{safe_filename(item.benchmark_id)}.normalization.json",
                    frame.attrs["normalization_notes"],
                )
            deferrals.extend(frame.attrs.get("source_deferrals", []))
            repairs.extend(_display_repairs(item, frame, evidence))
            frame = frame.loc[
                frame.date.dt.date.ge(start) & frame.date.dt.date.lt(end)
            ].copy()
            frame["symbol"] = item.benchmark_id
            if definition.currency == "per_record":
                frame["currency"] = item.currency
            if definition.calendar == "per_record":
                frame["calendar"], frame["timezone"] = item.calendar, item.timezone
            frame["calendar_exclusions"] = json.dumps(item.known_market_closures)
            tables.append(frame)
    batch = normalize_source_frame(
        pd.concat(tables, ignore_index=True), definition, {"created_at": collected}
    )
    return publish_display_batch(
        settings,
        pipeline,
        target,
        parent,
        batch,
        root,
        repairs,
        source_deferrals=deferrals,
    )


def publish_display_batch(
    settings: Settings,
    pipeline: dict,
    target: str,
    parent: dict,
    batch: pd.DataFrame,
    evidence: Path,
    repairs: list,
    *,
    source_deferrals: list | None = None,
) -> dict:
    """完整审阅同源展示数据，历史修订写入唯一标准源及其差异审计。"""
    from qrs.data.sources.benchmark import _sessions

    feed_id = pipeline_feed_id(pipeline["pipeline_id"], pipeline["source_id"])
    definition = get_feed(feed_id)
    registry = DataIndex(settings)
    manifest = read_json(Path(parent["path"]) / "manifest.json")
    if pipeline["pipeline_id"] not in {"benchmark", "cn", "us", "commodities"}:
        raise ValueError("历史修订自动发布仅允许明确的只读展示消费")
    batch = validate_batch(definition, batch, definition.contract())
    before = _display_parent(registry, feed_id, parent, manifest["symbols"])
    if pd.api.types.is_datetime64_any_dtype(before.date):
        batch["date"] = pd.to_datetime(batch.date).astype(before.date.dtype)
    elif isinstance(before.date.iloc[0], str):
        batch["date"] = pd.to_datetime(batch.date).dt.strftime("%Y-%m-%d")
    else:
        raise ValueError("展示源日期字段未声明可兼容的实际表示")
    from qrs.data.assets.canonical_schema import coerce_ohlcv_frame

    before = coerce_ohlcv_frame(before, definition)
    batch = coerce_ohlcv_frame(batch, definition)
    if "provider_used" in batch and "provider_used" not in before:
        before["provider_used"] = definition.provider
    keys = list(definition.key_columns)
    removed = before.set_index(keys).index.difference(batch.set_index(keys).index)
    if len(removed):
        raise ValueError(f"展示重建丢失{len(removed)}条已发布历史事实")
    dataset = pipeline["dataset_key"].split(":", 1)[1]
    catalog = load_benchmark_catalog(settings, dataset)
    if set(batch.symbol) != {item.benchmark_id for item in catalog.benchmarks}:
        raise ValueError("展示重建未覆盖完整目录成员")
    coverage = []
    freshness = {}
    boundaries = []
    end = (date.fromisoformat(target) + timedelta(days=1)).isoformat()
    for item in catalog.benchmarks:
        expected = sorted(
            _sessions(item.calendar, parent["start"], end, item.known_market_closures)
        )
        observed = set(
            pd.to_datetime(
                batch.loc[batch.symbol.eq(item.benchmark_id), "date"]
            ).dt.strftime("%Y-%m-%d")
        )
        lag = item.freshness_lag_sessions
        if lag < 0 or len(expected) <= lag:
            raise ValueError(f"{item.benchmark_id}展示目录允许延迟超出有效日期范围")
        required = expected[:-lag] if lag else expected
        missing = sorted(set(required) - observed)
        internal_missing = sorted(
            day for day in expected if day < max(observed) and day not in observed
        )
        if missing or internal_missing:
            gaps = sorted(set(missing + internal_missing))[:5]
            raise ValueError(f"{item.benchmark_id}展示重建缺少交易日：{gaps}")
        provider = (
            str(batch.loc[batch.symbol.eq(item.benchmark_id), "provider_used"].iloc[0])
            if "provider_used" in batch
            else definition.provider
        )
        freshness[item.benchmark_id] = {
            "target_date": expected[-1],
            "actual_date": max(observed),
            "lag_sessions": sum(day > max(observed) for day in expected),
            "status": "current" if max(observed) >= expected[-1] else "deferred",
            "provider_used": provider,
        }
        previous_provider = (
            str(
                before.loc[before.symbol.eq(item.benchmark_id), "provider_used"].iloc[0]
            )
            if "provider_used" in before
            else definition.provider
        )
        if provider != previous_provider:
            boundaries.append(
                {
                    "symbol": item.benchmark_id,
                    "from_provider": previous_provider,
                    "to_provider": provider,
                    "scope": "whole_series_replacement",
                    "parent_revision": parent["revision"],
                }
            )
        coverage.append(
            {
                "symbol": item.benchmark_id,
                "last": max(observed),
                "required_last": required[-1],
                "target_last": expected[-1],
                "allowed_trailing_sessions": lag,
                "missing_trailing_sessions": [
                    day for day in expected if day > max(observed)
                ],
            }
        )
    _, overlap, changes = _merge_rows(before, batch, keys)
    review = evidence / "display-review.json"
    unused_ohlc = []
    if definition.data_kind == "benchmark_series":
        bad = batch.high.lt(batch[["open", "low", "close"]].max(axis=1)) | batch.low.gt(
            batch[["open", "high", "close"]].min(axis=1)
        )
        unused_ohlc = json.loads(
            batch.loc[bad, ["symbol", "date", "open", "high", "low", "close"]].to_json(
                orient="records", date_format="iso"
            )
        )
    write_json(
        review,
        {
            "status": "passed",
            "feed_id": feed_id,
            "parent_revision": parent["revision"],
            "parent_manifest_sha256": parent["manifest_sha256"],
            "target": target,
            "scope": "readonly_display",
            "overlap_rows": overlap,
            "coverage": coverage,
            "repairs": repairs,
            "source_deferrals": source_deferrals or [],
            "non_consumed_ohlc_anomalies": unused_ohlc,
            "changes": json.loads(
                pd.Series(changes, dtype=object).to_json(
                    orient="values", date_format="iso"
                )
            ),
        },
    )
    result = merge_feed(
        settings,
        feed_id,
        batch,
        definition.contract(),
        registry=registry,
        accept_historical_revision=True,
        eligibility="exploration",
        expected_parent_revision=parent["revision"],
        display_metadata={
            "symbol_freshness": freshness,
            "provider_boundaries": boundaries,
        },
        source_refs=[
            {
                "source_id": definition.provider,
                "review": str(review),
                "review_sha256": sha256_file(review),
                "target": target,
            }
        ],
    )
    return {
        "feed_id": feed_id,
        "feed_revision": result["revision"],
        "review_path": str(review),
        "review_sha256": sha256_file(review),
        "historical_changes": len(changes),
        "reused_bytes": result.get("reused_bytes", 0),
    }


def covered_sessions(frames, symbols, provider):
    """核对目录成员、真实来源及必需字段，返回共同具备完整日线的日期。"""
    if not symbols or set(frames) != set(symbols):
        raise ValueError("已发布分区与看盘目录成员不一致")
    dates = []
    for frame in frames.values():
        required = ["open", "high", "low", "close", "volume"]
        if not set(required + ["date"]) <= set(frame.columns):
            raise ValueError("看盘日线缺少必要字段")
        if frame.date.duplicated().any():
            raise ValueError("看盘日线含重复日期")
        required += [
            key for key in ("available_at", "timestamp", "adjclose") if key in frame
        ]
        complete = frame[required].notna().all(axis=1)
        if "provider_used" in frame:
            complete &= frame["provider_used"].eq(provider)
        dates.append(set(frame.loc[complete, "date"]))
    return set.intersection(*dates)


def watch_sessions(dates, market, settings):
    """仅当天与上一交易日均有完整同源日线时才具备展示资格。"""
    from itertools import pairwise

    from .market_watch import WatchCalendar

    if not dates:
        return ()
    calendar = WatchCalendar(market, settings, first=min(dates))
    expected = [
        day.date().isoformat()
        for day in calendar.calendar.sessions_in_range(min(dates), max(dates))
        if day.date().isoformat() not in calendar.excluded
    ]
    return tuple(
        day for prior, day in pairwise(expected) if prior in dates and day in dates
    )
