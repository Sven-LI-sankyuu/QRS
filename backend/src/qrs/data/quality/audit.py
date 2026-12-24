"""审计日线 Dataset 的文件完整性与基础行情质量。

审计核对 manifest 和文件哈希，并检查主键、空值、OHLC、成交量与纽约证券交易所
交易日缺口；公司行动字段按来源声明，未知字段不填造。任何问题均保留失败报告。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import exchange_calendars as xcals
import pandas as pd

from qrs.data.assets.paths import dataset_file
from qrs.data.sources.multi.yahoo.daily import (
    REQUIRED_COLUMNS,
    sha256_file,
    verify_manifest_revision,
)

from .audit_status import AuditStatus


def expected_sessions(start: str, end_exclusive: str) -> set[str]:
    """按请求范围建立日历，返回半开区间交易日，边界留出非交易日定位空间。"""
    end_inclusive = pd.Timestamp(end_exclusive) - pd.Timedelta(days=1)
    calendar = xcals.get_calendar(
        "XNYS",
        start=pd.Timestamp(start) - pd.Timedelta(days=31),
        end=end_inclusive + pd.Timedelta(days=31),
    )
    sessions = calendar.sessions_in_range(pd.Timestamp(start), end_inclusive)
    return {session.date().isoformat() for session in sessions}


def audit_file(
    dataset: Path,
    entry: dict[str, object],
    sessions: set[str],
    *,
    enforce_ohlc: bool = True,
    allowed_trailing_sessions: int = 0,
    corporate_actions: bool = True,
) -> dict[str, object]:
    """核对单个行情文件并返回结构化检查结果。"""
    symbol = str(entry["symbol"])
    errors: list[str] = []
    warnings: list[str] = []
    try:
        path = dataset_file(dataset, str(entry["file"]))
    except (FileNotFoundError, ValueError) as exc:
        return {"symbol": symbol, "errors": [str(exc)]}
    if sha256_file(path) != entry.get("sha256"):
        errors.append("SHA-256 与 manifest 不一致")
    frame = pd.read_csv(path)
    columns = [column for column in frame.columns if column != "available_at"]
    required = REQUIRED_COLUMNS if corporate_actions else REQUIRED_COLUMNS[:8]
    if columns != required:
        errors.append(f"字段不一致: {list(frame.columns)}")
        return {"symbol": symbol, "errors": errors}
    if len(frame) != int(str(entry.get("rows", -1))):
        errors.append("行数与 manifest 不一致")
    if set(frame["symbol"].astype(str)) != {symbol}:
        errors.append("文件内 symbol 与 manifest 不一致")
    frame["date"] = pd.to_datetime(frame["date"], format="%Y-%m-%d", errors="coerce")
    if frame[required].isna().any().any():
        errors.append("存在空值或非法日期")
    duplicates = int(frame.duplicated(["symbol", "date"]).sum())
    if duplicates:
        errors.append(f"存在 {duplicates} 个重复主键")
    numeric = [column for column in required if column not in {"symbol", "date"}]
    frame[numeric] = frame[numeric].apply(pd.to_numeric, errors="coerce")
    if frame[numeric].isna().any().any():
        errors.append("存在无法转换的数值")
    availability_valid = False
    if "available_at" in frame:
        available = pd.to_datetime(frame["available_at"], utc=True, errors="coerce")
        calendar = (
            xcals.get_calendar(
                "XNYS",
                start=pd.Timestamp(min(sessions)) - pd.Timedelta(days=31),
                end=pd.Timestamp(max(sessions)) + pd.Timedelta(days=31),
            )
            if sessions
            else None
        )
        closes = pd.Series(
            [
                calendar.session_close(day)
                if calendar is not None
                and pd.notna(day)
                and day.date().isoformat() in sessions
                else pd.NaT
                for day in frame["date"]
            ],
            dtype="datetime64[ns, UTC]",
        )
        if available.isna().any() or (available < closes).any():
            errors.append("实际 available_at 缺失、非法或早于交易所收盘")
        else:
            availability_valid = True
    if (frame[["open", "high", "low", "close", "adjclose"]] <= 0).any().any():
        errors.append("存在非正价格")
    if (frame["volume"] < 0).any():
        errors.append("存在负成交量")
    invalid_ohlc = (frame["high"] < frame[["open", "close", "low"]].max(axis=1)) | (
        frame["low"] > frame[["open", "close", "high"]].min(axis=1)
    )
    if invalid_ohlc.any():
        message = f"存在 {int(invalid_ohlc.sum())} 行供应商 OHLC 包络异常"
        if enforce_ohlc:
            errors.append(message)
        else:
            warnings.append(message)

    returns = frame["adjclose"].pct_change(fill_method=None)
    extreme_returns = frame.loc[returns.abs() >= 0.5, ["date", "adjclose"]].copy()
    extreme_returns["return"] = returns.loc[extreme_returns.index]
    zero_volume_count = int((frame["volume"] == 0).sum())

    observed = {value.date().isoformat() for value in frame["date"].dropna()}
    first_date = min(observed) if observed else None
    last_date = max(observed) if observed else None
    missing_sessions = (
        sorted(
            date_value
            for date_value in sessions
            if first_date <= date_value <= last_date and date_value not in observed
        )
        if first_date and last_date
        else []
    )
    trailing_sessions = (
        sorted(date_value for date_value in sessions if date_value > last_date)
        if last_date
        else []
    )
    if not observed:
        errors.append("文件没有有效交易日")
    if missing_sessions:
        errors.append(
            f"首末观测之间缺少 {len(missing_sessions)} 个交易日，需要人工核查"
        )
    if trailing_sessions:
        message = (
            f"末次观测后缺少 {len(trailing_sessions)} 个交易日，"
            "需要核查停牌、假期或供应商更新延迟"
        )
        if len(trailing_sessions) > allowed_trailing_sessions:
            errors.append(message)
        else:
            warnings.append(message)
    covered_sessions = (
        len([value for value in sessions if first_date <= value <= last_date])
        if first_date and last_date
        else 0
    )
    return {
        "symbol": symbol,
        "corporate_actions_available": corporate_actions,
        "rows": len(frame),
        "availability_verified": availability_valid,
        "first_date": first_date,
        "last_date": last_date,
        "missing_session_count": len(missing_sessions),
        "missing_session_sample": missing_sessions[:20],
        "trailing_session_count": len(trailing_sessions),
        "trailing_session_sample": trailing_sessions[:20],
        "coverage_ratio": (
            len(observed) / covered_sessions if covered_sessions else 0.0
        ),
        "zero_volume_count": zero_volume_count,
        "extreme_return_count": len(extreme_returns),
        "extreme_return_sample": [
            {
                "date": pd.Timestamp(row["date"]).date().isoformat(),
                "return": float(row["return"]),
            }
            for row in extreme_returns.head(20).to_dict(orient="records")
        ],
        "warnings": warnings,
        "errors": errors,
    }


def audit_dataset(dataset: Path) -> dict[str, object]:
    """审计完整快照、原子写入质量报告并返回报告。"""
    dataset = dataset.expanduser().resolve()
    manifest_path = dataset / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"manifest 不存在: {manifest_path}")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    verify_manifest_revision(manifest)
    request = manifest.get("request", {})
    if not isinstance(request, dict):
        raise TypeError("manifest.request 必须是对象")
    sessions = expected_sessions(
        str(request["start_inclusive"]), str(request["end_exclusive"])
    )
    entries = manifest.get("files")
    if not isinstance(entries, list) or len(entries) != int(
        manifest.get("symbol_count", -1)
    ):
        raise RuntimeError("manifest 的 files 与 symbol_count 不一致")
    results = [audit_file(dataset, entry, sessions) for entry in entries]
    failed = [result for result in results if result["errors"]]
    complete = all("coverage_ratio" in result for result in results)
    report: dict[str, object] = {
        "schema_version": "1.0",
        "source_id": manifest["source_id"],
        "dataset_id": manifest["dataset_id"],
        "revision": manifest["revision"],
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "status": AuditStatus.FAILED if failed else AuditStatus.PASSED,
        "symbol_count": len(results),
        "checked_file_count": len(results),
        "symbols_with_issues": len(failed),
        "availability_verified": all(
            result.get("availability_verified") is True for result in results
        ),
        "coverage_summary": {
            "minimum": min(float(str(result["coverage_ratio"])) for result in results)
            if complete
            else None,
            "median": float(
                pd.Series(
                    [float(str(result["coverage_ratio"])) for result in results]
                ).median()
            )
            if complete
            else None,
            "symbols_with_zero_volume": sum(
                int(str(result["zero_volume_count"])) > 0 for result in results
            )
            if complete
            else None,
            "symbols_with_extreme_returns": sum(
                int(str(result["extreme_return_count"])) > 0 for result in results
            )
            if complete
            else None,
        },
        "issues": failed,
        "symbols": results,
    }
    report_path = dataset / "quality_report.json"
    temporary = report_path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    temporary.replace(report_path)
    return report
