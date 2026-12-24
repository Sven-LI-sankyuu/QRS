"""用冻结的候选排名和标的身份区间复算稀疏分钟获取窗口。"""

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import exchange_calendars as xcals
import pandas as pd

from qrs.config import Settings
from qrs.data.assets.paths import resolve_dataset
from qrs.data.sources.provider_contracts import AlpacaBarWindow, AlpacaWindowBarsQuery
from qrs.io import read_json, sha256_file


def _minute_windows(
    candidates: pd.DataFrame,
    identity_intervals: pd.DataFrame,
    *,
    rank_cap: int,
    observation_sessions: int,
    acquisition_end_exclusive: date,
) -> tuple[list[AlpacaBarWindow], dict[str, Any]]:
    """把逐日排名转为固定交易日观察窗口，并合并同证券相邻区间。"""
    if rank_cap < 1 or observation_sessions < 1:
        raise ValueError("rank_cap 和 observation_sessions 必须为正整数")
    selected = candidates.loc[candidates["rank"].le(rank_cap)].copy()
    if selected.empty:
        raise ValueError("给定排名上限没有候选")
    calendar = xcals.get_calendar("XNYS")
    raw: list[dict[str, Any]] = []
    for row in selected.itertuples(index=False):
        start = pd.Timestamp(row.effective_from).tz_convert("America/New_York").date()
        if start >= acquisition_end_exclusive:
            continue
        start_session = calendar.date_to_session(start, direction="none")
        last_session = calendar.session_offset(start_session, observation_sessions - 1)
        end = min(calendar.next_session(last_session).date(), acquisition_end_exclusive)
        raw.append(
            {
                "instrument_id": str(row.instrument_id),
                "source_symbol": str(row.source_symbol),
                "start": start,
                "end_exclusive": end,
            }
        )
    if not raw:
        raise ValueError("所有候选窗口都在 acquisition_end_exclusive 之后")

    merged: list[dict[str, Any]] = []
    for item in sorted(
        raw,
        key=lambda value: (
            value["source_symbol"],
            value["start"],
            value["end_exclusive"],
            value["instrument_id"],
        ),
    ):
        if (
            merged
            and merged[-1]["source_symbol"] == item["source_symbol"]
            and merged[-1]["instrument_id"] == item["instrument_id"]
            and item["start"] <= merged[-1]["end_exclusive"]
        ):
            merged[-1]["end_exclusive"] = max(
                merged[-1]["end_exclusive"], item["end_exclusive"]
            )
        else:
            merged.append(item.copy())

    intervals = identity_intervals.copy()
    intervals["effective_from"] = pd.to_datetime(intervals["effective_from"]).dt.date
    intervals["effective_to"] = pd.to_datetime(intervals["effective_to"]).dt.date
    for item in merged:
        overlap = intervals.loc[
            intervals["source_symbol"].eq(item["source_symbol"])
            & intervals["effective_from"].lt(item["end_exclusive"])
            & intervals["effective_to"].gt(item["start"])
            & intervals["instrument_id"].notna()
        ]
        conflicting = overlap.loc[overlap["instrument_id"].ne(item["instrument_id"])]
        if not conflicting.empty:
            raise ValueError(f"{item['source_symbol']} 的分钟窗口跨越稳定身份变化")

    windows = [AlpacaBarWindow.model_validate(item) for item in merged]
    active_sessions = sum(
        len(
            calendar.sessions_in_range(
                window.start, window.end_exclusive - timedelta(days=1)
            )
        )
        for window in windows
    )
    summary = {
        "candidate_membership_rows": len(selected),
        "candidate_membership_rows_before_download_end": len(raw),
        "unique_symbols": len({window.source_symbol for window in windows}),
        "unique_instruments": len({window.instrument_id for window in windows}),
        "merged_windows": len(windows),
        "active_symbol_sessions": active_sessions,
        "first_window_start": str(min(window.start for window in windows)),
        "last_window_end_exclusive": str(
            max(window.end_exclusive for window in windows)
        ),
    }
    return windows, summary


def validate_minute_acquisition(
    settings: Settings, query: AlpacaWindowBarsQuery
) -> dict[str, Any]:
    """从候选父版本重算分钟窗口，拒绝手工漂移或父证据变化。"""
    parent = resolve_dataset(
        settings, "derived", query.discovery_dataset_id, query.discovery_revision
    )
    return validate_minute_acquisition_parent(parent, query)


def validate_minute_acquisition_parent(
    parent: Path, query: AlpacaWindowBarsQuery
) -> dict[str, Any]:
    """用已解析的父目录复算分钟窗口，供获取和来源审计共用。"""
    manifest = read_json(parent / "manifest.json")
    report = read_json(parent / "quality_report.json")
    if (
        manifest.get("schema_version") != "ranked-candidates-1.0"
        or manifest.get("dataset_id") != query.discovery_dataset_id
        or manifest.get("revision") != query.discovery_revision
        or report.get("status") != "passed"
        or report.get("manifest_sha256") != query.discovery_manifest_sha256
        or sha256_file(parent / "manifest.json") != query.discovery_manifest_sha256
        or sha256_file(parent / "quality_report.json")
        != query.discovery_quality_report_sha256
    ):
        raise ValueError("分钟获取引用的 排名候选 父证据已经失配")
    expected, summary = _minute_windows(
        pd.read_parquet(parent / "candidates.parquet"),
        pd.read_parquet(parent / "identity_intervals.parquet"),
        rank_cap=query.rank_cap,
        observation_sessions=query.observation_sessions,
        acquisition_end_exclusive=query.acquisition_end_exclusive,
    )
    if expected != query.windows:
        raise ValueError("分钟获取窗口不能由冻结候选和窗口政策复算")
    return summary
