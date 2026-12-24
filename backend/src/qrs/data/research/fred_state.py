"""从精确 FRED 本地版本生成相对价值研究所需的宏观状态。

先按决策时刻筛选历史可知版本，再选最新观察和同日有效收益率对；
期限差过旧或无法配对时保留原因与输入证据，全部计算均可断网复现。
导出是现有来源的研究产物，原始 Dataset Revision 保持不可变。
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Hashable, Mapping
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import exchange_calendars as xcals
import pandas as pd

from qrs.config import Settings
from qrs.data.assets.contracts import FredResearchRef, FredStatePolicy
from qrs.data.assets.paths import resolve_dataset
from qrs.data.sources.us.fred.fred import DEFINITIONS, load_history, select_as_of
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

INPUT_FIELDS = (
    "source_series_id",
    "date",
    "value",
    "source_value",
    "realtime_start",
    "realtime_end",
    "published_at",
    "available_at",
    "retrieved_at",
)


def close_reference(
    dataset_id: str,
    revision: str,
    start: date,
    end_exclusive: date,
    max_age_days: int = 4,
) -> FredResearchRef:
    """生成真实纽约交易日收盘时刻，包含半日市并处理夏令时。"""
    if start >= end_exclusive:
        raise ValueError("研究起点必须早于不包含的结束日期")
    calendar = xcals.get_calendar(
        "XNYS", start=start - timedelta(days=7), end=end_exclusive
    )
    sessions = calendar.sessions_in_range(start, end_exclusive - timedelta(days=1))
    return FredResearchRef(
        dataset_id=dataset_id,
        revision=revision,
        series_ids=list(DEFINITIONS),
        decision_times=[
            calendar.session_close(day).to_pydatetime() for day in sessions
        ],
        state_policy=FredStatePolicy(term_spread_max_age_days=max_age_days),
    )


def _input(row: Mapping[Hashable, Any], number: int) -> dict[str, Any]:
    """保留一条实际输入的数值、观察日、发布版本与可用时间。"""
    return {f"input_{number}_{field}": row[field] for field in INPUT_FIELDS}


def select_states(
    frame: pd.DataFrame, manifest: dict[str, Any], reference: FredResearchRef
) -> pd.DataFrame:
    """逐决策输出原单位状态与期限差，缺失和过旧状态均保留一行。"""
    policy = reference.state_policy
    if policy is None:
        raise ValueError("宏观状态读取必须显式冻结 state_policy")
    for field in (
        "source_id",
        "dataset_id",
        "revision",
        "definition_version",
        "availability_policy",
    ):
        if manifest[field] != getattr(reference, field):
            raise ValueError(f"FRED 状态引用的 {field} 与本地版本不一致")
    records = []
    for decision in reference.decision_times:
        instant = pd.Timestamp(decision).tz_convert("UTC")
        day = instant.tz_convert("America/New_York").date()
        known = select_as_of(frame, manifest, instant, reference.series_ids)
        known = known.loc[known["date"] <= day]
        base = {
            "decision_at": instant,
            "source_id": reference.source_id,
            "dataset_id": reference.dataset_id,
            "revision": reference.revision,
            "definition_version": reference.definition_version,
            "state_definition_version": policy.definition_version,
            "availability_policy": reference.availability_policy,
            "time_precision": "date",
            "published_at": None,
            "publication_evidence": "fred_realtime_start_date",
            "observation_date": None,
            "observation_age_days": None,
            "available_at": None,
            "formula": None,
            "max_observation_age_days": None,
            **{
                f"input_{number}_{field}": None
                for number in (1, 2)
                for field in INPUT_FIELDS
            },
        }
        for series in reference.series_ids:
            rows = known.loc[known["source_series_id"].eq(series)]
            state: dict[str, Any] = {
                **base,
                "feature_key": series,
                "units": DEFINITIONS[series]["units"],
                "value": None,
                "status": "unavailable",
                "reason": "no_known_observation",
            }
            if not rows.empty:
                row = rows.iloc[-1].to_dict()
                observed = row["missing_status"] == "observed"
                state.update(
                    value=row["value"] if observed else None,
                    status="defined" if observed else "provider_missing",
                    reason=None
                    if observed
                    else "latest_observation_is_provider_missing",
                    observation_date=row["date"],
                    observation_age_days=(day - row["date"]).days,
                    available_at=row["available_at"],
                    **_input(row, 1),
                )
            records.append(state)
        observed = known.loc[known["missing_status"].eq("observed")]
        two = observed.loc[observed["source_series_id"].eq("DGS2")].set_index("date")
        ten = observed.loc[observed["source_series_id"].eq("DGS10")].set_index("date")
        common = two.index.intersection(ten.index)
        spread: dict[str, Any] = {
            **base,
            "feature_key": "term_spread_10y_2y",
            "units": "percentage_points",
            "formula": "DGS10 - DGS2",
            "value": None,
            "status": "unavailable",
            "reason": "no_common_observed_date",
            "max_observation_age_days": policy.term_spread_max_age_days,
        }
        if not common.empty:
            observation = max(common)
            left, right = ten.loc[observation].to_dict(), two.loc[observation].to_dict()
            left["date"], right["date"] = observation, observation
            age = (day - observation).days
            fresh = age <= policy.term_spread_max_age_days
            spread.update(
                value=float(left["value"] - right["value"]) if fresh else None,
                status="defined" if fresh else "stale",
                reason=None if fresh else "common_observation_exceeds_max_age",
                observation_date=observation,
                observation_age_days=age,
                available_at=max(left["available_at"], right["available_at"]),
                **_input(left, 1),
                **_input(right, 2),
            )
        records.append(spread)
    result = pd.DataFrame(records)
    for column in ("value", "input_1_value", "input_2_value"):
        result[column] = pd.to_numeric(result[column], errors="raise").astype(float)
    for column in ("observation_age_days", "max_observation_age_days"):
        result[column] = result[column].astype("Int64")
    for column in ("available_at", "input_1_available_at", "input_2_available_at"):
        if column not in result:
            result[column] = None
        result[column] = pd.to_datetime(result[column], utc=True)
    if result.duplicated(["decision_at", "feature_key"]).any():
        raise ValueError("FRED 宏观状态唯一键重复")
    return result


def consume_states(settings: Settings, reference: FredResearchRef) -> pd.DataFrame:
    """读取已审计的来源后生成状态，供 CLI 和研究 Run 共用。"""
    path = resolve_dataset(settings, "fred", reference.dataset_id, reference.revision)
    from qrs.data.assets.reference_access import check_dataset_access

    check_dataset_access(
        settings, "fred", reference.dataset_id, reference.revision, "derive"
    )
    frame, manifest = load_history(path)
    return select_states(frame, manifest, reference)


def coverage(frame: pd.DataFrame, manifest: dict[str, Any]) -> dict[str, Any]:
    """分别报告请求、实际观察、缺失与修订，避免把请求范围当成覆盖。"""
    rows = []
    for series in manifest["request"]["query"]["series_ids"]:
        part = frame.loc[frame["source_series_id"].eq(series)]
        observed = part.loc[part["missing_status"].eq("observed")]
        rows.append(
            {
                "source_series_id": series,
                **DEFINITIONS[series],
                "rows": len(part),
                "observation_count": int(part["date"].nunique()),
                "first_observation": str(part["date"].min()),
                "last_observation": str(part["date"].max()),
                "last_observed_date": None
                if observed.empty
                else str(observed["date"].max()),
                "provider_missing_rows": int(
                    part["missing_status"].eq("provider_missing").sum()
                ),
                "revised_observation_count": int(
                    (part.groupby("date").size() > 1).sum()
                ),
                "first_available_at": None
                if observed.empty
                else observed["available_at"].min().isoformat(),
                "last_available_at": None
                if observed.empty
                else observed["available_at"].max().isoformat(),
            }
        )
    return {
        "source_id": manifest["source_id"],
        "dataset_id": manifest["dataset_id"],
        "revision": manifest["revision"],
        "query": manifest["request"]["query"],
        "definition_version": manifest["definition_version"],
        "availability_policy": manifest["availability_policy"],
        "time_precision": "date",
        "published_at_verified": False,
        "series": rows,
    }


def audit_export(settings: Settings, path: Path) -> dict[str, Any]:
    """从精确来源离线重算导出表，同时核对配方、文件和覆盖报告。"""
    manifest = read_json(path / "manifest.json")
    if manifest["schema_version"] != "fred-state-export-1.0":
        raise ValueError("FRED 状态导出格式不支持")
    if manifest["formula"] != "DGS10 - DGS2":
        raise ValueError("FRED 状态导出公式与定义不一致")
    reference = FredResearchRef.model_validate(manifest["reference"])
    source = resolve_dataset(settings, "fred", reference.dataset_id, reference.revision)
    from qrs.data.assets.reference_access import check_dataset_access

    check_dataset_access(
        settings, "fred", reference.dataset_id, reference.revision, "derive"
    )
    if sha256_file(source / "manifest.json") != manifest["source_manifest_sha256"]:
        raise ValueError("FRED 状态来源摘要改变")
    if len(manifest["files"]) != 2 or {
        entry["path"] for entry in manifest["files"]
    } != {"states.parquet", "coverage.json"}:
        raise ValueError("FRED 状态导出文件清单不一致")
    for entry in manifest["files"]:
        if sha256_file(path / entry["path"]) != entry["sha256"]:
            raise ValueError("FRED 状态文件摘要不一致")
    frame, source_manifest = load_history(source)
    expected = select_states(frame, source_manifest, reference)
    actual = pd.read_parquet(path / "states.parquet")
    pd.testing.assert_frame_equal(actual, expected)
    if len(actual) != manifest["rows"] or read_json(path / "coverage.json") != coverage(
        frame, source_manifest
    ):
        raise ValueError("FRED 状态行数或覆盖不能复算")
    report = {
        "status": "passed",
        "scope": "fred_state_recomputation",
        "manifest_sha256": sha256_file(path / "manifest.json"),
        "rows": len(actual),
        "decision_count": len(reference.decision_times),
        "status_counts": actual.groupby(["feature_key", "status"])
        .size()
        .rename("rows")
        .reset_index()
        .to_dict("records"),
    }
    write_json(path / "quality_report.json", report)
    return report


def export_states(
    settings: Settings, reference: FredResearchRef, output: Path
) -> dict[str, Any]:
    """原子发布可重算的研究导出，拒绝覆盖已有产物或来源 revision。"""
    output = output.expanduser().resolve()
    source = resolve_dataset(settings, "fred", reference.dataset_id, reference.revision)
    from qrs.data.assets.reference_access import check_dataset_access

    check_dataset_access(
        settings, "fred", reference.dataset_id, reference.revision, "derive"
    )
    if (
        output.is_relative_to(settings.data_sources_root)
        and "revisions" in output.relative_to(settings.data_sources_root).parts
    ):
        raise ValueError("研究导出必须位于不可变来源 revision 之外")
    output.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(output.parent / f".{output.name}.lock"):
        if output.exists():
            raise ValueError("状态导出目录已存在，拒绝覆盖")
        staging = Path(tempfile.mkdtemp(prefix=f".{output.name}-", dir=output.parent))
        try:
            frame, manifest = load_history(source)
            states = select_states(frame, manifest, reference)
            states.to_parquet(
                staging / "states.parquet", index=False, compression="zstd"
            )
            write_json(staging / "coverage.json", coverage(frame, manifest))
            write_json(
                staging / "manifest.json",
                {
                    "schema_version": "fred-state-export-1.0",
                    "reference": reference.model_dump(mode="json"),
                    "source_manifest_sha256": sha256_file(source / "manifest.json"),
                    "rows": len(states),
                    "formula": "DGS10 - DGS2",
                    "files": [
                        {"path": name, "sha256": sha256_file(staging / name)}
                        for name in ("states.parquet", "coverage.json")
                    ],
                },
            )
            report = audit_export(settings, staging)
            staging.rename(output)
            return {
                "path": str(output),
                "reference": reference.model_dump(mode="json"),
                "quality_report": report,
            }
        finally:
            if staging.exists():
                shutil.rmtree(staging)
