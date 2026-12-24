"""维护跨市场基准库，并把上游 Yahoo 行情发布为独立 Dataset。

目录配置使用稳定 benchmark_id 描述基准语义，上游 ticker 只是可替换的采集实现。
下载器逐项按当地时区请求、保存复权行情、生成内容版本；审计器再按各自交易日历
检查文件完整性和日期覆盖，只有通过审计的 revision 才能供查询层展示。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import numpy as np
import pandas as pd
import requests
from pydantic import BaseModel, ConfigDict, Field

from qrs.config import Settings
from qrs.data.assets.access import authorization_scope
from qrs.data.assets.contracts import (
    DatasetDownloadRequest,
    DatasetRef,
    DatasetSubsetRequest,
    DatasetUpdateRequest,
    DataSourceDefinition,
)
from qrs.data.assets.paths import resolve_dataset
from qrs.data.quality.audit import audit_file
from qrs.data.quality.audit_status import AuditStatus
from qrs.data.sources.multi.yahoo.daily import (
    USER_AGENT,
    YahooHistoryRevision,
    YahooPartialDailyError,
    _fetch_frame,
    _validate_overlap,
    parse_date,
    safe_filename,
    sha256_file,
    validate_dataset_id,
    validate_frame,
)
from qrs.data.transport.download_transport import download_session
from qrs.data.transport.provider_transport import credentials, safe_error
from qrs.io import read_json, read_yaml, write_json

from .base import DataSourceAdapter

CATALOG_PATH = Path("configs/data/benchmark-library.yaml")
CORE_DATASET_ID = "core-global-benchmarks-1d-5y"
VOLUME_REVISION_POLICY = "core_adjclose_nonnegative_integer_v1"
MAX_EXACT_VOLUME = 2**53 - 1


VOLUME_POLICIES = {
    CORE_DATASET_ID: VOLUME_REVISION_POLICY,
    "us-market-watch-1d": "watch_close_nonnegative_integer_v1",
    "commodity-market-watch-1d": "watch_close_nonnegative_integer_v1",
}


class BenchmarkUpstreamUnavailable(RuntimeError):
    """表示供应商暂缺完整行情，允许常驻维护稍后重新请求。"""


def _is_temporary_upstream_failure(exc: Exception) -> bool:
    """只接纳网络暂缺、空行情及缺失收盘，保留配置和结构错误的失败边界。"""
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return True
    if isinstance(exc.__cause__, requests.RequestException) and not isinstance(
        exc.__cause__, (requests.ConnectionError, requests.Timeout)
    ):
        return False
    message = str(exc)
    if isinstance(exc, YahooPartialDailyError) and isinstance(exc.__cause__, Exception):
        return _is_temporary_upstream_failure(exc.__cause__)
    return isinstance(exc, RuntimeError) and any(
        marker in message
        for marker in (
            "Yahoo 请求在 ",
            "没有返回日线",
            "含空值:",
            "单日收盘修复没有唯一同日行情",
            "无法取得小时线修复数据",
            "小时线含空值",
        )
    )


class _StrictModel(BaseModel):
    """拒绝基准目录中的未知字段。"""

    model_config = ConfigDict(extra="forbid")


class BenchmarkDefinition(_StrictModel):
    """描述一个稳定基准及其当前上游代理。"""

    benchmark_id: str
    name: str
    upstream_symbol: str
    instrument_name: str
    relationship: Literal[
        "investable_proxy", "spot_reference", "index", "futures_series"
    ]
    quote_unit: str | None = None
    price_precision: int = Field(default=2, ge=0, le=8)
    asset_class: str
    market: str
    calendar: str
    currency: str
    timezone: str
    fallback_providers: tuple[Literal["stooq"], ...] = ()
    freshness_lag_sessions: int = 0
    known_market_closures: list[str] = Field(default_factory=list)

    @classmethod
    def from_manifest(cls, entry: dict[str, Any]) -> BenchmarkDefinition:
        """读取发布时保存的目录字段，旧版本未登记报价单位。"""
        fields = {
            key: entry[key]
            for key in cls.model_fields
            if key not in {"quote_unit", "price_precision", "fallback_providers"}
        }
        for key in ("quote_unit", "price_precision", "fallback_providers"):
            if key in entry:
                fields[key] = entry[key]
        return cls.model_validate(fields)


class BenchmarkCatalog(_StrictModel):
    """描述平台维护的一组基准及统一价格口径。"""

    schema_version: Literal["1.0"]
    dataset_id: str
    price_field: Literal["close", "adjclose"]
    benchmarks: list[BenchmarkDefinition]


def same_benchmark_identity(
    previous: BenchmarkDefinition, current: BenchmarkDefinition
) -> bool:
    """数据身份独立于展示精度；旧版本缺失报价单位时允许明确补充。"""
    before = previous.model_dump(exclude={"price_precision"})
    after = current.model_dump(exclude={"price_precision"})
    if before["quote_unit"] is None:
        before["quote_unit"] = after["quote_unit"]
    return before == after


def load_benchmark_catalog(
    settings: Settings, dataset_id: str | None = None
) -> BenchmarkCatalog:
    """读取并验证仓库内维护的基准目录。"""
    path = settings.config_root.parent / CATALOG_PATH
    core = _cached_catalog(path, _catalog_identity(path))
    if dataset_id is not None and dataset_id != core.dataset_id:
        validate_dataset_id(dataset_id)
        path = settings.config_root / "data/benchmark-library" / f"{dataset_id}.yaml"
    catalog = _cached_catalog(path, _catalog_identity(path))
    if dataset_id is not None and catalog.dataset_id != dataset_id:
        raise ValueError("命名基准目录与请求 Dataset 身份不同")
    return catalog.model_copy(deep=True)


def _catalog_identity(path: Path) -> tuple[int, int, int, int, int]:
    """识别配置原子替换和原地更新，变更后重新校验。"""
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@lru_cache(maxsize=32)
def _cached_catalog(
    path: Path, identity: tuple[int, int, int, int, int]
) -> BenchmarkCatalog:
    """同一份配置只解析和校验一次，失败不会缓存。"""
    catalog = BenchmarkCatalog.model_validate(read_yaml(path))
    if catalog.price_field == "close" and any(
        item.relationship not in {"index", "futures_series"}
        for item in catalog.benchmarks
    ):
        raise ValueError("收盘价格目录当前只支持真实指数与期货序列")
    identifiers = [item.benchmark_id for item in catalog.benchmarks]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("基准目录含重复 benchmark_id")
    calendars = set(xcals.get_calendar_names())
    for item in catalog.benchmarks:
        ZoneInfo(item.timezone)
        if item.calendar not in calendars:
            xcals.get_calendar(item.calendar)
    return catalog


def _load_selection(path: Path) -> list[str]:
    """读取下载清单中的稳定 benchmark_id 并保留声明顺序。"""
    if not path.is_file():
        raise FileNotFoundError(f"基准清单不存在: {path}")
    values = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not values:
        raise ValueError("基准清单为空")
    if len(values) != len(set(values)):
        raise ValueError("基准清单含重复 benchmark_id")
    return values


def _revision(payload: dict[str, object]) -> str:
    """根据目录、请求和文件内容生成稳定 revision。"""
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def _write_repair_evidence(
    temporary: Path,
    benchmark_id: str,
    frame: pd.DataFrame,
    prior: list[dict[str, object]] | None = None,
) -> dict[str, str]:
    """将宽窗与同日窄窗原文保存到不可变版本并返回摘要。"""
    evidence = [*(prior or []), *frame.attrs.get("partial_repair_evidence", [])]
    if not evidence:
        return {}
    path = (
        temporary
        / "raw"
        / safe_filename(benchmark_id).replace(".csv.gz", ".repair.json")
    )
    write_json(path, evidence)
    return {
        "repair_evidence_file": str(path.relative_to(temporary)),
        "repair_evidence_sha256": sha256_file(path),
    }


def _read_repair_evidence(base: Path, entry: dict[str, Any]) -> list[dict[str, object]]:
    """核验基础版本原文摘要，并为新版本继承可复核证据。"""
    filename = entry.get("repair_evidence_file")
    if filename is None:
        return []
    path = (base / filename).resolve()
    if (
        not path.is_relative_to(base)
        or not path.is_file()
        or sha256_file(path) != entry.get("repair_evidence_sha256")
    ):
        raise RuntimeError(f"修复原文路径或摘要不一致: {entry['benchmark_id']}")
    evidence = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(evidence, list) or not all(
        isinstance(row, dict) for row in evidence
    ):
        raise RuntimeError(f"修复原文结构异常: {entry['benchmark_id']}")
    return evidence


def validate_update_request_evidence(dataset: Path, manifest: dict[str, Any]) -> None:
    """核对新版增量请求表和修复证据；旧版无该字段时保留原格式。"""
    name = manifest.get("update_request_evidence_file")
    digest = manifest.get("update_request_evidence_sha256")
    if name is None and digest is None:
        if manifest.get("volume_revision_policy") is not None:
            raise ValueError("成交量修订版本缺少增量请求证据")
        return
    if name != "request_evidence/request.json" or not isinstance(digest, str):
        raise ValueError("基准增量请求证据引用不完整")
    root = dataset.resolve()
    evidence_root = (root / "request_evidence").resolve()
    if not evidence_root.is_relative_to(root):
        raise ValueError("基准增量请求证据目录逃逸当前版本")

    def checked_file(relative: str, expected_sha256: str) -> Path:
        """只读取当前版本请求证据目录内的文件并核对摘要。"""
        path = (root / relative).resolve()
        if (
            not path.is_relative_to(evidence_root)
            or not path.is_file()
            or sha256_file(path) != expected_sha256
        ):
            raise RuntimeError(f"基准增量请求证据文件或摘要不一致: {relative}")
        return path

    evidence = read_json(checked_file(name, digest))
    request = evidence.get("request")
    if (
        evidence.get("source_id") != manifest.get("source_id")
        or evidence.get("dataset_id") != manifest.get("dataset_id")
        or evidence.get("base_revision") != manifest.get("parent_revision")
        or evidence.get("parent_manifest_sha256")
        != manifest.get("parent_manifest_sha256")
        or evidence.get("overlap_start") != manifest.get("overlap_start")
        or not isinstance(request, dict)
        or request.get("dataset_id") != manifest.get("dataset_id")
        or request.get("base_revision") != manifest.get("parent_revision")
        or request.get("end_exclusive")
        != manifest.get("request", {}).get("end_exclusive")
        or request.get("overlap_days") != manifest.get("overlap_days")
    ):
        raise ValueError("基准增量请求证据与版本身份或日期不一致")
    entries = evidence.get("files")
    manifests = manifest.get("files")
    if not isinstance(entries, list) or not isinstance(manifests, list):
        raise ValueError("基准增量请求证据文件清单缺失")
    definitions = {row["benchmark_id"]: row for row in manifests}
    policy = evidence.get("volume_revision_policy")
    if policy != manifest.get("volume_revision_policy"):
        raise ValueError("成交量修订规则与版本清单不一致")
    if policy is not None and (
        policy != VOLUME_POLICIES.get(manifest.get("dataset_id"))
        or manifest.get("request", {}).get("price_field") != "adjclose"
        or any(row.get("price_field") != "adjclose" for row in manifests)
    ):
        raise ValueError("成交量修订规则与数据目录不符")
    if len(entries) != len(definitions) or {
        row.get("benchmark_id") for row in entries
    } != set(definitions):
        raise ValueError("基准增量请求证据成员不完整或重复")
    requests = evidence.get("requests")
    if not isinstance(requests, list) or len(requests) != len(definitions):
        raise ValueError("基准增量请求起止记录不完整")
    query_by_id = {row.get("benchmark_id"): row for row in requests}
    if len(query_by_id) != len(definitions) or set(query_by_id) != set(definitions):
        raise ValueError("基准增量请求起止记录成员不一致")
    for entry in entries:
        identifier = entry["benchmark_id"]
        if entry.get("upstream_symbol") != definitions[identifier]["upstream_symbol"]:
            raise ValueError(f"基准增量请求证券身份不一致: {identifier}")
        query = query_by_id[identifier]
        timezone = definitions[identifier]["timezone"]
        if (
            query.get("upstream_symbol") != entry["upstream_symbol"]
            or query.get("start_epoch")
            != int(pd.Timestamp(evidence["overlap_start"], tz=timezone).timestamp())
            or query.get("end_epoch")
            != int(pd.Timestamp(request["end_exclusive"], tz=timezone).timestamp())
        ):
            raise ValueError(f"基准增量请求起止或证券身份不一致: {identifier}")
        frame = pd.read_csv(checked_file(entry["file"], entry["sha256"]))
        repairs = read_json(
            checked_file(entry["repair_evidence_file"], entry["repair_evidence_sha256"])
        )
        if (
            not isinstance(repairs.get("repaired_daily_rows"), list)
            or not isinstance(repairs.get("partial_repair_evidence"), list)
            or len(frame) != entry.get("rows")
            or frame.empty
            or set(frame["symbol"].astype(str)) != {identifier}
            or frame["date"].duplicated().any()
            or not frame["date"]
            .between(
                evidence["overlap_start"],
                request["end_exclusive"],
                inclusive="left",
            )
            .all()
        ):
            raise ValueError(f"基准增量请求返回表或修复证据不完整: {identifier}")
        if policy is not None:
            prior = pd.read_csv(
                checked_file(entry["base_overlap_file"], entry["base_overlap_sha256"]),
                parse_dates=["date"],
            )
            prior = validate_frame(prior, identifier, enforce_ohlc=False)
            if (
                prior.empty
                or set(prior["symbol"].astype(str)) != {identifier}
                or not (prior["date"] >= pd.Timestamp(evidence["overlap_start"])).all()
            ):
                raise ValueError(f"成交量修订父窗口不完整: {identifier}")
            reconciled, multiplier = reconcile_benchmark(
                identifier,
                prior,
                frame,
                pd.Timestamp(evidence["overlap_start"]),
                allow_volume_revision=True,
            )
            if entry.get("volume_revisions") != reconciled.attrs[
                "volume_revisions"
            ] or not np.isclose(
                multiplier,
                definitions[identifier]["adjustment_multiplier"],
                rtol=1e-12,
                atol=1e-12,
            ):
                raise ValueError(f"成交量修订明细或复权倍率不一致: {identifier}")
            published_path = (root / definitions[identifier]["file"]).resolve()
            if not published_path.is_relative_to(root):
                raise ValueError(f"基准发布文件路径越界: {identifier}")
            published = pd.read_csv(published_path, parse_dates=["date"])
            published = published.loc[
                published["date"] >= pd.Timestamp(evidence["overlap_start"])
            ].reset_index(drop=True)
            if not published["date"].equals(reconciled["date"]) or not np.array_equal(
                published["volume"], reconciled["volume"]
            ):
                raise ValueError(f"发布成交量与请求返回表不一致: {identifier}")


def _sessions(
    calendar_name: str,
    start: str,
    end_exclusive: str,
    known_market_closures: list[str],
) -> set[str]:
    """按指定交易日历生成半开区间内的有效日期。"""
    calendar = xcals.get_calendar(calendar_name)
    end = pd.Timestamp(end_exclusive) - pd.Timedelta(days=1)
    sessions = calendar.sessions_in_range(pd.Timestamp(start), end)
    return {
        session.date().isoformat()
        for session in sessions
        if session.date().isoformat() not in known_market_closures
    }


def reconcile_benchmark(
    symbol: str,
    old: pd.DataFrame,
    refreshed: pd.DataFrame,
    overlap_start: pd.Timestamp,
    *,
    allow_volume_revision: bool = False,
) -> tuple[pd.DataFrame, float]:
    """严格核对重叠日期、公司行动及复权倍率，再衔接历史前缀。"""
    refreshed = validate_frame(refreshed, symbol, enforce_ohlc=False)
    numeric = refreshed.select_dtypes(include="number")
    if not np.isfinite(numeric.to_numpy()).all():
        raise RuntimeError(f"{symbol} 更新行情含非有限数值")
    overlap = old.loc[old["date"] >= overlap_start].copy()
    if overlap.empty or refreshed.empty:
        raise RuntimeError(f"{symbol} 增量窗口没有重叠行情")
    if refreshed.duplicated(["symbol", "date"]).any():
        raise RuntimeError(f"{symbol} 更新行情含重复主键")
    if allow_volume_revision:
        for frame in (overlap, refreshed):
            volume = frame["volume"].to_numpy(dtype=float)
            if not (
                np.isfinite(volume).all()
                and (volume >= 0).all()
                and (volume <= MAX_EXACT_VOLUME).all()
                and (volume == np.floor(volume)).all()
            ):
                raise RuntimeError(
                    f"{symbol} 成交量必须是有限非负整数，"
                    f"且不超过可精确表示上限 {MAX_EXACT_VOLUME}"
                )
    multiplier = _validate_overlap(
        symbol, overlap, refreshed, allow_volume_revision=allow_volume_revision
    )
    joined = overlap.merge(refreshed, on=["symbol", "date"], suffixes=("_old", "_new"))
    prefix = old.loc[old["date"] < overlap_start].copy()
    prefix["adjclose"] *= multiplier
    combined = (
        pd.concat([prefix, refreshed], ignore_index=True)
        .sort_values("date")
        .reset_index(drop=True)
    )
    combined.attrs["volume_revisions"] = (
        [
            {
                "date": pd.Timestamp(row["date"]).date().isoformat(),
                "old_volume": int(row["volume_old"]),
                "new_volume": int(row["volume_new"]),
            }
            for row in joined.loc[joined["volume_old"] != joined["volume_new"]]
            .sort_values("date")
            .to_dict("records")
        ]
        if allow_volume_revision
        else []
    )
    return combined, multiplier


class BenchmarkLibraryAdapter(DataSourceAdapter):
    """提供平台基准库的下载、审计与版本验证。"""

    definition = DataSourceDefinition(
        source_id="benchmark_library",
        name="平台基准库",
        description="集中维护跨市场基准、可交易代理、币种、交易日历与收益口径。",
        markets=[
            "us_equity",
            "cn_equity",
            "hk_equity",
            "global_crypto",
            "commodity_futures",
        ],
        frequencies=["1d"],
        supports_incremental_update=True,
        update_description="按当地时区获取重叠窗口，校验复权并审计；基础版本可省略。",
    )

    def download(
        self, settings: Settings, request: DatasetDownloadRequest
    ) -> tuple[Path, dict[str, Any]]:
        """从目录指定的上游代码创建一份完整且不可变的基准快照。"""
        validate_dataset_id(request.dataset_id)
        catalog = load_benchmark_catalog(settings, request.dataset_id)
        if catalog.price_field != "adjclose":
            raise ValueError("该快照采集器只支持 adjclose，价格指数请经标准源按需准备")
        if request.dataset_id != catalog.dataset_id:
            raise ValueError(
                f"benchmark_library 的 dataset_id 必须是 {catalog.dataset_id}"
            )
        selected_ids = _load_selection(Path(request.symbols_path))
        definitions = {item.benchmark_id: item for item in catalog.benchmarks}
        unknown = sorted(set(selected_ids) - definitions.keys())
        if unknown:
            raise ValueError(f"基准目录中不存在: {unknown}")
        missing = sorted(definitions.keys() - set(selected_ids))
        if missing:
            raise ValueError(f"核心基准下载必须完整，清单缺少: {missing}")

        start = parse_date(request.start.isoformat(), "start")
        end = parse_date(request.end_exclusive.isoformat(), "end_exclusive")
        dataset_root = (
            settings.data_sources_root
            / self.definition.source_id
            / "datasets"
            / request.dataset_id
            / "revisions"
        )
        dataset_root.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".download-", dir=dataset_root))
        session = download_session()
        session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        entries: list[dict[str, object]] = []
        try:
            raw_dir = temporary / "raw"
            raw_dir.mkdir()
            for position, benchmark_id in enumerate(selected_ids, start=1):
                item = definitions[benchmark_id]
                timezone = item.timezone
                frame = _fetch_frame(
                    session,
                    item.upstream_symbol,
                    int(start.tz_localize(timezone).timestamp()),
                    int(end.tz_localize(timezone).timestamp()),
                    max_attempts=request.max_attempts,
                    timeout=request.timeout,
                    enforce_ohlc=False,
                )
                frame = frame.loc[
                    (frame["date"].dt.date >= request.start)
                    & (frame["date"].dt.date < request.end_exclusive)
                ].reset_index(drop=True)
                if frame.empty:
                    raise RuntimeError(f"{benchmark_id} 在请求区间内没有行情")
                invalid_ohlc = (
                    frame["high"] < frame[["open", "close", "low"]].max(axis=1)
                ) | (frame["low"] > frame[["open", "close", "high"]].min(axis=1))
                frame["symbol"] = benchmark_id
                path = raw_dir / safe_filename(benchmark_id)
                frame.to_csv(
                    path,
                    index=False,
                    date_format="%Y-%m-%d",
                    compression={"method": "gzip", "compresslevel": 6, "mtime": 0},
                )
                entries.append(
                    {
                        **item.model_dump(mode="json", exclude_none=True),
                        "price_field": catalog.price_field,
                        "file": str(path.relative_to(temporary)),
                        "rows": len(frame),
                        "first_date": frame["date"].min().date().isoformat(),
                        "last_date": frame["date"].max().date().isoformat(),
                        "sha256": sha256_file(path),
                        "repairs": frame.attrs.get("repaired_daily_rows", []),
                        **_write_repair_evidence(temporary, benchmark_id, frame),
                        "raw_ohlc_warning_count": int(invalid_ohlc.sum()),
                    }
                )
                print(
                    f"[{position}/{len(selected_ids)}] {benchmark_id} "
                    f"({item.upstream_symbol}): {len(frame)} rows",
                    flush=True,
                )
                if position < len(selected_ids):
                    time.sleep(request.request_interval)

            identity: dict[str, object] = {
                "source_id": self.definition.source_id,
                "upstream_source_id": "yahoo_finance",
                "dataset_id": request.dataset_id,
                "source_adapter": "benchmark_library_yahoo_v1",
                "catalog_schema_version": catalog.schema_version,
                "request": {
                    "start_inclusive": request.start.isoformat(),
                    "end_exclusive": request.end_exclusive.isoformat(),
                    "interval": request.frequency,
                    "price_field": catalog.price_field,
                },
                "symbols": selected_ids,
                "files": entries,
            }
            identity["authorization_scope"] = authorization_scope(
                settings, f"native:benchmark_library/{request.dataset_id}"
            )
            revision = _revision(identity)
            final = dataset_root / revision
            if final.exists():
                raise FileExistsError(
                    f"相同 Dataset revision 已存在，拒绝覆盖: {final}"
                )
            manifest: dict[str, Any] = {
                "schema_version": "1.0",
                **identity,
                "revision": revision,
                "created_at": datetime.now(UTC).isoformat(),
                "symbol_count": len(selected_ids),
                "quality_status": "pending",
                "parent_revision": None,
                "update_mode": "initial_full_download",
            }
            write_json(temporary / "manifest.json", manifest)
            temporary.rename(final)
            return final, manifest
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

    def audit(self, dataset_path: Path) -> dict[str, Any]:
        """按每个基准自己的交易日历审计文件并原子保存报告。"""
        dataset = dataset_path.expanduser().resolve()
        manifest = read_json(dataset / "manifest.json")
        validate_update_request_evidence(dataset, manifest)
        entries = manifest.get("files")
        if not isinstance(entries, list) or len(entries) != int(
            manifest.get("symbol_count", -1)
        ):
            raise RuntimeError("manifest 的 files 与 symbol_count 不一致")
        request = manifest["request"]
        for entry in entries:
            _read_repair_evidence(dataset, entry)
        results = [
            audit_file(
                dataset,
                {**entry, "symbol": entry["benchmark_id"]},
                _sessions(
                    str(entry["calendar"]),
                    str(request["start_inclusive"]),
                    str(request["end_exclusive"]),
                    [str(value) for value in entry["known_market_closures"]],
                ),
                enforce_ohlc=manifest.get("upstream_source_id") == "eastmoney",
                corporate_actions=manifest.get("upstream_source_id") != "eastmoney",
                allowed_trailing_sessions=int(entry["freshness_lag_sessions"]),
            )
            for entry in entries
        ]
        failed = [result for result in results if result["errors"]]
        report: dict[str, Any] = {
            "schema_version": "1.0",
            "dataset_id": manifest["dataset_id"],
            "revision": manifest["revision"],
            "status": AuditStatus.PASSED if not failed else AuditStatus.FAILED,
            "symbol_count": len(results),
            "checked_file_count": len(results),
            "symbols_with_issues": len(failed),
            "issues": failed,
            "symbols": results,
        }
        write_json(dataset / "quality_report.json", report)
        return report

    def update(
        self, settings: Settings, request: DatasetUpdateRequest
    ) -> tuple[Path, dict[str, Any]]:
        """逐基准追加新日期，严格衔接复权历史并发布独立可审计版本。"""
        catalog = load_benchmark_catalog(settings, request.dataset_id)
        if request.dataset_id != catalog.dataset_id:
            raise ValueError(f"基准 dataset_id 必须是 {catalog.dataset_id}")
        base = resolve_dataset(
            settings,
            self.definition.source_id,
            request.dataset_id,
            request.base_revision,
        )
        manifest = read_json(base / "manifest.json")
        quality = read_json(base / "quality_report.json")
        for payload in [manifest, quality]:
            if (
                payload.get("dataset_id") != request.dataset_id
                or payload.get("revision") != request.base_revision
            ):
                raise ValueError("基础版本身份与请求不一致")
        if (
            manifest.get("source_id") != self.definition.source_id
            or quality.get("status") != "passed"
        ):
            raise ValueError("基础版本必须属于已审计的平台基准库")
        validate_update_request_evidence(base, manifest)
        definitions = {
            item.benchmark_id: item.model_dump(mode="json", exclude_none=True)
            for item in catalog.benchmarks
        }
        if set(manifest["symbols"]) != set(definitions):
            raise ValueError("基准目录成员已变化，请执行完整重建")
        file_ids = [entry["benchmark_id"] for entry in manifest["files"]]
        if len(file_ids) != len(definitions) or set(file_ids) != set(definitions):
            raise ValueError("基础版本缺少完整且唯一的基准文件")
        if manifest.get("upstream_source_id") != "yahoo_finance":
            raise ValueError("基础版本的上游来源无法由当前适配器更新")
        start = pd.Timestamp(manifest["request"]["start_inclusive"])
        old_end = pd.Timestamp(manifest["request"]["end_exclusive"])
        end = pd.Timestamp(request.end_exclusive)
        if end <= old_end:
            raise ValueError("增量 end_exclusive 必须晚于基础版本")
        overlap_start = max(start, old_end - pd.Timedelta(days=request.overlap_days))
        # 按原目录及当地日历校验每个文件，不能使用未核对的父文件。
        for entry in manifest["files"]:
            definition = BenchmarkDefinition.from_manifest(entry)
            if not same_benchmark_identity(
                definition,
                BenchmarkDefinition.model_validate(
                    definitions[definition.benchmark_id]
                ),
            ):
                raise ValueError("基准代理或日历定义已变化，请执行完整重建")
            if sha256_file(base / entry["file"]) != entry["sha256"]:
                raise RuntimeError(f"基础文件摘要不一致: {entry['benchmark_id']}")
            checked = audit_file(
                base,
                {**entry, "symbol": entry["benchmark_id"]},
                _sessions(
                    entry["calendar"],
                    start.date().isoformat(),
                    old_end.date().isoformat(),
                    entry["known_market_closures"],
                ),
                enforce_ohlc=False,
                allowed_trailing_sessions=entry["freshness_lag_sessions"],
            )
            if checked["errors"]:
                raise RuntimeError(
                    f"基础文件校验失败: {entry['benchmark_id']} {checked['errors']}"
                )
            _read_repair_evidence(base, entry)
        temporary = Path(tempfile.mkdtemp(prefix=".update-", dir=base.parent))
        parent_sha256 = sha256_file(base / "manifest.json")
        evidence_root = temporary / "request_evidence"
        evidence_root.mkdir()
        request_evidence: dict[str, Any] = {
            "source_id": self.definition.source_id,
            "dataset_id": request.dataset_id,
            "base_revision": request.base_revision,
            "parent_manifest_sha256": parent_sha256,
            "request": request.model_dump(mode="json"),
            "overlap_start": overlap_start.date().isoformat(),
            "requests": [],
            "files": [],
        }
        allow_volume_revision = (
            request.dataset_id in VOLUME_POLICIES
            and catalog.price_field == "adjclose"
            and manifest.get("request", {}).get("price_field") == "adjclose"
            and all(
                entry.get("price_field") == "adjclose" for entry in manifest["files"]
            )
        )
        if allow_volume_revision:
            request_evidence["volume_revision_policy"] = VOLUME_POLICIES[
                request.dataset_id
            ]
        write_json(evidence_root / "request.json", request_evidence)
        try:
            (temporary / "raw").mkdir()
            entries: list[dict[str, Any]] = []
            with download_session() as session:
                session.headers.update(
                    {"User-Agent": USER_AGENT, "Accept": "application/json"}
                )
                for position, entry in enumerate(manifest["files"], start=1):
                    benchmark_id = str(entry["benchmark_id"])
                    old = pd.read_csv(base / entry["file"], parse_dates=["date"])
                    query_start = int(
                        overlap_start.tz_localize(entry["timezone"]).timestamp()
                    )
                    query_end = int(end.tz_localize(entry["timezone"]).timestamp())
                    request_evidence["requests"].append(
                        {
                            "benchmark_id": benchmark_id,
                            "upstream_symbol": entry["upstream_symbol"],
                            "start_epoch": query_start,
                            "end_epoch": query_end,
                            "started_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    write_json(evidence_root / "request.json", request_evidence)
                    try:
                        refreshed = _fetch_frame(
                            session,
                            entry["upstream_symbol"],
                            query_start,
                            query_end,
                            max_attempts=request.max_attempts,
                            timeout=request.timeout,
                            enforce_ohlc=False,
                        )
                    except (RuntimeError, requests.RequestException) as exc:
                        if isinstance(exc, YahooPartialDailyError):
                            witness = evidence_root / "unavailable-daily.json"
                            write_json(witness, exc.source_evidence)
                            request_evidence["upstream_failure"] = {
                                "benchmark_id": benchmark_id,
                                "upstream_symbol": entry["upstream_symbol"],
                                "date": exc.source_evidence["date"],
                                "missing_fields": exc.source_evidence["missing_fields"],
                                "file": str(witness.relative_to(temporary)),
                                "sha256": sha256_file(witness),
                            }
                            write_json(evidence_root / "request.json", request_evidence)
                        if not _is_temporary_upstream_failure(exc):
                            raise
                        raise BenchmarkUpstreamUnavailable(str(exc)) from exc
                    refreshed = refreshed.loc[
                        (refreshed["date"] >= overlap_start) & (refreshed["date"] < end)
                    ].copy()
                    refreshed["symbol"] = benchmark_id
                    returned = evidence_root / safe_filename(benchmark_id)
                    refreshed.to_csv(
                        returned,
                        index=False,
                        date_format="%Y-%m-%d",
                        compression={"method": "gzip", "compresslevel": 6, "mtime": 0},
                    )
                    repairs = evidence_root / safe_filename(benchmark_id).replace(
                        ".csv.gz", ".repairs.json"
                    )
                    write_json(
                        repairs,
                        {
                            "repaired_daily_rows": refreshed.attrs.get(
                                "repaired_daily_rows", []
                            ),
                            "partial_repair_evidence": refreshed.attrs.get(
                                "partial_repair_evidence", []
                            ),
                        },
                    )
                    request_evidence["files"].append(
                        {
                            "benchmark_id": benchmark_id,
                            "upstream_symbol": entry["upstream_symbol"],
                            "file": str(returned.relative_to(temporary)),
                            "sha256": sha256_file(returned),
                            "rows": len(refreshed),
                            "repair_evidence_file": str(repairs.relative_to(temporary)),
                            "repair_evidence_sha256": sha256_file(repairs),
                            "received_at": datetime.now(UTC).isoformat(),
                        }
                    )
                    returned_entry = request_evidence["files"][-1]
                    if allow_volume_revision:
                        prior = evidence_root / safe_filename(benchmark_id).replace(
                            ".csv.gz", ".base-overlap.csv.gz"
                        )
                        old.loc[old["date"] >= overlap_start].to_csv(
                            prior,
                            index=False,
                            date_format="%Y-%m-%d",
                            compression={
                                "method": "gzip",
                                "compresslevel": 6,
                                "mtime": 0,
                            },
                        )
                        returned_entry.update(
                            base_overlap_file=str(prior.relative_to(temporary)),
                            base_overlap_sha256=sha256_file(prior),
                            volume_revisions=[],
                        )
                    write_json(evidence_root / "request.json", request_evidence)
                    combined, multiplier = reconcile_benchmark(
                        benchmark_id,
                        old,
                        refreshed,
                        overlap_start,
                        allow_volume_revision=allow_volume_revision,
                    )
                    if allow_volume_revision:
                        returned_entry["volume_revisions"] = combined.attrs[
                            "volume_revisions"
                        ]
                        write_json(evidence_root / "request.json", request_evidence)
                        for correction in returned_entry["volume_revisions"]:
                            print(
                                f"{benchmark_id} ({entry['upstream_symbol']}) "
                                f"{correction['date']} 成交量修订: "
                                f"{correction['old_volume']} → "
                                f"{correction['new_volume']}",
                                flush=True,
                            )
                    output = temporary / "raw" / safe_filename(benchmark_id)
                    combined.to_csv(
                        output,
                        index=False,
                        date_format="%Y-%m-%d",
                        compression={"method": "gzip", "compresslevel": 6, "mtime": 0},
                    )
                    entries.append(
                        {
                            **definitions[benchmark_id],
                            "price_field": "adjclose",
                            "file": str(output.relative_to(temporary)),
                            "rows": len(combined),
                            "first_date": combined["date"].min().date().isoformat(),
                            "last_date": combined["date"].max().date().isoformat(),
                            "sha256": sha256_file(output),
                            "repairs": [
                                *entry.get("repairs", []),
                                *refreshed.attrs.get("repaired_daily_rows", []),
                            ],
                            **_write_repair_evidence(
                                temporary,
                                benchmark_id,
                                refreshed,
                                _read_repair_evidence(base, entry),
                            ),
                            "adjustment_multiplier": multiplier,
                            "added_rows": len(combined) - len(old),
                            "retrieved_at": datetime.now(UTC).isoformat(),
                            "upstream_source_id": "yahoo_finance",
                            "raw_ohlc_warning_count": int(
                                (
                                    (
                                        combined["high"]
                                        < combined[["open", "close", "low"]].max(axis=1)
                                    )
                                    | (
                                        combined["low"]
                                        > combined[["open", "close", "high"]].min(
                                            axis=1
                                        )
                                    )
                                ).sum()
                            ),
                        }
                    )
                    print(
                        f"[{position}/{len(manifest['files'])}] {benchmark_id}: "
                        f"+{len(combined) - len(old)} rows",
                        flush=True,
                    )
                    if position < len(manifest["files"]):
                        time.sleep(request.request_interval)
            identity = {
                "source_id": self.definition.source_id,
                "upstream_source_id": "yahoo_finance",
                "dataset_id": request.dataset_id,
                "source_adapter": "benchmark_library_yahoo_v1",
                "catalog_schema_version": catalog.schema_version,
                "request": {
                    **manifest["request"],
                    "end_exclusive": request.end_exclusive.isoformat(),
                },
                "symbols": manifest["symbols"],
                "files": entries,
                "parent_revision": request.base_revision,
                "parent_manifest_sha256": parent_sha256,
                "update_mode": "incremental_overlap_reconciliation",
                "overlap_days": request.overlap_days,
                "overlap_start": overlap_start.date().isoformat(),
                "update_request_evidence_file": "request_evidence/request.json",
                "update_request_evidence_sha256": sha256_file(
                    evidence_root / "request.json"
                ),
            }
            if allow_volume_revision:
                identity["volume_revision_policy"] = VOLUME_POLICIES[request.dataset_id]
            identity["authorization_scope"] = authorization_scope(
                settings, f"native:benchmark_library/{request.dataset_id}"
            )
            revision = _revision(identity)
            new_manifest = {
                "schema_version": "1.0",
                **identity,
                "revision": revision,
                "created_at": datetime.now(UTC).isoformat(),
                "symbol_count": len(entries),
                "quality_status": "pending",
            }
            write_json(temporary / "manifest.json", new_manifest)
            report = self.audit(temporary)
            if report["status"] != "passed":
                errors = [
                    error for issue in report["issues"] for error in issue["errors"]
                ]
                if errors and all(
                    error.startswith(("末次观测后缺少 ", "首末观测之间缺少 "))
                    for error in errors
                ):
                    raise BenchmarkUpstreamUnavailable(
                        f"供应商目标区间交易日不完整: {report['issues']}"
                    )
                raise RuntimeError(f"基准更新审计失败: {report['issues']}")
            final = base.parent / revision
            if final.exists():
                raise FileExistsError(f"相同基准版本已存在: {final}")
            temporary.rename(final)
            return final, new_manifest
        except Exception as exc:
            archive_root = base.parent.parent / "failed_updates"
            archive_root.mkdir(exist_ok=True)
            archive = archive_root / temporary.name.lstrip(".")
            temporary.rename(archive)
            if isinstance(exc, YahooHistoryRevision):
                write_json(
                    archive / "history-revision.json",
                    {
                        "symbol": exc.symbol,
                        "changes": exc.changes,
                        "parent_manifest_sha256": parent_sha256,
                    },
                )
            secrets = credentials(settings)
            proxy = os.environ.get("HTTPS_PROXY", "")
            if proxy:
                secrets["SHARED_PROXY"] = proxy
                password = urlsplit(proxy).password
                if password:
                    secrets["SHARED_PROXY_PASSWORD"] = password
            write_json(
                archive / "failure.json",
                {
                    "status": "failed",
                    "error_type": type(exc).__name__,
                    "message": safe_error(exc, secrets)[:2000],
                    "failed_at": datetime.now(UTC).isoformat(),
                    "source_id": self.definition.source_id,
                    "dataset_id": request.dataset_id,
                    "base_revision": request.base_revision,
                    "parent_manifest_sha256": parent_sha256,
                    "request": request.model_dump(mode="json"),
                    "request_evidence_file": "request_evidence/request.json",
                    "request_evidence_sha256": sha256_file(
                        archive / "request_evidence/request.json"
                    ),
                    "returned_files": request_evidence["files"],
                    "upstream_failure": request_evidence.get("upstream_failure"),
                },
            )
            exc.add_note(f"失败基准更新证据: {archive}")
            exc.evidence_path = str(archive)
            raise

    def subset(
        self, settings: Settings, request: DatasetSubsetRequest
    ) -> tuple[Path, dict[str, Any]]:
        """拒绝拆分核心基准集合，展示端可按 benchmark_id 选择。"""
        raise NotImplementedError("benchmark_library 不发布子集 revision")

    def validate_reference(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, Any]:
        """验证基准 revision、审计状态、标识和日期覆盖。"""
        path = resolve_dataset(
            settings, reference.source_id, reference.dataset_id, reference.revision
        )
        manifest = read_json(path / "manifest.json")
        report = read_json(path / "quality_report.json")
        if report.get("status") != "passed":
            raise RuntimeError("基准 Dataset 质量审计未通过")
        if manifest.get("source_id") != self.definition.source_id:
            raise ValueError("Dataset manifest 的 source_id 与适配器不一致")
        missing = sorted(set(reference.symbols) - set(manifest["symbols"]))
        if missing:
            raise ValueError(f"基准 Dataset 缺少: {missing}")
        request_range = manifest["request"]
        if reference.start.isoformat() < request_range["start_inclusive"]:
            raise ValueError("请求开始日期早于基准 Dataset 覆盖范围")
        if reference.end_exclusive.isoformat() > request_range["end_exclusive"]:
            raise ValueError("请求结束日期晚于基准 Dataset 覆盖范围")
        return manifest

    def load_frames(
        self, settings: Settings, reference: DatasetRef
    ) -> dict[str, pd.DataFrame]:
        """拒绝把展示基准误作 VN.py 交易输入。"""
        raise ValueError("benchmark_library 只服务基准比较，不作为策略交易数据")
