"""在完整研究网格共用原始计算、批量执行和处理，评价版本不参与选择。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from qrs.experiment.research.factor_parameters import FactorInstanceConfig

import numpy as np
import pandas as pd

from qrs.data.assets.contracts import DatasetRef
from qrs.data.assets.factor_frame import validate_factor_frame
from qrs.factor.definition.base import (
    FactorContext,
    build_factor_frame,
    instrument_id_for_frame,
)
from qrs.factor.definition.registry import compute_factor, get_factor
from qrs.factor.engine.processing import process_factor_values


def compute_research_factors(
    instances: list[FactorInstanceConfig],
    frames: dict[str, pd.DataFrame],
    context: FactorContext,
    *,
    data_ref: DatasetRef | None = None,
    calendar_name: str = "XNYS",
    membership: pd.DataFrame | None = None,
    exposures: pd.DataFrame | None = None,
    raw_values: dict[str, pd.DataFrame] | None = None,
) -> tuple[
    list[pd.DataFrame], list[pd.DataFrame], dict[str, Any], list[dict[str, Any]]
]:
    """返回原始值、处理值与执行事实；外部数值在编排层完成来源校验后注入。"""
    from qrs.factor.engine.execution import evaluate_batch
    from qrs.factor.engine.expression import (
        SEMANTICS_VERSION,
        canonical_expression_hash,
    )
    from qrs.factor.library.catalogs import formula, panels_from_frames, result_frame

    source_raw = dict(raw_values or {})
    batches: dict[tuple[str, int], dict[str, Any]] = {}
    execution = []
    for item in instances:
        if (
            item.factor_key not in source_raw
            and get_factor(item.factor_id).definition.source_library
        ):
            key = item.parameters["execution_backend"], item.parameters["chunk_rows"]
            batches.setdefault(key, {})[item.factor_key] = formula(item.factor_id)
    for (backend, chunk_rows), formulas in batches.items():
        required = set().union(*(item.root.fields for item in formulas.values()))
        source_frames = {
            symbol: frame.assign(volume=frame.source_volume)
            if "source_volume" in frame
            else frame
            for symbol, frame in frames.items()
        }
        panels = panels_from_frames(source_frames, required)
        batch = evaluate_batch(
            formulas,
            panels,
            membership=membership,
            backend=backend,
            chunk_rows=chunk_rows,
        )
        execution.append(batch.diagnostics)
        for item in instances:
            if item.factor_key in formulas:
                raw = result_frame(
                    item.factor_id,
                    batch.values[item.factor_key],
                    frames,
                    context,
                    states=batch.states[item.factor_key],
                )
                raw["factor_key"] = raw["output_key"] = item.factor_key
                source_raw[item.factor_key] = raw
    observations, processed, definitions = [], [], {}
    for item in instances:
        instance_frames = frames
        if item.factor_id == "expression" and membership is not None:
            instance_frames = {symbol: frame.copy() for symbol, frame in frames.items()}
            for symbol, frame in instance_frames.items():
                excluded = ~frame.date.map(membership[symbol])
                frame.loc[excluded, frame.select_dtypes(include="number").columns] = (
                    np.nan
                )
        if item.factor_key in source_raw:
            raw = source_raw[item.factor_key].copy()
        elif (
            data_ref is not None
            and data_ref.frequency == "1d"
            and get_factor(item.factor_id).definition.dependency_scope.value
            == "single_asset"
        ):
            raw = compute_aligned_factor(
                item.factor_id,
                instance_frames,
                context,
                item.parameters,
                factor_key=item.factor_key,
                data_ref=data_ref,
                calendar_name=calendar_name,
            )
        else:
            raw = compute_factor(
                item.factor_id,
                instance_frames,
                context,
                item.parameters,
                factor_key=item.factor_key,
            )
        clocks = (
            pd.concat(
                [
                    frame[["date", "available_at", "decision_at"]]
                    for frame in frames.values()
                    if "decision_at" in frame
                ]
            )
            if any("decision_at" in frame for frame in frames.values())
            else None
        )
        reused_processed = item.factor_key in source_raw and set(raw.stage) == {
            "processed"
        }
        if clocks is not None and not reused_processed:
            from qrs.factor.definition.base import normalize_bar_keys

            clocks["date"] = normalize_bar_keys(clocks.date)
            decisions = clocks.groupby("date").decision_at.max()
            # 跨标的及递归计算保守地使用此前全部已知输入的可见上界。
            bounds = clocks.groupby("date").available_at.max().sort_index().cummax()
            raw["decision_at"] = pd.to_datetime(raw.date.map(decisions), utc=True)
            raw["available_at"] = pd.concat(
                [
                    pd.to_datetime(raw.available_at, utc=True),
                    pd.to_datetime(raw.date.map(bounds), utc=True),
                ],
                axis=1,
            ).max(axis=1)
            late = raw.available_at.gt(raw.decision_at)
            raw.loc[late, "value"] = np.nan
            raw.loc[late, "status"] = "not_yet_available"
        transformed = (
            raw
            if reused_processed
            else process_factor_values(
                raw, item.processing, exposures=exposures, universe_mask=membership
            )
        )
        if not reused_processed:
            observations.append(raw)
        processed.append(transformed)
        registration = get_factor(item.factor_id)
        definitions[item.factor_key] = {
            "definition": registration.definition.model_dump(mode="json"),
            "parameters": item.parameters,
            "processing": item.processing.model_dump(mode="json"),
            "parameter_schema": registration.parameter_model.model_json_schema(),
        }
        if item.factor_id == "expression":
            definitions[item.factor_key]["expression_lineage"] = {
                "factor_language": item.parameters["factor_language"],
                "semantics_version": SEMANTICS_VERSION,
                "execution_backend": "panel_numpy_f64",
                "canonical_expression_hash": canonical_expression_hash(
                    item.parameters["expression"], item.parameters["factor_language"]
                ),
            }
    return observations, processed, definitions, execution


def compute_aligned_factor(
    factor_id: str,
    frames: dict[str, pd.DataFrame],
    context: FactorContext,
    parameters: dict[str, Any],
    *,
    factor_key: str | None = None,
    data_ref: DatasetRef | None = None,
    calendar_name: str = "XNYS",
) -> pd.DataFrame:
    """在统一研究网格调用已验收公式；动量与波动率使用真实 Alpha 入口。"""
    from qrs.data.research.input import research_calendar
    from qrs.factor.evaluation.alphalens import alpha_series

    parts = []
    dates = pd.concat([frame["date"] for frame in frames.values()])
    calendar = research_calendar(
        calendar_name,
        start=data_ref.start if data_ref else dates.min(),
        end=data_ref.end_exclusive if data_ref else dates.max(),
    )
    registration = get_factor(factor_id)
    if registration.definition.update_rule == "recursive_history":
        aligned = {}
        for symbol, original in frames.items():
            if not {"datetime", "available_at"} <= set(original):
                raise ValueError("递归因子需要标准 Bar 时间及实际 available_at")
            frame = original.copy()
            frame["date"] = pd.to_datetime(frame["date"]).dt.date
            start = data_ref.start if data_ref else min(frame["date"])
            end = (
                pd.Timestamp(data_ref.end_exclusive) - pd.Timedelta(days=1)
                if data_ref
                else max(frame["date"])
            )
            sessions = calendar.sessions_in_range(start, end)
            dates = [item.date() for item in sessions]
            aligned[symbol] = frame.set_index("date").reindex(dates).reset_index()
        result = compute_factor(
            factor_id, aligned, context, parameters, factor_key=factor_key
        )
        decision_times = {
            value: calendar.session_close(pd.Timestamp(value))
            for value in result["date"].unique()
        }
        result["decision_at"] = pd.to_datetime(
            result["date"].map(decision_times), utc=True
        )
        if all("decision_at" in frame for frame in frames.values()):
            clocks = (
                pd.concat([frame[["date", "decision_at"]] for frame in frames.values()])
                .groupby("date")
                .decision_at.max()
            )
            clocks.index = pd.to_datetime(clocks.index).date
            result["decision_at"] = pd.to_datetime(result.date.map(clocks), utc=True)
        warmup = registration.warmup(
            registration.parameter_model.model_validate(parameters)
        )
        observation_index = result.groupby("instrument_id").cumcount()
        missing = result["value"].isna() & (observation_index >= warmup)
        result.loc[missing, "status"] = "input_missing"
        late = result["available_at"] > result["decision_at"]
        result.loc[late, "status"] = "not_yet_available"
        result.loc[late, "value"] = None
        validate_factor_frame(result)
        return result
    for symbol, original in frames.items():
        frame = original.copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.date
        if not {"datetime", "available_at"} <= set(frame):
            raise ValueError("新 Alpha 输入必须含标准 Bar 时间及实际 available_at")
        start = data_ref.start if data_ref else min(frame["date"])
        end = (
            pd.Timestamp(data_ref.end_exclusive) - pd.Timedelta(days=1)
            if data_ref
            else max(frame["date"])
        )
        sessions = calendar.sessions_in_range(start, end)
        dates = [item.date() for item in sessions]
        closes = pd.Series([calendar.session_close(item) for item in sessions])
        frame = frame.set_index("date").reindex(dates).reset_index()
        identifier = instrument_id_for_frame(original, symbol)
        if factor_id in {"price_momentum", "rolling_volatility"}:
            prices = pd.to_numeric(frame["close"], errors="raise")
            if (prices.dropna() <= 0).any():
                raise ValueError("Alpha 输入含非正价格")
            values = alpha_series(prices, factor_id, parameters)
            part = build_factor_frame(
                factor_id,
                {identifier: pd.DataFrame({"date": dates, "value": values})},
                context,
                factor_key=factor_key,
            )
        else:
            registration = get_factor(factor_id)
            frame["instrument_id"] = identifier
            part = registration.compute(
                {symbol: frame},
                registration.parameter_model.model_validate(parameters),
                context,
            ).reset_index(drop=True)
            if factor_key is not None:
                part["factor_key"] = factor_key
                part["output_key"] = factor_key
        available = pd.to_datetime(frame["available_at"], utc=True)
        observed = pd.to_datetime(frame["datetime"], utc=True)
        if (available < observed).any():
            raise ValueError("Alpha 输入的 available_at 早于 observed_at")
        if factor_id == "price_momentum":
            offsets = [parameters["lookback"], parameters.get("skip_recent", 0)]
        else:
            registration = get_factor(factor_id)
            warmup = registration.warmup(
                registration.parameter_model.model_validate(parameters)
            )
            offsets = list(range(warmup + 1))
        part["observed_at"] = (
            pd.concat([observed.shift(offset) for offset in offsets], axis=1)
            .max(axis=1)
            .fillna(closes)
        )
        part["available_at"] = (
            pd.concat([available.shift(offset) for offset in offsets], axis=1)
            .max(axis=1)
            .fillna(closes)
        )
        part["decision_at"] = (
            pd.to_datetime(frame.decision_at, utc=True)
            if "decision_at" in frame
            else closes
        )
        registration = get_factor(factor_id)
        window = registration.warmup(
            registration.parameter_model.model_validate(parameters)
        )
        missing = (
            part["value"].isna() & part["status"].eq("warmup") & (part.index >= window)
        )
        part.loc[missing, "status"] = "input_missing"
        late = part["available_at"] > part["decision_at"]
        part.loc[late, "status"] = "not_yet_available"
        part.loc[late, "value"] = None
        if "observation_complete" in part:
            complete = part["status"].isin(["valid", "confirmed_no_event"])
            part["observation_complete"] = complete
            part.loc[~complete, "event_id"] = None
            part.loc[~complete, "event_revision"] = pd.NA
        validate_factor_frame(part)
        parts.append(part)
    return pd.concat(parts, ignore_index=True)
