"""登记发行清单声明的来源公式，复用同一参数合同和批量计算入口。

目录 JSON 是发行资源和冻结源码的一部分。每项保留独立 Factor 身份，
计算节点共享不会合并来源身份或减少完整目录的验收分母。
"""

from __future__ import annotations

import json
from functools import lru_cache, partial
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from qrs.factor.definition.base import (
    FactorContext,
    FactorDefinition,
    FactorDependencyScope,
    FactorDirection,
    FactorPrimaryKind,
    FactorRegistration,
    FactorTags,
    build_factor_frame,
    instrument_id_for_frame,
)

from ...engine.execution import evaluate_batch
from ...engine.syntax import compile_formula


def catalog_sizes() -> dict[str, int]:
    """从发行验收合同取得各来源公式数，缺少任一声明资源即失败。"""
    contract = json.loads(
        (Path(__file__).parent / "benchmark-contract.json").read_text()
    )
    sizes = contract["sources"]
    if not sizes or sum(sizes.values()) != contract["formula_count"]:
        raise ValueError("发行合同的来源公式数不一致")
    return sizes


SIZES = catalog_sizes()
UNITS = {
    "open": "same_basis_price",
    "high": "same_basis_price",
    "low": "same_basis_price",
    "close": "same_basis_price",
    "volume": "shares_compatible_with_price_basis",
    "vwap": "actual_volume_weighted_same_basis_price",
    "amt": "actual_currency_turnover",
    "market_cap": "PIT_market_cap_currency",
    "sector": "PIT_sector_key",
    "industry": "PIT_industry_key",
    "subindustry": "PIT_subindustry_key",
}


class ParameterModel(BaseModel):
    """冻结来源公式的设备、精度和滚动时间块大小。"""

    model_config = ConfigDict(extra="forbid")
    execution_backend: Literal["numpy_f64", "torch_cuda_f64"] = Field(
        default="numpy_f64", description="显式数值后端；均使用64位浮点，GPU缺失直接失败"
    )
    chunk_rows: int = Field(
        default=256,
        ge=1,
        le=100000,
        description="滚动算子每个时间块的bar数，保留完整窗口和完整截面",
    )
    input_frequency: Literal["native", "1d", "10m", "4h", "1h"] = Field(
        default="native",
        description="native要求原论文频率；显式1d或10m表示冻结以bar为单位的异频研究，来源原生频率继续保留",
    )


@lru_cache(maxsize=3)
def catalog(source: str) -> dict:
    """读取并核对发行目录身份集合，拒绝未知来源或不完整资源。"""
    if source not in SIZES:
        raise ValueError(f"未知来源目录: {source}")
    path = Path(__file__).parent / f"{source}.json"
    payload = json.loads(path.read_text())
    entries = payload["entries"]
    if (
        payload["source"] != source
        or len(entries) != SIZES[source]
        or len({entry["factor_id"] for entry in entries}) != SIZES[source]
    ):
        raise ValueError(f"来源目录不完整或身份重复: {source}")
    return payload


@lru_cache(maxsize=1)
def entries() -> dict[str, dict]:
    """按稳定因子身份索引全部已登记项目，保留来源和顺序。"""
    return {
        entry["factor_id"]: {**entry, "source": source}
        for source in SIZES
        for entry in catalog(source)["entries"]
    }


@lru_cache(maxsize=369)
def formula(factor_id: str):
    """编译并核对冻结的数学身份，资源损坏时明确失败。"""
    entry = entries()[factor_id]
    result = compile_formula(entry["expression"], entry["source"])
    if result.canonical_hash != entry["canonical_hash"]:
        raise ValueError(f"来源公式与冻结数学身份冲突: {factor_id}")
    return result


def panels_from_frames(frames, fields):
    """按完整 bar 键装配宽表，日内时间戳保留时区与纳秒。"""
    grid = sorted({day for frame in frames.values() for day in frame.date})
    panels = {}
    for field in fields:
        if any(field not in frame for frame in frames.values()):
            raise ValueError(f"来源公式缺少真实输入字段: {field}")
        panels[field] = pd.DataFrame(
            {
                symbol: pd.Series(frame[field].to_numpy(), index=frame.date).reindex(
                    grid
                )
                for symbol, frame in frames.items()
            },
            index=grid,
        )
    return panels


def compute(factor_id, frames, parameters: BaseModel, context: FactorContext):
    """单项调用复用批量引擎；正式整库研究由编排层批量执行。"""
    parsed = ParameterModel.model_validate(parameters.model_dump())
    compiled = formula(factor_id)
    panels = panels_from_frames(frames, compiled.root.fields)
    batch = evaluate_batch(
        {factor_id: compiled},
        panels,
        backend=parsed.execution_backend,
        chunk_rows=parsed.chunk_rows,
    )
    return result_frame(
        factor_id,
        batch.values[factor_id],
        frames,
        context,
        states=batch.states[factor_id],
    )


def result_frame(factor_id, values, frames, context, *, states=None):
    """把来源数值装配为现有 Factor 标准长表。"""
    result = build_factor_frame(
        factor_id,
        {
            instrument_id_for_frame(frame, symbol): pd.DataFrame(
                {"date": values.index, "value": values[symbol].to_numpy()}
            )
            for symbol, frame in frames.items()
        },
        context,
    )
    if states is not None:
        columns = {
            symbol: instrument_id_for_frame(frame, symbol)
            for symbol, frame in frames.items()
        }
        flat = (
            states.rename(columns=columns)
            .rename_axis(index="date", columns="instrument_id")
            .stack()
            .rename("computed_status")
            .reset_index()
        )
        from qrs.factor.definition.base import normalize_bar_keys

        flat["date"] = normalize_bar_keys(flat.date)
        result = result.merge(flat, on=["date", "instrument_id"], validate="one_to_one")
        result["status"] = result.pop("computed_status")
    return result


def warmup(factor_id, parameters):
    """从冻结目录返回历史长度，不重复解析369份公式。"""
    return entries()[factor_id]["history_bars"]


def registrations() -> dict[str, FactorRegistration]:
    """把数据驱动来源逐项注册到唯一 Factor 目录。"""
    result = {}
    for factor_id, entry in entries().items():
        metadata = {
            key: value
            for key, value in catalog(entry["source"]).items()
            if key != "entries"
        }
        definition = FactorDefinition(
            schema_version="3.0",
            factor_id=factor_id,
            name=entry["name"],
            description=(
                f"{entry['source']} 来源条目 {entry['original_id']}。"
                "按冻结来源公式及版本化数值规则执行，输入必须符合价格、成交与历史成员合同。"
                "数值有效性与预测关系分别检验。"
            ),
            formula=entry.get("original_formula", entry["expression"]),
            direction=FactorDirection.UNKNOWN,
            primary_kind=FactorPrimaryKind.STATE,
            tags=FactorTags(
                source=["market"],
                theme=["return"],
                method=["rolling", "cross_sectional"],
            ),
            dependency_scope=FactorDependencyScope.CROSS_ASSET,
            update_rule="recursive_history"
            if entry["recursive"]
            else "on_complete_bar",
            input_frequency=metadata["frequency"],
            output_frequency=metadata["frequency"],
            data_requirements=["date", *entry["fields"]],
            field_units={field: UNITS[field] for field in entry["fields"]},
            output_unit="source_formula_defined",
            time_rule="仅消费完整已收盘bar及决策时可知参考数据；横截面节点使用当时合格成员，窗口按bar计量；递归平滑使用完整历史前缀。",
            default_parameters={},
            module_path=__name__,
            source_library=entry["source"],
            source_metadata={
                **metadata,
                **{
                    key: entry[key]
                    for key in (
                        "original_id",
                        "order",
                        "semantics_version",
                        "history_bars",
                        "canonical_hash",
                        "corrections",
                    )
                },
                "execution_backends": ["numpy_f64", "torch_cuda_f64"],
            },
        )
        result[factor_id] = FactorRegistration(
            definition,
            ParameterModel,
            partial(compute, factor_id),
            partial(warmup, factor_id),
        )
    return result
