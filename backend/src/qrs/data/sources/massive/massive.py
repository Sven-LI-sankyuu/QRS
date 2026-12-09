"""检查 Massive 日内来源的交易日覆盖和小时边界，供 IBKR 复用日历检查。

逐块读取已发布或暂存 Parquet，按纽约股票交易日历区分会话并统计缺口。
供应商整点小时可能跨常规开盘或提前收盘；审计保留这种混合边界，
来源质量和研究资格分别报告，不填充缺失行情或推定停牌原因。
"""

from __future__ import annotations

import gzip
import json
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import exchange_calendars as xcals
import pandas as pd

from qrs.config import Settings
from qrs.data.transport.provider_transport import MassiveHttp, credentials
from qrs.io import read_json, sha256_file, write_json


def validate_symbols(
    settings: Settings,
    symbols: list[str],
    as_of: str,
    path: Path,
) -> dict[str, Any]:
    """保存官方参考目录并检查全部候选代码，当前身份不回填成历史映射。"""
    if path.exists():
        evidence = read_json(path)
        if evidence["symbols"] != symbols or evidence["as_of"] != as_of:
            raise ValueError("参考目录证据与冻结名单不一致")
        for file in evidence["files"]:
            if sha256_file(path.parent / file["path"]) != file["sha256"]:
                raise ValueError("参考目录证据哈希不匹配")
        if evidence["missing_symbols"]:
            raise ValueError(f"来源参考目录缺少代码: {evidence['missing_symbols']}")
        return evidence
    client = MassiveHttp(settings, credentials(settings)["MASSIVE_API_KEY"], 60, 8)
    url = "https://api.massive.com/v3/reference/tickers"
    params: dict[str, Any] | None = {
        "market": "stocks",
        "locale": "us",
        "active": "true",
        "date": as_of,
        "limit": 1000,
        "sort": "ticker",
        "order": "asc",
    }
    seen: set[str] = set()
    records: dict[str, Any] = {}
    files: list[dict[str, str]] = []
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        while url:
            parts = urlsplit(url)
            if (
                parts.scheme != "https"
                or parts.netloc != "api.massive.com"
                or (parts.path != "/v3/reference/tickers" or parts.fragment)
            ):
                raise ValueError("参考目录分页目的地非法")
            query = [(k, v) for k, v in parse_qsl(parts.query) if k.lower() != "apikey"]
            url = urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(query), "")
            )
            if url in seen:
                raise ValueError("参考目录分页循环")
            seen.add(url)
            payload = client.get(url, params)
            rows = payload.get("results", [])
            if payload.get("count") != len(rows):
                raise ValueError("参考目录返回数量不匹配")
            for row in rows:
                if row["ticker"] in records:
                    raise ValueError("参考目录存在重复代码")
                records[row["ticker"]] = row
            next_url = payload.get("next_url")
            if next_url:
                parts = urlsplit(next_url)
                clean = [
                    (k, v) for k, v in parse_qsl(parts.query) if k.lower() != "apikey"
                ]
                payload["next_url"] = urlunsplit(
                    (
                        parts.scheme,
                        parts.netloc,
                        parts.path,
                        urlencode(clean),
                        "",
                    )
                )
            raw = path.parent / f"reference-page-{len(files):03d}.json.gz"
            raw.write_bytes(gzip.compress(json.dumps(payload).encode(), mtime=0))
            files.append({"path": raw.name, "sha256": sha256_file(raw)})
            url, params = payload.get("next_url", ""), None
    finally:
        client.close()
    missing = sorted(set(symbols) - records.keys())
    evidence = {
        "symbols": symbols,
        "as_of": as_of,
        "missing_symbols": missing,
        "total_reference_rows": len(records),
        "files": files,
        "selected_records": [records[s] for s in symbols if s in records],
        "identity_scope": "source_identity_at_reference_date",
    }
    write_json(path, evidence)
    if missing:
        raise ValueError(f"来源参考目录缺少代码: {missing}")
    return evidence


def classify_sessions(frame: pd.DataFrame, interval: str) -> pd.DataFrame:
    """用实际开收盘标记盘前、常规、盘后和跨会话小时。"""
    result = frame.copy()
    calendar = xcals.get_calendar("XNYS")
    result["session"] = "non_trading_day"
    for day, group in result.groupby("session_date"):
        if not calendar.is_session(str(day)):
            continue
        opened = calendar.session_open(str(day))
        closed = calendar.session_close(str(day))
        starts, ends = group["bar_start"], group["bar_end"]
        labels = pd.Series("postmarket", index=group.index)
        labels.loc[ends <= opened] = "premarket"
        labels.loc[(starts >= opened) & (ends <= closed)] = "regular"
        labels.loc[
            (starts < closed) & (ends > opened) & ((starts < opened) | (ends > closed))
        ] = "mixed_regular_boundary"
        result.loc[group.index, "session"] = labels
    if interval not in ("1m", "1h"):
        raise ValueError("Massive 会话检查仅支持 1m 和 1h")
    return result


def coverage_report(path: Path) -> dict[str, Any]:
    """统计完成块的常规覆盖，保存可复查的每日缺口和来源用途限制。"""
    published = (path / "manifest.json").exists()
    state_path = path / ("manifest.json" if published else "progress.json")
    state = read_json(state_path)
    query = state["request"]["query"]
    if query["kind"] not in {
        "massive_bars",
        "alpaca_bars",
        "alpaca_window_bars",
        "ibkr_bars",
    }:
        raise ValueError("日内覆盖检查只接受 Massive、Alpaca 或 IBKR 来源")
    interval = query["interval"]
    if interval == "1d":
        raise ValueError("日内覆盖检查不接受日线")
    step = "min" if interval == "1m" else "h"
    calendar = xcals.get_calendar("XNYS")
    entries = state.get("entries", list(state.get("completed", {}).values()))
    daily: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    rows = 0
    non_trading_rows = 0
    samples: list[dict[str, Any]] = []
    for entry in entries:
        chunk = entry["chunk"]
        frame = pd.read_parquet(path / "chunks" / f"{chunk['key']}.parquet")
        classified = classify_sessions(frame, interval)
        counts = classified["session"].value_counts().to_dict()
        rows += len(frame)
        non_trading_rows += int(counts.get("non_trading_day", 0))
        observed = set(frame["bar_start"])
        end = pd.Timestamp(chunk["end_exclusive"]) - timedelta(days=1)
        sessions = calendar.sessions_in_range(chunk["start"], end)
        missing_days = 0
        missing_bins = 0
        for day in sessions:
            opened, closed = calendar.session_open(day), calendar.session_close(day)
            expected = pd.date_range(
                opened.floor(step), closed.ceil(step), freq=step, inclusive="left"
            )
            missing = [moment for moment in expected if moment not in observed]
            missing_bins += len(missing)
            if len(missing) == len(expected):
                missing_days += 1
            daily.append(
                {
                    "source_symbol": chunk["subject"],
                    "chunk": chunk["key"],
                    "session_date": day.date().isoformat(),
                    "open": opened.isoformat(),
                    "close": closed.isoformat(),
                    "expected_bins": len(expected),
                    "observed_bins": len(expected) - len(missing),
                    "missing_bins": len(missing),
                    "missing_examples": [moment.isoformat() for moment in missing[:3]],
                    "missing_reason": "unknown" if missing else None,
                }
            )
        summaries.append(
            {
                "chunk": chunk["key"],
                "source_symbol": chunk["subject"],
                "rows": len(frame),
                "sessions": len(sessions),
                "missing_sessions": missing_days,
                "missing_bins": missing_bins,
                "session_counts": counts,
                "vwap_nonnull_rows": int(frame["vwap"].notna().sum()),
                "transactions_nonnull_rows": int(frame["transactions"].notna().sum()),
                "first_bar": frame["bar_start"].min().isoformat()
                if len(frame)
                else None,
                "last_bar": frame["bar_start"].max().isoformat()
                if len(frame)
                else None,
            }
        )
        if len(samples) < 30:
            boundary = classified[
                classified["session"].isin(["regular", "mixed_regular_boundary"])
            ].head(3)
            samples.extend(json_records(boundary))
    report = {
        "source_id": state["source_id"],
        "dataset_id": state["dataset_id"],
        "revision": state["revision"],
        "published": published,
        "state_sha256": sha256_file(state_path),
        "scope": f"{state['source_id']}_calendar_coverage",
        "interval": interval,
        "calendar": "XNYS",
        "calendar_package_version": version("exchange-calendars"),
        "market_timezone": "America/New_York",
        "calendar_status": "needs_review"
        if non_trading_rows or any(item["missing_bins"] for item in summaries)
        else "passed",
        "research_ready": False,
        "rows": rows,
        "non_trading_day_rows": non_trading_rows,
        "completed_chunks": len(entries),
        "chunks": summaries,
        "sample": samples,
        "limitations": [
            "缺失原因保留未知，需要参考上市、改名、停牌与成交证据复核",
            "小时来源使用供应商纽约整点锚点，跨常规会话边界的价格无法裁剪",
            "公司行动和历史身份未验收，原价来源不开放跨公司行动回测",
            "可用时间为 retrieved_at，尚未开放历史分钟执行",
            "当前成分候选集含幸存者偏差",
        ],
    }
    if query["kind"] == "ibkr_bars":
        report["limitations"] = [
            "缺失原因保留未知，需要上市、停牌和成交证据复核",
            "TRADES 为拆股调整价格，不含股息调整；公司行动与历史身份尚未验收",
            "available_at 为实际获取时刻；尚未开放历史分钟研究读取",
            "单日覆盖不代表全股票池实时订阅容量或实时聚合一致性",
        ]
    if query["kind"] in {"alpaca_bars", "alpaca_window_bars"}:
        report["limitations"] = [
            "SIP 分钟线同时包含盘前、常规和盘后，消费端必须显式选择会话",
            "缺失分钟表示没有合格成交或来源缺口，不允许自动填充",
            "拆股口径由请求冻结；现金股息、历史身份和退市覆盖尚未验收",
            "当前候选证券目录含幸存者偏差，来源完整性通过不代表研究资格",
        ]
    target = path / "calendar_daily.parquet"
    pd.DataFrame(daily).to_parquet(target, index=False, compression="zstd")
    report["daily_file"] = {"path": target.name, "sha256": sha256_file(target)}
    write_json(path / "calendar_report.json", report)
    return report


def json_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """把取样时间转换为可读 JSON，避免修改原始 Parquet。"""
    return list(json.loads(frame.to_json(orient="records", date_format="iso")))
