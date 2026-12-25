"""发布与读取具有有效区间的历史标的池，精确保留退市事实和输入版本。

区间左闭右开，暂停区间不可交易；退市状态在历史有效区间内仍保留成员。
缺少快照不会被解释为退市，未知退市收益保持空值并由消费者明确处理。
"""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.canonical_schema import coerce_date_column
from qrs.io import read_json, sha256_file, write_json

COLUMNS = [
    "symbol",
    "entity_id",
    "effective_from",
    "effective_to",
    "status",
    "delisted_at",
    "delisting_return",
    "source_revision",
]
SCHEMA_VERSION = "universe-pit-1.1"
MASSIVE_REVISION_LIMIT = (
    "daily_state_snapshots; revision_vintage_not_exposed_by_endpoint"
)


@dataclass(frozen=True)
class PITUniverse:
    """核验后的不可变身份与区间表，读取接口返回独立副本。"""

    universe_id: str
    revision: str
    members: pd.DataFrame
    manifest: dict


def _normalize(frame: pd.DataFrame) -> pd.DataFrame:
    """验证区间、主体和退市事件，不推断缺失收益或填补空区间。"""
    missing = set(COLUMNS) - set(frame)
    if missing:
        raise ValueError(f"PIT Universe 缺少字段: {sorted(missing)}")
    result = frame[
        COLUMNS + (["available_at"] if "available_at" in frame else [])
    ].copy()
    if (
        result.empty
        or result[
            ["symbol", "entity_id", "effective_from", "status", "source_revision"]
        ]
        .isna()
        .any()
        .any()
    ):
        raise ValueError("PIT Universe 身份与起点不能为空")
    for key in ["symbol", "entity_id", "source_revision"]:
        if result[key].astype(str).str.strip().eq("").any():
            raise ValueError("PIT Universe 身份不能为空字符串")
        result[key] = result[key].astype(str)
    result["effective_from"] = coerce_date_column(result.effective_from)
    if "available_at" in result:
        result["available_at"] = pd.to_datetime(
            [_available_at(value) for value in result.available_at], utc=True
        ).astype("datetime64[ns, UTC]")
    for key in ["effective_to", "delisted_at"]:
        selected = result[key].notna()
        result.loc[selected, key] = coerce_date_column(result.loc[selected, key])
        result.loc[~selected, key] = None
    if not result.status.isin(["active", "delisted", "suspended"]).all():
        raise ValueError("PIT Universe 状态无效")
    if (
        result.effective_to.notna()
        & result.effective_to.fillna("9999-12-31").le(result.effective_from)
    ).any():
        raise ValueError("PIT Universe 区间须左闭右开且非空")
    result["delisting_return"] = pd.to_numeric(
        result.delisting_return, errors="raise"
    ).astype(float)
    known = result.delisting_return.notna()
    if (
        (result.loc[known, "delisting_return"] < -1)
        | ~pd.Series(
            __import__("numpy").isfinite(result.loc[known, "delisting_return"]),
            index=result.index[known],
        )
    ).any():
        raise ValueError("退市收益必须有限且不小于 -1")
    if (result.status.eq("delisted") & result.delisted_at.isna()).any():
        raise ValueError("终止上市状态缺少明确退市日")
    if (known & result.delisted_at.isna()).any():
        raise ValueError("退市收益必须绑定明确退市日")
    if (
        result.delisted_at.notna()
        & (result.delisted_at.ne(result.effective_to) | result.status.ne("delisted"))
    ).any():
        raise ValueError("退市日须等于退市区间终点")
    for _, group in result.groupby("symbol"):
        ordered = group.sort_values("effective_from")
        for left, right in zip(
            ordered.to_dict("records"), ordered.to_dict("records")[1:], strict=False
        ):
            if (
                left["effective_to"] is None
                or left["effective_to"] > right["effective_from"]
            ):
                raise ValueError("同一证券的成员区间不能重叠")
    return result.sort_values(["symbol", "effective_from"]).reset_index(drop=True)


def _available_at(value) -> pd.Timestamp:
    """日期按 UTC 零时解释，完整时间戳必须明确包含时区，缺失直接失败。"""
    if pd.isna(value):
        raise ValueError("成员 available_at 不能为空")
    stamp = pd.Timestamp(value)
    date_only = (isinstance(value, date) and not isinstance(value, datetime)) or (
        isinstance(value, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value))
    )
    if stamp.tzinfo is None:
        if not date_only:
            raise ValueError("成员 available_at 时间戳必须包含时区")
        stamp = stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC")


def _payload(frame, source_refs, *, schema_version=SCHEMA_VERSION, provenance=None):
    """新合同以纳秒序列化可知时刻，旧版本继续使用原摘要算法。"""
    modern = schema_version == SCHEMA_VERSION
    serialized = frame
    if modern and "available_at" in frame:
        serialized = frame.assign(
            available_at=frame.available_at.map(
                lambda stamp: stamp.isoformat(timespec="nanoseconds")
            )
        )
    records = (
        serialized.to_json(
            orient="records", date_format="iso", date_unit="ns", double_precision=15
        )
        if modern
        else frame.to_json(orient="records")
    )
    payload = dict(
        members=json.loads(records),
        source_refs=source_refs,
        membership_mode="point_in_time_intervals",
    )
    if modern:
        payload.update(
            availability_mode="recorded"
            if "available_at" in frame
            else "effective_date_assumed",
            revision_provenance=provenance or {},
        )
    return payload


def build_pit_universe_from_table(
    settings: Settings,
    universe_id: str,
    intervals_frame: pd.DataFrame,
    *,
    source_refs: list[dict] | None = None,
    revision_provenance: dict | None = None,
) -> tuple[Path, dict]:
    """内容寻址发布外部历史成分表，重复输入核验已有版本后幂等返回。"""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", universe_id):
        raise ValueError("Universe 身份无效")
    frame = _normalize(intervals_frame)
    payload = _payload(frame, source_refs or [], provenance=revision_provenance)
    revision = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    root = settings.universes_root / universe_id / "revisions"
    root.mkdir(parents=True, exist_ok=True)
    final = root / revision
    if final.exists():
        return final, load_universe(settings, universe_id, revision).manifest
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        staged = Path(temporary) / revision
        staged.mkdir()
        frame.to_parquet(staged / "members.parquet", index=False, compression="zstd")
        symbols = sorted(frame.symbol.unique())
        (staged / "symbols.txt").write_text("".join(x + "\n" for x in symbols))
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "universe_id": universe_id,
            "revision": revision,
            "membership_mode": "point_in_time_intervals",
            "source_refs": source_refs or [],
            "symbol_count": len(symbols),
            "members_sha256": sha256_file(staged / "members.parquet"),
            "symbols_sha256": sha256_file(staged / "symbols.txt"),
            "created_at": "content_addressed",
            "availability": "effective_intervals_from_explicit_source",
            "availability_mode": payload["availability_mode"],
            "revision_provenance": payload["revision_provenance"],
            "files": {"members": "members.parquet", "symbols": "symbols.txt"},
        }
        if revision_provenance and "vendor_revision_limit" in revision_provenance:
            manifest["vendor_revision_limit"] = revision_provenance[
                "vendor_revision_limit"
            ]
        write_json(staged / "manifest.json", manifest)
        staged.rename(final)
    return final, manifest


def load_universe(settings: Settings, universe_id: str, revision: str) -> PITUniverse:
    """从精确身份核验成员哈希；历史当前快照仍可按其声明模式读取。"""
    for value in (universe_id, revision):
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value):
            raise ValueError("Universe 路径身份无效")
    root = settings.universes_root / universe_id / "revisions" / revision
    manifest = read_json(root / "manifest.json")
    if (manifest["universe_id"], manifest["revision"]) != (universe_id, revision):
        raise ValueError("Universe 身份与路径不一致")
    if manifest["membership_mode"] == "current_snapshot":
        from .service import verify_universe_revision

        symbols = (root / "symbols.txt").read_text().splitlines()
        verify_universe_revision(settings, revision, symbols)
        return PITUniverse(
            universe_id, revision, pd.read_parquet(root / "members.parquet"), manifest
        )
    if manifest.get("schema_version") not in {
        SCHEMA_VERSION,
        "universe-pit-1.0",
        "1.0",
    }:
        raise ValueError("Universe 合同版本未实现")
    if (
        manifest["membership_mode"] != "point_in_time_intervals"
        or sha256_file(root / "members.parquet") != manifest["members_sha256"]
        or sha256_file(root / "symbols.txt") != manifest["symbols_sha256"]
    ):
        raise ValueError("PIT Universe 内容校验失败")
    frame = _normalize(pd.read_parquet(root / "members.parquet"))
    payload = _payload(
        frame,
        manifest["source_refs"],
        schema_version=manifest.get("schema_version"),
        provenance=manifest.get("revision_provenance"),
    )
    if (
        manifest.get("schema_version") == SCHEMA_VERSION
        and manifest.get("availability_mode") != payload["availability_mode"]
    ):
        raise ValueError("Universe 可知时间模式与成员事实不符")
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    if digest != revision:
        raise ValueError("PIT Universe 版本摘要不一致")
    manifest.setdefault(
        "availability_mode",
        "recorded" if "available_at" in frame else "effective_date_assumed",
    )
    manifest.setdefault("revision_provenance", {})
    return PITUniverse(universe_id, revision, frame, manifest)


def members_as_of(universe: PITUniverse, as_of_date, *, decision_at=None) -> list[str]:
    """返回当日有效成员；当前快照禁止冒充历史时点标的池。"""
    if universe.manifest["membership_mode"] != "point_in_time_intervals":
        raise ValueError("当前快照不能用于历史 PIT 成分选择")
    day = pd.Timestamp(as_of_date).date().isoformat()
    frame = universe.members
    selected = (
        frame.effective_from.le(day)
        & (frame.effective_to.isna() | frame.effective_to.fillna("9999-12-31").gt(day))
        & frame.status.ne("suspended")
    )
    if "available_at" in frame:
        if decision_at is None:
            at = pd.Timestamp(as_of_date)
            decision = (
                at.tz_convert("UTC")
                if at.tzinfo is not None
                else pd.Timestamp(day, tz="UTC")
                + pd.Timedelta(days=1)
                - pd.Timedelta(nanoseconds=1)
            )
        else:
            decision = pd.Timestamp(decision_at)
            if pd.isna(decision) or decision.tzinfo is None:
                raise ValueError("成员查询 decision_at 必须包含时区")
            decision = decision.tz_convert("UTC")
        selected &= frame.available_at.le(decision)
    return sorted(frame.loc[selected, "symbol"].unique())


def membership_mask(
    universe: PITUniverse,
    dates,
    symbols=None,
    *,
    decision_at=None,
    bar_timestamps: bool = False,
    timezone: str = "UTC",
    include_suspended: bool = False,
) -> pd.DataFrame:
    """按区间向量化成员可见性，日内键保留完整时间，日频保持旧合同。"""
    import numpy as np

    if universe.manifest["membership_mode"] != "point_in_time_intervals":
        raise ValueError("当前快照不能用于历史 PIT 成分选择")
    symbols = (
        list(symbols)
        if symbols is not None
        else sorted(universe.members.symbol.unique())
    )
    if bar_timestamps:
        index = pd.DatetimeIndex(dates, name="date")
        if index.tz is None:
            raise ValueError("日内成员网格必须含时区")
        days = np.array(index.tz_convert(timezone).strftime("%Y-%m-%d"))
    else:
        index = pd.Index(
            [pd.Timestamp(day).date().isoformat() for day in dates], name="date"
        )
        days = index.to_numpy()
    if isinstance(decision_at, Mapping) and set(decision_at) != set(index):
        raise ValueError("成员掩码的逐日决策必须完整覆盖日期")
    clocks = (
        [decision_at[day] for day in index]
        if isinstance(decision_at, Mapping)
        else [decision_at] * len(index)
    )
    if "available_at" in universe.members:
        clocks = [
            pd.Timestamp(value)
            if value is not None
            else pd.Timestamp(day, tz="UTC")
            + pd.Timedelta(days=1)
            - pd.Timedelta(nanoseconds=1)
            for day, value in zip(days, clocks, strict=True)
        ]
        if any(pd.isna(value) or value.tzinfo is None for value in clocks):
            raise ValueError("成员查询 decision_at 必须包含时区")
        times = pd.DatetimeIndex(clocks).tz_convert("UTC").as_unit("ns").asi8
    result = np.zeros((len(index), len(symbols)), dtype=bool)
    positions = {symbol: i for i, symbol in enumerate(symbols)}
    for row in universe.members.itertuples():
        if row.symbol not in positions or (
            row.status == "suspended" and not include_suspended
        ):
            continue
        selected = (days >= row.effective_from) & (
            days < (row.effective_to if pd.notna(row.effective_to) else "9999-12-31")
        )
        if "available_at" in universe.members:
            selected &= times >= pd.Timestamp(row.available_at).value
        result[:, positions[row.symbol]] |= selected
    return pd.DataFrame(result, index=index, columns=symbols)


def delisting_events(universe: PITUniverse, start, end_exclusive) -> pd.DataFrame:
    """按半开日期区间返回明确事件，未知收益保留 NaN。"""
    frame = universe.members
    if "delisted_at" not in frame:
        raise ValueError("当前快照不包含历史退市事实")
    selected = (
        frame.delisted_at.notna()
        & frame.delisted_at.fillna("").ge(str(start))
        & frame.delisted_at.fillna("9999-12-31").lt(str(end_exclusive))
    )
    return (
        frame.loc[
            selected,
            [
                "symbol",
                "entity_id",
                "delisted_at",
                "delisting_return",
                "source_revision",
                *(["available_at"] if "available_at" in frame else []),
            ],
        ]
        .copy()
        .reset_index(drop=True)
    )


def build_pit_universe_from_security_master(
    settings: Settings, feed_revision: str, universe_id: str = "us-security-history"
) -> tuple[Path, dict]:
    """从已审计完整历史中读取明确有效日期和退市字段，缺少快照不推定退市。"""
    from qrs.data.assets.feed_index import feed_version
    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.index import DataIndex

    feed_id = "massive.us_security_master.1d"
    registry = DataIndex(settings)
    row = feed_version(registry, feed_id, feed_revision)
    manifest = read_json(Path(row["path"]) / "manifest.json")
    frame = read_feed_frame(
        registry,
        feed_id,
        feed_revision,
        symbols=manifest["symbols"],
        start=row["start"],
        end_exclusive=row["end_exclusive"],
    )
    rows = []
    for symbol, group in frame.groupby("symbol"):
        group = group.sort_values("timestamp")
        first = group.iloc[0]
        inactive = (
            group.loc[group["active"].eq(False)]
            if "active" in group
            else group.iloc[:0]
        )
        field = next(
            (name for name in ("delisted_utc", "delisted_at") if name in group), None
        )
        if not inactive.empty and (field is None or inactive[field].isna().all()):
            raise ValueError(f"{symbol} 非活跃证券缺少明确退市日，无法建立退市区间")
        end = (
            pd.Timestamp(inactive.loc[inactive[field].notna(), field].iloc[0])
            .date()
            .isoformat()
            if not inactive.empty
            else None
        )
        rows.append(
            {
                "symbol": symbol,
                "entity_id": str(
                    first.get("cik") or first.get("composite_figi") or symbol
                ),
                "effective_from": pd.Timestamp(first.timestamp)
                .tz_convert("America/New_York")
                .date()
                .isoformat(),
                "effective_to": end,
                "status": "delisted" if end else "active",
                "delisted_at": end,
                "delisting_return": None,
                "source_revision": feed_revision,
                "available_at": inactive.loc[
                    inactive[field].notna(), "available_at"
                ].max()
                if end
                else first["available_at"],
            }
        )
    return build_pit_universe_from_table(
        settings,
        universe_id,
        pd.DataFrame(rows),
        source_refs=[
            {
                "feed_id": feed_id,
                "revision": feed_revision,
                "coverage_limitation": (
                    "membership_begins_at_first_observed_snapshot; "
                    "absence_is_not_delisting; delisting_returns_unknown"
                ),
            }
        ],
        revision_provenance={
            "provider": "massive",
            "vendor_revision_limit": MASSIVE_REVISION_LIMIT,
            "historical_revision_reconstruction": False,
            "availability_basis": "source_available_at; no_backdated_discovery",
            "delisting_returns": "unknown",
            "documentation": "https://massive.com/docs/rest/stocks/tickers/all-tickers",
        },
    )
