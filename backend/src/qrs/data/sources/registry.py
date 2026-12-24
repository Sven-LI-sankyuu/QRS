"""数据源适配器注册表，对领域层隐藏供应商文件格式和审计细节。"""

from __future__ import annotations

from qrs.data.assets.contracts import DataSourceDefinition
from qrs.data.sources.multi.openbb.definition import OpenBBEquityAdapter
from qrs.data.sources.multi.yahoo.definition import YahooFinanceAdapter
from qrs.data.sources.provider_contracts import PROVIDER_CAPABILITIES

from .base import DataSourceAdapter
from .benchmark import BenchmarkLibraryAdapter
from .factor_values import FactorValuesAdapter

_SOURCES: dict[str, DataSourceAdapter] = {
    "benchmark_library": BenchmarkLibraryAdapter(),
    "yahoo_finance": YahooFinanceAdapter(),
    "factor_values": FactorValuesAdapter(),
    "openbb_yfinance": OpenBBEquityAdapter(),
}


def get_data_source(source_id: str) -> DataSourceAdapter:
    """按稳定 source_id 获取适配器，未知来源明确失败。"""
    if source_id in PROVIDER_CAPABILITIES and source_id not in _SOURCES:
        info = PROVIDER_CAPABILITIES[source_id]
        if not info.get("supports_ingestion", True):
            raise ValueError(
                f"{source_id} 使用显式按需准备：{info['update_description']}；"
                "研究读取尚未开放"
            )
        if source_id == "fred":
            raise ValueError(
                "FRED 使用 fred-as-of 研究读取和 data update --source fred 更新；"
                "行情适配器不适用"
            )
        raise ValueError(
            f"{source_id} 当前提供来源快照，请使用 data ingest/audit/inspect；"
            "正式研究读取尚未开放，更新能力请参见 data update --help"
        )
    try:
        return _SOURCES[source_id]
    except KeyError as exc:
        raise ValueError(f"未知 data source: {source_id}") from exc


def list_data_sources() -> list[DataSourceDefinition]:
    """返回按 source_id 排序的数据源定义。"""
    from qrs.data.research.mixed import get_mixed_data_source

    definitions = [adapter.definition for adapter in _SOURCES.values()]
    definitions.append(get_mixed_data_source("derived").definition)
    definitions.extend(
        DataSourceDefinition(
            source_id=source,
            name=info["name"],
            description=info["description"],
            markets=info["markets"],
            frequencies=info["frequencies"],
            supports_incremental_update=info.get("supports_incremental_update", False),
            update_description=info.get("update_description"),
            data_kinds=info.get("data_kinds", [info["data_kind"]]),
            supports_ingestion=info.get("supports_ingestion", True),
            research_ready=info.get("research_ready", False),
        )
        for source, info in PROVIDER_CAPABILITIES.items()
        if source not in _SOURCES
    )
    return sorted(definitions, key=lambda item: item.source_id)


__all__ = ["DataSourceAdapter", "get_data_source", "list_data_sources"]
