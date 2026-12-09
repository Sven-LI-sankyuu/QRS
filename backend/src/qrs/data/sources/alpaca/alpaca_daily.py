"""把已审计 Alpaca 日线来源压缩为扫描表并生成 Universe 诊断。

构建器保留来源 revision 与当前资产目录原文，把逐证券小文件整理成按年
Parquet，并计算覆盖、价格、流动性和波幅诊断。产物用于候选池设计与探索性
Scanner，不会把当前资产目录声明为历史时点证券主表。
"""

from __future__ import annotations

import gzip
import hashlib
import json
import secrets
import shutil
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from qrs.config import Settings
from qrs.data.assets.paths import resolve_dataset
from qrs.data.pipelines.ingestion import _validated_snapshot
from qrs.data.quality.audit import expected_sessions
from qrs.data.sources.provider_contracts import AlpacaBarsQuery, IngestRequest
from qrs.data.transport.provider_transport import AlpacaHttp, credentials
from qrs.io import read_json, sha256_file, write_json
from qrs.storage.locking import exclusive_lock

SCHEMA_VERSION = "alpaca-daily-discovery-1.0"
PRIMARY_EXCHANGES = {"AMEX", "NASDAQ", "NYSE"}
BAR_COLUMNS = [
    "source_symbol",
    "instrument_id_current",
    "session_date",
    "bar_start",
    "bar_end",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vwap",
    "transactions",
    "retrieved_at",
    "available_at",
]


def _asset_url(endpoint: str) -> str:
    """只允许把 Alpaca 凭据发送到官方交易 API 的资产目录。"""
    parts = urlsplit(endpoint.rstrip("/"))
    if (
        parts.scheme != "https"
        or parts.netloc not in {"paper-api.alpaca.markets", "api.alpaca.markets"}
        or parts.path != "/v2"
        or parts.query
        or parts.fragment
    ):
        raise ValueError("ALPACA_API_ENDPOINT 不是允许的官方 v2 端点")
    return f"{endpoint.rstrip('/')}/assets"


def _fetch_asset_directory(
    settings: Settings, symbols: list[str]
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """获取活跃目录，并逐一补查冻结清单中刚转为非活跃的代码。"""
    values = credentials(settings)
    required = {"ALPACA_API_ENDPOINT", "ALPACA_API_KEY", "ALPACA_API_SECRET"}
    if missing := sorted(required - values.keys()):
        raise ValueError(f"缺少 Alpaca 凭据: {missing}")
    client = AlpacaHttp(
        settings,
        values["ALPACA_API_KEY"],
        values["ALPACA_API_SECRET"],
        timeout=60,
        max_attempts=3,
    )
    try:
        url = _asset_url(values["ALPACA_API_ENDPOINT"])
        payload = client.get_json(
            url,
            {"status": "active", "asset_class": "us_equity"},
        )
        if not isinstance(payload, list) or any(
            not isinstance(row, dict) for row in payload
        ):
            raise ValueError("Alpaca 资产目录不是对象列表")
        active_symbols = {str(row.get("symbol", "")) for row in payload}
        recovered = []
        for symbol in sorted(set(symbols) - active_symbols):
            item = client.get_json(f"{url}/{quote(symbol, safe='')}", {})
            if not isinstance(item, dict) or item.get("symbol") != symbol:
                raise ValueError(f"Alpaca 逐代码资产响应身份不一致: {symbol}")
            recovered.append(item)
    finally:
        client.close()
    return datetime.now(UTC).isoformat(), payload, recovered


def _normalize_assets(
    payload: list[dict[str, Any]],
    recovered: list[dict[str, Any]],
    symbols: list[str],
) -> pd.DataFrame:
    """选择来源请求使用的当前资产，并保留原始分类字段。"""
    selected = set(symbols)
    rows = []
    recovered_symbols = {str(item.get("symbol", "")) for item in recovered}
    for item in [*payload, *recovered]:
        symbol = str(item.get("symbol", ""))
        if symbol not in selected:
            continue
        rows.append(
            {
                "source_symbol": symbol,
                "alpaca_asset_id": str(item.get("id", "")),
                "asset_name": str(item.get("name", "")),
                "exchange": str(item.get("exchange", "")),
                "asset_status": str(item.get("status", "")),
                "asset_capture_method": "point_lookup"
                if symbol in recovered_symbols
                else "active_directory",
                "tradable": bool(item.get("tradable")),
                "fractionable": bool(item.get("fractionable")),
                "marginable": bool(item.get("marginable")),
                "shortable": bool(item.get("shortable")),
                "easy_to_borrow": bool(item.get("easy_to_borrow")),
                "borrow_status": str(item.get("borrow_status") or ""),
                "attributes_json": json.dumps(
                    item.get("attributes") or [],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            }
        )
    result = pd.DataFrame(rows).sort_values("source_symbol").reset_index(drop=True)
    if result.empty or result["source_symbol"].duplicated().any():
        raise ValueError("Alpaca 当前资产目录为空或含重复代码")
    missing = selected - set(result["source_symbol"])
    if missing:
        raise ValueError(f"当前资产目录缺少来源代码，示例: {sorted(missing)[:10]}")
    if set(result["exchange"]) - PRIMARY_EXCHANGES or set(result["asset_status"]) - {
        "active",
        "inactive",
    }:
        raise ValueError("来源代码的当前交易所或状态无法解释")
    return result


def _prepare_bars(frame: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """整理紧凑表字段并再次检查单证券有序唯一键。"""
    if frame.empty:
        return pd.DataFrame(columns=BAR_COLUMNS)
    result = frame.copy()
    if set(result["source_symbol"]) != {symbol}:
        raise ValueError(f"来源块证券身份不一致: {symbol}")
    result["session_date"] = pd.to_datetime(
        result["session_date"], errors="raise"
    ).dt.date
    result.insert(1, "instrument_id_current", f"us_equity:{symbol}")
    result = result[BAR_COLUMNS].sort_values("session_date").reset_index(drop=True)
    if result["session_date"].duplicated().any():
        raise ValueError(f"来源日线日期重复: {symbol}")
    return result


def _diagnose_symbol(
    frame: pd.DataFrame,
    symbol: str,
    expected: list[str],
) -> tuple[dict[str, Any], pd.DataFrame]:
    """计算逐证券覆盖和最新特征，并返回逐日临时候选条件。"""
    if frame.empty:
        return (
            {
                "source_symbol": symbol,
                "rows": 0,
                "first_session": None,
                "last_session": None,
                "leading_missing_sessions": len(expected),
                "internal_missing_sessions": 0,
                "trailing_missing_sessions": 0,
                "latest_close": None,
                "median_dollar_volume_20": None,
                "adr_20": None,
                "return_21": None,
                "return_63": None,
                "latest_provisional_eligible": False,
            },
            pd.DataFrame(
                columns=[
                    "session_date",
                    "price_eligible",
                    "liquidity_eligible",
                    "provisional_eligible",
                ]
            ),
        )
    dates = frame["session_date"].astype(str)
    observed = set(dates)
    first, last = dates.iloc[0], dates.iloc[-1]
    in_span = {day for day in expected if first <= day <= last}
    dollar_volume = frame["close"] * frame["volume"]
    median_dollar = dollar_volume.rolling(20, min_periods=15).median()
    price_eligible = frame["close"].ge(3.0)
    liquidity_eligible = median_dollar.ge(20_000_000.0)
    provisional = price_eligible & liquidity_eligible
    daily = pd.DataFrame(
        {
            "session_date": frame["session_date"].to_numpy(),
            "price_eligible": price_eligible.to_numpy(),
            "liquidity_eligible": liquidity_eligible.to_numpy(),
            "provisional_eligible": provisional.to_numpy(),
        }
    )
    closes = frame["close"].to_numpy(dtype=float)
    adr = frame["high"] / frame["low"] - 1.0
    result = {
        "source_symbol": symbol,
        "rows": len(frame),
        "first_session": first,
        "last_session": last,
        "leading_missing_sessions": sum(day < first for day in expected),
        "internal_missing_sessions": len(in_span - observed),
        "trailing_missing_sessions": sum(day > last for day in expected),
        "latest_close": float(closes[-1]),
        "median_dollar_volume_20": float(median_dollar.iloc[-1])
        if pd.notna(median_dollar.iloc[-1])
        else None,
        "adr_20": float(adr.tail(20).mean()) if len(frame) >= 20 else None,
        "return_21": float(closes[-1] / closes[-22] - 1.0)
        if len(frame) >= 22
        else None,
        "return_63": float(closes[-1] / closes[-64] - 1.0)
        if len(frame) >= 64
        else None,
        "latest_provisional_eligible": bool(provisional.iloc[-1]),
    }
    return result, daily


def _update_counts(counts: dict[str, Counter[str]], daily: pd.DataFrame) -> None:
    """累计每日观察、价格、流动性和临时合格数量。"""
    dates = daily["session_date"].astype(str)
    counts["observed"].update(dates)
    for key in ("price_eligible", "liquidity_eligible", "provisional_eligible"):
        counts[key].update(dates.loc[daily[key]])


def _daily_count_frame(
    expected: list[str], counts: dict[str, Counter[str]]
) -> pd.DataFrame:
    """生成完整交易日日历上的 Universe 规模诊断。"""
    return pd.DataFrame(
        {
            "session_date": pd.to_datetime(expected).date,
            "observed_symbol_count": [counts["observed"][day] for day in expected],
            "price_eligible_count": [counts["price_eligible"][day] for day in expected],
            "liquidity_eligible_count": [
                counts["liquidity_eligible"][day] for day in expected
            ],
            "provisional_eligible_count": [
                counts["provisional_eligible"][day] for day in expected
            ],
        }
    )


def _update_digest(digest: Any, frame: pd.DataFrame) -> None:
    """按稳定列顺序累计逻辑行摘要，独立于 Parquet 编码。"""
    values = pd.util.hash_pandas_object(
        frame[BAR_COLUMNS], index=False, categorize=False
    ).to_numpy(dtype="<u8")
    digest.update(values.tobytes())


def _files(root: Path, names: list[str], rows: dict[str, int]) -> list[dict[str, Any]]:
    """记录派生文件的路径、行数、字节数和摘要。"""
    return [
        {
            "path": name,
            "rows": rows[name],
            "bytes": (root / name).stat().st_size,
            "sha256": sha256_file(root / name),
        }
        for name in names
    ]


def _diagnostic_summary(
    diagnostics: pd.DataFrame, daily: pd.DataFrame, expected_count: int
) -> dict[str, Any]:
    """生成便于人工决定 Universe 的有限汇总。"""
    return {
        "symbol_count": len(diagnostics),
        "expected_session_count": expected_count,
        "full_coverage_symbols": int(diagnostics["rows"].eq(expected_count).sum()),
        "partial_nonempty_symbols": int(
            diagnostics["rows"].between(1, expected_count - 1).sum()
        ),
        "empty_symbols": diagnostics.loc[
            diagnostics["rows"].eq(0), "source_symbol"
        ].tolist(),
        "symbols_with_internal_gaps": int(
            diagnostics["internal_missing_sessions"].gt(0).sum()
        ),
        "latest_provisional_eligible_symbols": int(
            diagnostics["latest_provisional_eligible"].sum()
        ),
        "current_asset_status_counts": {
            str(key): int(value)
            for key, value in sorted(
                diagnostics["asset_status"].value_counts().to_dict().items()
            )
        },
        "point_lookup_symbols": diagnostics.loc[
            diagnostics["asset_capture_method"].eq("point_lookup"), "source_symbol"
        ].tolist(),
        "daily_provisional_eligible": {
            "minimum": int(daily["provisional_eligible_count"].min()),
            "median": float(daily["provisional_eligible_count"].median()),
            "maximum": int(daily["provisional_eligible_count"].max()),
            "latest": int(daily.iloc[-1]["provisional_eligible_count"]),
        },
        "eligibility_definition": {
            "price": "decision-date split-adjusted close >= 3 USD",
            "liquidity": "20-observation median(close * volume) >= 20,000,000 USD",
            "minimum_observations": 15,
            "security_type_filter": "not_applied",
        },
    }


def audit_daily_discovery(settings: Settings, path: Path) -> dict[str, Any]:
    """核对父来源、文件、逻辑行摘要和诊断表内部一致性。"""
    manifest = read_json(path / "manifest.json")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("不是受支持的 Alpaca 日线扫描 Dataset")
    source_ref = manifest["source_snapshot"]
    source = resolve_dataset(
        settings,
        source_ref["source_id"],
        source_ref["dataset_id"],
        source_ref["revision"],
    )
    source_manifest, _ = _validated_snapshot(source)
    if (
        sha256_file(source / "manifest.json") != source_ref["manifest_sha256"]
        or sha256_file(source / "quality_report.json")
        != source_ref["quality_report_sha256"]
    ):
        raise ValueError("父来源 manifest 或质量报告已改变")
    for entry in manifest["files"]:
        file = path / entry["path"]
        if (
            not file.is_file()
            or file.stat().st_size != entry["bytes"]
            or sha256_file(file) != entry["sha256"]
        ):
            raise ValueError(f"派生文件证据不一致: {entry['path']}")

    request = IngestRequest.model_validate(source_manifest["request"])
    query = request.query
    if not isinstance(query, AlpacaBarsQuery):
        raise ValueError("父来源不是 Alpaca 行情")
    expected = sorted(expected_sessions(str(query.start), str(query.end_exclusive)))
    raw_assets = json.loads(gzip.decompress((path / "assets.json.gz").read_bytes()))
    if raw_assets.get("retrieved_at") != manifest["asset_directory"]["retrieved_at"]:
        raise ValueError("资产目录获取时刻不一致")
    expected_assets = _normalize_assets(
        raw_assets.get("active_assets", []),
        raw_assets.get("recovered_assets", []),
        query.symbols,
    )
    actual_assets = pd.read_parquet(path / "assets.parquet")
    pd.testing.assert_frame_equal(actual_assets, expected_assets)

    source_digests = {int(year): hashlib.sha256() for year in manifest["years"]}
    expected_diagnostics = []
    expected_daily_counts = {
        key: Counter()
        for key in (
            "observed",
            "price_eligible",
            "liquidity_eligible",
            "provisional_eligible",
        )
    }
    for entry in source_manifest["entries"]:
        symbol = entry["chunk"]["subject"]
        parquet = next(
            item["path"] for item in entry["files"] if item["path"].endswith(".parquet")
        )
        frame = _prepare_bars(pd.read_parquet(source / parquet), symbol)
        diagnostic, daily_part = _diagnose_symbol(frame, symbol, expected)
        expected_diagnostics.append(diagnostic)
        _update_counts(expected_daily_counts, daily_part)
        years = pd.to_datetime(frame["session_date"]).dt.year
        for year, digest in source_digests.items():
            part = frame.loc[years.eq(year)]
            if not part.empty:
                _update_digest(digest, part)
    expected_digest_by_year = {
        str(year): digest.hexdigest() for year, digest in source_digests.items()
    }
    if expected_digest_by_year != manifest["logical_rows_sha256_by_year"]:
        raise ValueError("紧凑日线逻辑行摘要不能由父来源复算")

    digest_by_year: dict[str, Any] = {}
    rows_by_symbol: Counter[str] = Counter()
    total_rows = 0
    file_entries = {entry["path"]: entry for entry in manifest["files"]}
    for year in manifest["years"]:
        name = f"bars/year={year}.parquet"
        frame = pd.read_parquet(path / name)
        if list(frame.columns) != BAR_COLUMNS:
            raise ValueError(f"{year} 年扫描表字段不一致")
        if frame.duplicated(["source_symbol", "session_date"]).any():
            raise ValueError(f"{year} 年扫描表含重复证券日期")
        if not pd.to_datetime(frame["session_date"]).dt.year.eq(int(year)).all():
            raise ValueError(f"{year} 年扫描表含跨年记录")
        if len(frame) != file_entries[name]["rows"]:
            raise ValueError(f"{year} 年扫描表行数与 manifest 不一致")
        ordered = frame.sort_values(["source_symbol", "session_date"])
        if not ordered.index.equals(frame.index):
            raise ValueError(f"{year} 年扫描表排序不稳定")
        digest = hashlib.sha256()
        _update_digest(digest, frame)
        digest_by_year[str(year)] = digest.hexdigest()
        rows_by_symbol.update(frame["source_symbol"])
        total_rows += len(frame)
    if digest_by_year != manifest["logical_rows_sha256_by_year"]:
        raise ValueError("紧凑日线逻辑行摘要与来源转换不一致")
    if (
        total_rows != manifest["row_count"]
        or total_rows != source_manifest["row_count"]
    ):
        raise ValueError("紧凑日线与父来源总行数不一致")

    diagnostics = pd.read_parquet(path / "universe_diagnostics.parquet")
    assets = actual_assets
    daily = pd.read_parquet(path / "daily_universe_counts.parquet")
    if (
        diagnostics["source_symbol"].duplicated().any()
        or assets["source_symbol"].duplicated().any()
        or daily["session_date"].duplicated().any()
        or set(diagnostics["source_symbol"]) != set(assets["source_symbol"])
    ):
        raise ValueError("资产或 Universe 诊断唯一键不一致")
    recorded_rows = diagnostics.set_index("source_symbol")["rows"].to_dict()
    if recorded_rows != {symbol: rows_by_symbol[symbol] for symbol in recorded_rows}:
        raise ValueError("逐证券覆盖行数与紧凑日线不一致")
    expected_diagnostics_frame = pd.DataFrame(expected_diagnostics).sort_values(
        "source_symbol"
    )
    expected_diagnostics_frame = expected_diagnostics_frame.merge(
        expected_assets, on="source_symbol", how="left", validate="one_to_one"
    )
    expected_daily = _daily_count_frame(expected, expected_daily_counts)
    pd.testing.assert_frame_equal(diagnostics, expected_diagnostics_frame)
    pd.testing.assert_frame_equal(daily, expected_daily)
    summary = read_json(path / "universe_summary.json")
    if summary != _diagnostic_summary(diagnostics, daily, len(expected)):
        raise ValueError("Universe 汇总不能由诊断表复算")
    report = {
        "schema_version": SCHEMA_VERSION,
        "source_id": manifest["source_id"],
        "dataset_id": manifest["dataset_id"],
        "revision": manifest["revision"],
        "manifest_sha256": sha256_file(path / "manifest.json"),
        "status": "passed",
        "scope": "current_snapshot_daily_discovery_integrity",
        "research_ready": False,
        "rows": total_rows,
        "symbols": len(diagnostics),
        "limitations": manifest["limitations"],
    }
    write_json(path / "quality_report.json", report)
    return report


def build_daily_discovery(
    settings: Settings,
    source_dataset_id: str,
    source_revision: str,
    dataset_id: str,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """从精确来源 revision 原子发布紧凑日线和 Universe 诊断。"""
    source = resolve_dataset(settings, "alpaca", source_dataset_id, source_revision)
    source_manifest, _ = _validated_snapshot(source)
    request = IngestRequest.model_validate(source_manifest["request"])
    query = request.query
    if not isinstance(query, AlpacaBarsQuery) or (
        query.interval != "1d" or query.adjustment != "split"
    ):
        raise ValueError("日线扫描构建器只接受 Alpaca SIP 拆股复权日线")
    symbols = query.symbols
    retrieved_at, asset_payload, recovered_assets = _fetch_asset_directory(
        settings, symbols
    )
    assets = _normalize_assets(asset_payload, recovered_assets, symbols)
    expected = sorted(expected_sessions(str(query.start), str(query.end_exclusive)))
    years = list(
        range(query.start.year, (query.end_exclusive - timedelta(days=1)).year + 1)
    )
    revision = f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"
    revisions = (
        settings.data_sources_root / "alpaca" / "datasets" / dataset_id / "revisions"
    )
    revisions.mkdir(parents=True, exist_ok=True)
    final = revisions / revision
    with exclusive_lock(revisions / f".{dataset_id}.lock"):
        if final.exists():
            raise FileExistsError(f"派生 Dataset revision 已存在: {final}")
        staging = Path(tempfile.mkdtemp(prefix=f".{revision}-", dir=revisions))
        writers: dict[int, pq.ParquetWriter] = {}
        buffers: dict[int, list[pd.DataFrame]] = {year: [] for year in years}
        buffer_rows = Counter()
        row_counts = Counter()
        digests = {year: hashlib.sha256() for year in years}
        diagnostics: list[dict[str, Any]] = []
        daily_counts = {
            key: Counter()
            for key in (
                "observed",
                "price_eligible",
                "liquidity_eligible",
                "provisional_eligible",
            )
        }

        def flush(year: int) -> None:
            """把一个年度的有序缓存追加到单一 Parquet 文件。"""
            if not buffers[year]:
                return
            frame = pd.concat(buffers[year], ignore_index=True)
            table = pa.Table.from_pandas(frame, preserve_index=False)
            path = staging / f"bars/year={year}.parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            if year not in writers:
                writers[year] = pq.ParquetWriter(path, table.schema, compression="zstd")
            writers[year].write_table(table, row_group_size=250_000)
            buffers[year].clear()
            buffer_rows[year] = 0

        try:
            for entry in source_manifest["entries"]:
                symbol = entry["chunk"]["subject"]
                frame = _prepare_bars(
                    pd.read_parquet(source / entry["files"][1]["path"]), symbol
                )
                diagnostic, daily = _diagnose_symbol(frame, symbol, expected)
                diagnostics.append(diagnostic)
                _update_counts(daily_counts, daily)
                frame_years = pd.to_datetime(frame["session_date"]).dt.year
                for year in years:
                    part = frame.loc[frame_years.eq(year)]
                    if part.empty:
                        continue
                    _update_digest(digests[year], part)
                    buffers[year].append(part)
                    buffer_rows[year] += len(part)
                    row_counts[f"bars/year={year}.parquet"] += len(part)
                    if buffer_rows[year] >= 250_000:
                        flush(year)
            for year in years:
                flush(year)
            for writer in writers.values():
                writer.close()
            missing_years = set(years) - writers.keys()
            if missing_years:
                raise ValueError(f"扫描表缺少年度分区: {sorted(missing_years)}")

            diagnostics_frame = pd.DataFrame(diagnostics).sort_values("source_symbol")
            diagnostics_frame = diagnostics_frame.merge(
                assets, on="source_symbol", how="left", validate="one_to_one"
            )
            daily_frame = _daily_count_frame(expected, daily_counts)
            assets.to_parquet(
                staging / "assets.parquet", index=False, compression="zstd"
            )
            diagnostics_frame.to_parquet(
                staging / "universe_diagnostics.parquet",
                index=False,
                compression="zstd",
            )
            daily_frame.to_parquet(
                staging / "daily_universe_counts.parquet",
                index=False,
                compression="zstd",
            )
            summary = _diagnostic_summary(diagnostics_frame, daily_frame, len(expected))
            write_json(staging / "universe_summary.json", summary)
            raw = json.dumps(
                {
                    "retrieved_at": retrieved_at,
                    "active_assets": asset_payload,
                    "recovered_assets": recovered_assets,
                },
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            ).encode()
            (staging / "assets.json.gz").write_bytes(gzip.compress(raw, mtime=0))

            static_rows = {
                "assets.parquet": len(assets),
                "universe_diagnostics.parquet": len(diagnostics_frame),
                "daily_universe_counts.parquet": len(daily_frame),
                "universe_summary.json": 1,
                "assets.json.gz": len(asset_payload) + len(recovered_assets),
            }
            rows = {**row_counts, **static_rows}
            names = [f"bars/year={year}.parquet" for year in years] + list(static_rows)
            manifest = {
                "schema_version": SCHEMA_VERSION,
                "source_id": "alpaca",
                "dataset_id": dataset_id,
                "revision": revision,
                "created_at": datetime.now(UTC).isoformat(),
                "data_kind": "equity_daily_discovery",
                "research_ready": False,
                "survivorship_bias": "current_active_directory",
                "price_adjustment": "split",
                "availability_policy": "source_retrieved_at",
                "start": str(query.start),
                "end_exclusive": str(query.end_exclusive),
                "years": years,
                "symbol_count": len(symbols),
                "row_count": sum(row_counts.values()),
                "source_snapshot": {
                    "source_id": "alpaca",
                    "dataset_id": source_dataset_id,
                    "revision": source_revision,
                    "manifest_sha256": sha256_file(source / "manifest.json"),
                    "quality_report_sha256": sha256_file(
                        source / "quality_report.json"
                    ),
                },
                "asset_directory": {
                    "retrieved_at": retrieved_at,
                    "status": "active",
                    "asset_class": "us_equity",
                    "selected_exchanges": sorted(PRIMARY_EXCHANGES),
                    "point_lookup_symbols": sorted(
                        str(item["symbol"]) for item in recovered_assets
                    ),
                },
                "pipeline": {
                    "files": {
                        "alpaca_daily.py": sha256_file(Path(__file__)),
                        "provider_transport.py": sha256_file(
                            Path(__file__).parents[2]
                            / "transport/provider_transport.py"
                        ),
                    },
                    "packages": {
                        "pandas": pd.__version__,
                        "pyarrow": pa.__version__,
                    },
                },
                "logical_rows_sha256_by_year": {
                    str(year): digests[year].hexdigest() for year in years
                },
                "files": _files(staging, names, rows),
                "limitations": [
                    "证券范围来自当前活跃目录，包含幸存者偏差并缺少历史退市证券",
                    "资产目录不提供可靠证券类型，未排除ETF、权证、权利、单位和基金",
                    "instrument_id_current 由当前代码生成，不能证明历史代码与证券身份",
                    "可用时间只保留来源获取时刻，正式研究的收盘可用政策尚未审计",
                    "临时合格数量未应用证券类型过滤，只用于Universe规模讨论",
                ],
            }
            write_json(staging / "manifest.json", manifest)
            report = audit_daily_discovery(settings, staging)
            staging.rename(final)
            return final, manifest, report
        finally:
            for writer in writers.values():
                try:
                    writer.close()
                except Exception:
                    pass
            if staging.exists():
                shutil.rmtree(staging)
