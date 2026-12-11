"""提供事件修订适配和相对事件路径的纯研究工具。"""

from __future__ import annotations

import pandas as pd

EVENT_INPUT_COLUMNS = [
    "event_id",
    "event_revision",
    "instrument_id",
    "observed_at",
    "available_at",
    "intensity",
    "observation_complete",
]


def declared_event_frame(records):
    """无成熟事件时仍输出有完整结构的空表，保留零事件的真实含义。"""
    if records:
        return pd.DataFrame(records)
    types = {
        name: "string"
        for name in [
            "event_id",
            "instrument_id",
            "output_key",
            "stage",
            "label_key",
            "segment",
            "method",
            "date",
            "overlap_policy",
        ]
    }
    types.update(
        {
            name: "int64"
            for name in [
                "event_revision",
                "relative_period",
                "horizon",
                "trigger_count",
                "observable_count",
            ]
        }
    )
    types.update(
        {
            name: "datetime64[ns, UTC]"
            for name in ["event_at", "decision_at", "label_mature_at"]
        }
    )
    types["path_return"] = "float64"
    return pd.DataFrame({name: pd.Series(dtype=dtype) for name, dtype in types.items()})


def normalize_event_records(records: pd.DataFrame) -> pd.DataFrame:
    """严格校验公告式事件身份和修订时序，并保留每个历史版本。"""
    missing = sorted(set(EVENT_INPUT_COLUMNS) - set(records.columns))
    if missing:
        raise ValueError(f"事件记录缺少字段: {missing}")
    result = records[EVENT_INPUT_COLUMNS].copy()
    result["event_id"] = result["event_id"].astype(str)
    result["instrument_id"] = result["instrument_id"].astype(str)
    result["event_revision"] = pd.to_numeric(
        result["event_revision"], errors="raise", downcast="integer"
    )
    result["observed_at"] = pd.to_datetime(
        result["observed_at"], utc=True, errors="raise"
    )
    result["available_at"] = pd.to_datetime(
        result["available_at"], utc=True, errors="raise"
    )
    if result.duplicated(["event_id", "event_revision"]).any():
        raise ValueError("事件身份和修订版本不能重复")
    if (result["event_revision"] < 1).any():
        raise ValueError("event_revision 必须从 1 开始")
    if (result["available_at"] < result["observed_at"]).any():
        raise ValueError("事件可用时间不能早于观测时间")
    for event_id, group in result.groupby("event_id", sort=False):
        revisions = group.sort_values("event_revision")
        if revisions["event_revision"].tolist() != list(range(1, len(revisions) + 1)):
            raise ValueError(f"事件 {event_id} 的修订版本不连续")
        if not revisions["available_at"].is_monotonic_increasing:
            raise ValueError(f"事件 {event_id} 的修订可用时间没有递增")
        if revisions["instrument_id"].nunique() != 1:
            raise ValueError(f"事件 {event_id} 的资产身份发生变化")
    numeric = pd.to_numeric(result["intensity"], errors="raise")
    result["intensity"] = numeric
    return result.sort_values(
        ["available_at", "event_id", "event_revision"]
    ).reset_index(drop=True)


def event_path_rows(
    observations: pd.DataFrame,
    frames: dict[str, pd.DataFrame],
    *,
    before: int = 2,
    after: int = 5,
) -> pd.DataFrame:
    """为可见触发事件生成相对交易期价格路径和可审计样本计数。"""
    triggers = observations.loc[observations["event_id"].notna()]
    observable = int(observations["observation_complete"].fillna(False).sum())
    rows: list[dict[str, object]] = []
    by_instrument: dict[str, pd.DataFrame] = {}
    for symbol, frame in frames.items():
        instrument_id = (
            str(frame["instrument_id"].iloc[0]) if "instrument_id" in frame else symbol
        )
        normalized = frame.copy()
        normalized["date"] = pd.to_datetime(normalized["date"], errors="raise").dt.date
        normalized["close"] = pd.to_numeric(normalized["close"], errors="raise")
        by_instrument[instrument_id] = normalized.reset_index(drop=True)
    for trigger in triggers.to_dict(orient="records"):
        instrument_id = str(trigger["instrument_id"])
        frame = by_instrument[instrument_id]
        matches = frame.index[frame["date"] == trigger["date"]].tolist()
        if len(matches) != 1:
            raise ValueError(f"事件 {trigger['event_id']} 无法映射到唯一行情日期")
        anchor = matches[0]
        anchor_price = float(frame.loc[anchor, "close"])
        for relative_period in range(-before, after + 1):
            index = anchor + relative_period
            if index < 0 or index >= len(frame):
                continue
            rows.append(
                {
                    "output_key": trigger["output_key"],
                    "event_id": trigger["event_id"],
                    "event_revision": int(trigger["event_revision"]),
                    "instrument_id": instrument_id,
                    "event_at": trigger["available_at"],
                    "relative_period": relative_period,
                    "path_return": float(frame.loc[index, "close"] / anchor_price - 1),
                    "trigger_count": len(triggers),
                    "observable_count": observable,
                    "overlap_policy": "keep_each_event",
                }
            )
    return pd.DataFrame(rows)


def declared_event_paths(observations, frames, label, calendar_dates):
    """只为完整成熟窗口生成开盘或收盘路径，同时保留每次触发的不可评价原因。"""
    if not {"event_id", "event_revision", "observation_complete"} <= set(observations):
        raise ValueError("事件分析需要原生事件身份和完整观察状态")
    triggered = observations.loc[
        observations.event_id.notna()
        & observations.value.notna()
        & observations.observation_complete.fillna(False)
    ]
    sources = {}
    for symbol, frame in frames.items():
        identifier = (
            str(frame.instrument_id.iloc[0]) if "instrument_id" in frame else symbol
        )
        source = frame.copy()
        source["date"] = pd.to_datetime(source.date).dt.strftime("%Y-%m-%d")
        sources[identifier] = source.set_index("date").reindex(calendar_dates)
    cohorts = []
    paths = []
    for row in triggered.to_dict(orient="records"):
        source = sources[row["instrument_id"]]
        anchor = calendar_dates.index(row["date"])
        start = anchor + label.entry_lag
        window = source.iloc[start : start + label.horizon + 1]
        record = {
            **row,
            "label_value": None,
            "label_mature_at": pd.NaT,
            "path_status": "label_not_mature",
        }
        if len(window) == label.horizon + 1:
            prices = pd.to_numeric(window[label.exit_price], errors="raise")
            entry = float(window[label.entry_price.removeprefix("next_")].iloc[0])
            times = pd.to_datetime(window.available_at, utc=True)
            if (
                pd.notna(entry)
                and entry > 0
                and prices.notna().all()
                and times.notna().all()
                and prices.gt(0).all()
            ):
                record.update(
                    label_value=float(prices.iloc[-1] / entry - 1),
                    label_mature_at=times.max(),
                    path_status="defined",
                )
                if pd.isna(row["label_entry_at"]) or pd.Timestamp(
                    row["decision_at"]
                ) >= pd.Timestamp(row["label_entry_at"]):
                    record.update(
                        label_value=None, path_status="decision_not_before_entry"
                    )
                else:
                    for offset, price in enumerate(prices):
                        paths.append(
                            {
                                "event_id": row["event_id"],
                                "event_revision": int(row["event_revision"]),
                                "instrument_id": row["instrument_id"],
                                "event_at": row["available_at"],
                                "relative_period": offset,
                                "path_return": float(price / entry - 1),
                                "label_mature_at": times.max(),
                            }
                        )
            else:
                record["path_status"] = "path_input_missing"
        cohorts.append(record)
    columns = [*observations.columns, "path_status"]
    return pd.DataFrame(cohorts) if cohorts else pd.DataFrame(
        columns=columns
    ), pd.DataFrame(paths)
