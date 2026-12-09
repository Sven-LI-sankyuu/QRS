"""获取和读取首批 FRED 历史研究序列。

官方版本窗口按自然年请求并完整分页，跨窗口的相同连续事实重新合并；
原始响应、冻结元数据和版本表由公共获取框架保存，历史读取完全使用本地文件。
仅承诺 FRED 日期精度，研究可用时间采用美国中部时间次日零点。
"""

from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import requests

from qrs.config import Settings
from qrs.data.assets.contracts import FredResearchRef
from qrs.data.sources.provider_contracts import (
    FredHistoryQuery,
    IngestRequest,
    RequestChunk,
)
from qrs.data.transport.provider_transport import wait_for_slot

DEFINITIONS: dict[str, dict[str, str]] = {
    "DGS2": {
        "indicator": "两年期国债固定期限收益率",
        "units": "Percent",
        "frequency": "Daily",
        "seasonal_adjustment": "Not Seasonally Adjusted",
    },
    "DGS10": {
        "indicator": "十年期国债固定期限收益率",
        "units": "Percent",
        "frequency": "Daily",
        "seasonal_adjustment": "Not Seasonally Adjusted",
    },
    "FEDFUNDS": {
        "indicator": "月度有效联邦基金利率，日值平均",
        "units": "Percent",
        "frequency": "Monthly",
        "seasonal_adjustment": "Not Seasonally Adjusted",
    },
    "CPIAUCSL": {
        "indicator": "城市消费者全项目价格指数",
        "units": "Index 1982-1984=100",
        "frequency": "Monthly",
        "seasonal_adjustment": "Seasonally Adjusted",
    },
    "UNRATE": {
        "indicator": "失业率",
        "units": "Percent",
        "frequency": "Monthly",
        "seasonal_adjustment": "Seasonally Adjusted",
    },
}
SEMANTIC_FIELDS = ("units", "frequency", "seasonal_adjustment")


def next_day(value: date) -> pd.Timestamp:
    """把来源日期转换为次日美国中部零点的 UTC 时刻，处理夏令时。"""
    return pd.Timestamp(value + timedelta(days=1), tz="America/Chicago").tz_convert(
        "UTC"
    )


def history_windows(query: FredHistoryQuery) -> list[tuple[date, date]]:
    """将实时窗口分成自然年，确保每窗版本日期低于官方 JSON 上限。"""
    windows = []
    start = query.incremental_start or query.realtime_start
    while start <= query.realtime_end:
        end = min(date(start.year, 12, 31), query.realtime_end)
        windows.append((start, end))
        start = end + timedelta(days=1)
    return windows


def _get(
    session: requests.Session,
    settings: Settings,
    request: IngestRequest,
    endpoint: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    """限流并有限重试暂时性网络错误，错误消息不携带认证 URL。"""
    for attempt in range(request.max_attempts):
        wait_for_slot(settings, "fred", 0.6)
        try:
            response = session.get(
                f"https://api.stlouisfed.org/fred/{endpoint}",
                params=params,
                timeout=request.timeout_seconds,
                allow_redirects=False,
            )
        except (requests.Timeout, requests.ConnectionError):
            if attempt + 1 == request.max_attempts:
                raise RuntimeError("FRED 网络请求达到重试上限") from None
            time.sleep(min(2**attempt, 30))
            continue
        if response.status_code in {429, 500, 502, 503, 504}:
            if attempt + 1 == request.max_attempts:
                raise RuntimeError(f"FRED HTTP {response.status_code} 达到重试上限")
            delay = response.headers.get("Retry-After", "")
            seconds = max(min(2**attempt, 30), int(delay) if delay.isdigit() else 0)
            if seconds > 60:
                raise RuntimeError("FRED 要求长时间等待，请稍后显式恢复")
            time.sleep(seconds)
            continue
        if response.status_code != 200:
            raise RuntimeError(f"FRED HTTP {response.status_code}，检查权限或请求")
        payload = response.json()
        if not isinstance(payload, dict) or "error_code" in payload:
            raise ValueError("FRED 返回非法对象或错误状态")
        return payload
    raise RuntimeError("FRED 请求未完成")


def fetch_history(
    settings: Settings,
    request: IngestRequest,
    chunk: RequestChunk,
    secrets: dict[str, str],
) -> dict[str, Any]:
    """显式走官方接口，保存历史元数据和逐年完整响应页。"""
    query = request.query
    if not isinstance(query, FredHistoryQuery):
        raise ValueError("FRED 历史入口要求 fred_history")
    if not secrets.get("FRED_API_KEY"):
        raise ValueError("缺少 FRED_API_KEY，请配置 backend/.env 或环境变量")
    base = {
        "api_key": secrets["FRED_API_KEY"],
        "file_type": "json",
        "series_id": chunk.subject,
    }
    pages = []
    inherited = None
    if query.incremental_start is not None:
        from qrs.data.pipelines.ingestion import _paths

        from .fred_updates import parent_state

        if request.parent_revision is None:
            raise ValueError("FRED 增量获取缺少父版本")
        _, parent = _paths(settings, request, request.parent_revision)
        inherited = parent_state(parent, request, chunk)
    from qrs.data.transport.transport_policy import build_http_session

    with build_http_session("fred", settings) as session:
        metadata = _get(
            session,
            settings,
            request,
            "series",
            {
                **base,
                "realtime_start": str(query.incremental_start or query.realtime_start),
                "realtime_end": str(query.realtime_end),
            },
        )
        for start, end in history_windows(query):
            offset, count = 0, None
            while count is None or offset < count:
                params = {
                    **base,
                    "realtime_start": str(start),
                    "realtime_end": str(end),
                    "observation_start": str(chunk.start),
                    "observation_end": str(chunk.end_exclusive - timedelta(days=1)),
                    "output_type": query.output_type,
                    "units": query.units,
                    "sort_order": "asc",
                    "limit": query.page_size,
                    "offset": offset,
                }
                page = _get(session, settings, request, "series/observations", params)
                rows = page.get("observations")
                if (
                    not isinstance(rows, list)
                    or page.get("offset") != offset
                    or not isinstance(page.get("count"), int)
                    or page["count"] < 0
                ):
                    raise ValueError("FRED 分页计数或偏移非法")
                if count is not None and page["count"] != count:
                    raise ValueError("FRED 分页总量改变，拒绝混合快照")
                count = page["count"]
                if len(rows) != min(query.page_size, count - offset):
                    raise ValueError("FRED 缺页或分页行数不一致")
                pages.append(page)
                offset += len(rows)
                if count == 0:
                    break
    result = {
        "capture_level": "raw_response",
        "metadata": metadata,
        "definition": {
            "version": query.definition_version,
            "country": "US",
            "series_id": f"us.fred.{chunk.subject.lower()}",
            "source_series_id": chunk.subject,
            **DEFINITIONS[chunk.subject],
        },
        "pages": pages,
        "warnings": [],
    }
    if inherited is not None:
        result["inherited"] = inherited
    return result


def _records(
    request: IngestRequest,
    chunk: RequestChunk,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """核对保存页的参数、窗口和计数，重新合并跨窗口连续的相同事实。"""
    query = request.query
    if not isinstance(query, FredHistoryQuery):
        raise ValueError("研究表要求 fred_history")
    metadata = payload["metadata"].get("seriess")
    if not isinstance(metadata, list) or not metadata:
        raise ValueError("FRED 缺少历史序列元数据")
    for item in metadata:
        if item["id"] != chunk.subject or any(
            item.get(field) != DEFINITIONS[chunk.subject][field]
            for field in SEMANTIC_FIELDS
        ):
            raise ValueError("FRED 单位、频率、季调或序列身份发生变化")
    expected_definition = {
        "version": query.definition_version,
        "country": "US",
        "series_id": f"us.fred.{chunk.subject.lower()}",
        "source_series_id": chunk.subject,
        **DEFINITIONS[chunk.subject],
    }
    if payload.get("definition") != expected_definition:
        raise ValueError("FRED 冻结定义与转换版本不一致")
    pages = iter(payload["pages"])
    records = []
    if query.incremental_start is not None:
        inherited = payload.get("inherited")
        if not isinstance(inherited, dict) or (
            inherited.get("parent_revision") != request.parent_revision
            or inherited.get("realtime_start") != str(query.incremental_start)
        ):
            raise ValueError("FRED 增量响应缺少匹配的父事实")
        for row in inherited["records"]:
            first = date.fromisoformat(row["realtime_start"])
            if first < query.incremental_start:
                records.append(
                    {
                        "date": date.fromisoformat(row["date"]),
                        "realtime_start": first,
                        "realtime_end": min(
                            date.fromisoformat(row["realtime_end"]),
                            query.incremental_start - timedelta(days=1),
                        ),
                        "source_value": row["source_value"],
                    }
                )
    elif "inherited" in payload:
        raise ValueError("全量响应不能携带增量父事实")
    for start, end in history_windows(query):
        offset, count = 0, None
        while count is None or offset < count:
            page = next(pages, None)
            if page is None:
                raise ValueError("FRED 历史窗口缺页")
            expected = {
                "realtime_start": str(start),
                "realtime_end": str(end),
                "observation_start": str(chunk.start),
                "observation_end": str(chunk.end_exclusive - timedelta(days=1)),
                "units": "lin",
                "output_type": 1,
                "file_type": "json",
                "order_by": "observation_date",
                "sort_order": "asc",
                "limit": query.page_size,
                "offset": offset,
            }
            if any(page.get(key) != value for key, value in expected.items()):
                raise ValueError("FRED 返回参数与冻结请求不一致")
            total = page.get("count")
            if (
                type(total) is not int
                or total < 0
                or (count is not None and total != count)
            ):
                raise ValueError("FRED 分页总量非法或发生变化")
            count = total
            rows = page["observations"]
            if len(rows) != min(query.page_size, count - offset):
                raise ValueError("FRED 分页数量不一致")
            for row in rows:
                observation = date.fromisoformat(row["date"])
                first = date.fromisoformat(row["realtime_start"])
                last = date.fromisoformat(row["realtime_end"])
                if not (
                    chunk.start <= observation < chunk.end_exclusive
                    and start <= first <= last <= end
                ):
                    raise ValueError("FRED 观察期或实时有效区间越界")
                if first < observation and row["value"] != ".":
                    raise ValueError("版本早于观察期，首批时间假设不适用")
                records.append(
                    {
                        "date": observation,
                        "realtime_start": first,
                        "realtime_end": last,
                        "source_value": row["value"],
                    }
                )
            offset += len(rows)
            if count == 0:
                break
    if next(pages, None) is not None:
        raise ValueError("FRED 有未请求的额外页")
    if query.incremental_start is not None:
        old_at_boundary = {
            row["date"]
            for row in payload["inherited"]["records"]
            if date.fromisoformat(row["realtime_start"])
            <= query.incremental_start
            <= date.fromisoformat(row["realtime_end"])
        }
        new_at_boundary = {
            str(row["date"])
            for row in records
            if row["realtime_start"] <= query.incremental_start <= row["realtime_end"]
        }
        if old_at_boundary - new_at_boundary:
            raise ValueError("FRED 增量窗口丢失父版本已知观察期")
    records.sort(key=lambda row: (row["date"], row["realtime_start"]))
    merged: list[dict[str, Any]] = []
    for row in records:
        if merged and merged[-1]["date"] == row["date"]:
            previous = merged[-1]
            if row["realtime_start"] <= previous["realtime_end"]:
                raise ValueError("FRED 同一观察期存在重复或重叠版本")
            if row["source_value"] == previous["source_value"] and row[
                "realtime_start"
            ] == previous["realtime_end"] + timedelta(days=1):
                previous["realtime_end"] = row["realtime_end"]
                continue
        merged.append(row.copy())
    return merged


def normalize_history(
    request: IngestRequest,
    chunk: RequestChunk,
    payload: dict[str, Any],
) -> pd.DataFrame:
    """生成以内部序列、观察期、版本起点为唯一键的原频率研究表。"""
    records = _records(request, chunk, payload)
    frame = pd.DataFrame(
        records,
        columns=[
            "date",
            "realtime_start",
            "realtime_end",
            "source_value",
        ],
    )
    frame["series_id"] = f"us.fred.{chunk.subject.lower()}"
    frame["source_series_id"] = chunk.subject
    frame["missing_status"] = np.where(
        frame["source_value"] == ".", "provider_missing", "observed"
    )
    frame["value"] = pd.to_numeric(
        frame["source_value"].replace(".", None), errors="raise"
    ).astype(float)
    observed = frame["missing_status"] == "observed"
    if not np.isfinite(frame.loc[observed, "value"]).all():
        raise ValueError("FRED 数值非有限或缺失状态未解释")
    for field in SEMANTIC_FIELDS:
        frame[field] = DEFINITIONS[chunk.subject][field]
    frame["country"] = "US"
    frame["published_at"] = pd.Series([None] * len(frame), dtype="object")
    frame["publication_evidence"] = "fred_realtime_start_date"
    frame["time_precision"] = "date"
    frame["available_at"] = pd.to_datetime(
        [next_day(row["realtime_start"]) for row in records], utc=True
    )
    frame["retrieved_at"] = payload["retrieved_at"]
    if query := payload.get("inherited"):
        acquired = {
            (row["date"], row["realtime_start"], row["source_value"]): row[
                "retrieved_at"
            ]
            for row in query["records"]
        }
        frame["retrieved_at"] = [
            acquired.get(
                (str(row["date"]), str(row["realtime_start"]), row["source_value"]),
                payload["retrieved_at"],
            )
            for row in records
        ]
    frame["valid_until"] = pd.to_datetime(
        [next_day(row["realtime_end"] + timedelta(days=1)) for row in records],
        utc=True,
    )
    frame["definition_version"] = payload["definition"]["version"]
    return frame


def validate_history_frame(frame: pd.DataFrame, chunk: RequestChunk) -> None:
    """拒绝修订身份丢失或重复，核验来源主体和原始数值状态。"""
    if (
        frame.duplicated(["series_id", "date", "realtime_start"]).any()
        or not frame["source_series_id"].eq(chunk.subject).all()
        or not frame["series_id"].eq(f"us.fred.{chunk.subject.lower()}").all()
    ):
        raise ValueError("FRED 版本唯一键或序列身份错误")
    for field in SEMANTIC_FIELDS:
        if not frame[field].eq(DEFINITIONS[chunk.subject][field]).all():
            raise ValueError("FRED 未知单位、频率或季调")


def load_history(path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    """重新核对本地快照完整性与 PIT 资格，防止当前快照绕过校验。"""
    from qrs.data.pipelines.ingestion import _validated_snapshot, _verify_files

    manifest, report = _validated_snapshot(path)
    if (
        manifest["request"]["query"]["kind"] != "fred_history"
        or report.get("research_ready") is not True
    ):
        raise ValueError("读取历史版本要求通过研究审计的 fred_history")
    for entry in manifest["entries"]:
        _verify_files(path, entry)
    parts = [
        pd.read_parquet(path / "chunks" / f"{entry['chunk']['key']}.parquet")
        for entry in manifest["entries"]
    ]
    frame = pd.concat(parts, ignore_index=True)
    for field in ("source_id", "dataset_id", "revision"):
        frame[field] = manifest[field]
    return frame, manifest


def select_as_of(
    frame: pd.DataFrame,
    manifest: dict[str, Any],
    decision_at: str | pd.Timestamp,
    series_ids: list[str] | None = None,
) -> pd.DataFrame:
    """按保守可用时间选择各观察期的最新已公开版本，不填充缺失。"""
    instant = pd.Timestamp(decision_at)
    if instant.tzinfo is None:
        raise ValueError("decision_at 必须包含时区")
    instant = instant.tz_convert("UTC")
    query = manifest["request"]["query"]
    if not (
        pd.Timestamp(query["start"], tz="America/Chicago").tz_convert("UTC")
        <= instant
        <= next_day(date.fromisoformat(query["realtime_end"]))
    ):
        raise ValueError("决策时间超出已冻结的历史版本覆盖")
    selected = series_ids if series_ids is not None else query["series_ids"]
    if (
        not selected
        or len(selected) != len(set(selected))
        or set(selected) - set(query["series_ids"])
    ):
        raise ValueError("请求序列为空、重复或超出冻结范围")
    result = frame.loc[
        frame["source_series_id"].isin(selected)
        & (frame["available_at"] <= instant)
        & (instant < frame["valid_until"])
    ]
    result = result.sort_values(["series_id", "date", "available_at"])
    result = result.drop_duplicates(["series_id", "date"], keep="last").copy()
    result["decision_at"] = instant
    return result.reset_index(drop=True)


def read_as_of(
    path: Path,
    decision_at: str | pd.Timestamp,
    series_ids: list[str] | None = None,
) -> pd.DataFrame:
    """从精确本地 revision 获取历史研究表，无需网络或密钥。"""
    frame, manifest = load_history(path)
    return select_as_of(frame, manifest, decision_at, series_ids)


def consume_reference(settings: Settings, reference: FredResearchRef) -> pd.DataFrame:
    """核对辅助实验精确引用，物化每个决策时刻的原频率观察表。"""
    from qrs.data.assets.paths import resolve_dataset

    path = resolve_dataset(settings, "fred", reference.dataset_id, reference.revision)
    frame, manifest = load_history(path)
    if (
        manifest["availability_policy"] != reference.availability_policy
        or manifest["definition_version"] != reference.definition_version
    ):
        raise ValueError("FRED 辅助引用的定义或可用时间政策不匹配")
    parts = []
    for instant in reference.decision_times:
        selected = select_as_of(
            frame, manifest, pd.Timestamp(instant), reference.series_ids
        )
        if set(selected["source_series_id"]) != set(reference.series_ids):
            raise ValueError("FRED 辅助引用在决策时刻缺少所需序列")
        parts.append(selected)
    return pd.concat(parts, ignore_index=True)


def compare_histories(
    parent: Path, frame: pd.DataFrame, cutoff: date
) -> dict[str, Any]:
    """逐观察期比较完整版本链，忽略获取时刻和查询截止造成的尾端变化。"""
    old, parent_manifest = load_history(parent)
    parent_cutoff = date.fromisoformat(
        parent_manifest["request"]["query"]["realtime_end"]
    )
    keys = ["source_series_id", "date"]
    chains = {}
    validity = {}
    for label, table, endpoint in (
        ("parent", old, parent_cutoff),
        ("child", frame, cutoff),
    ):
        chains[label] = {
            key: list(
                group.sort_values("realtime_start")[
                    ["realtime_start", "source_value"]
                ].itertuples(index=False, name=None)
            )
            for key, group in table.groupby(keys)
        }
        validity[label] = {
            key: [
                None if end == endpoint else str(end)
                for end in group.sort_values("realtime_start")["realtime_end"]
            ]
            for key, group in table.groupby(keys)
        }
    previous, current = chains["parent"], chains["child"]
    removed = set(previous) - set(current)
    if removed:
        raise ValueError("FRED 全量更新丢失父版本观察期")
    changed = [
        key
        for key in previous
        if previous[key] != current[key]
        or validity["parent"][key] != validity["child"][key]
    ]
    return {
        "policy": "full_history_reconciliation",
        "parent_revision": parent.name,
        "unchanged_observations": len(previous) - len(changed),
        "changed_observations": len(changed),
        "new_observations": len(set(current) - set(previous)),
        "changed_sample": [
            {
                "source_series_id": key[0],
                "date": str(key[1]),
                "parent": [[str(day), value] for day, value in previous[key]],
                "child": [[str(day), value] for day, value in current[key]],
                **(
                    {
                        "parent_realtime_ends": validity["parent"][key],
                        "child_realtime_ends": validity["child"][key],
                    }
                    if previous[key] == current[key]
                    else {}
                ),
            }
            for key in changed[:20]
        ],
    }
