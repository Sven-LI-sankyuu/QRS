"""验证并读取正式框架消费的跨频 Dataset。

跨频输入以具名表组成，不伪装成固定证券列表的日线行情。本模块集中管理来源适配器
注册、质量等级、内容哈希和日期边界，Experiment 注册与 Run 执行共享同一校验。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from qrs.config import Settings
from qrs.data.assets.catalog_contracts import read_data_kind
from qrs.data.assets.contracts import CrossFrequencyDatasetRef, DataSourceDefinition
from qrs.data.assets.paths import (
    dataset_file,
    open_verified_dataset_file,
    resolve_dataset,
)
from qrs.io import read_json
from qrs.plugins import plugin_entries


@dataclass(frozen=True)
class MixedDataContract:
    """定义一种跨频输入的文件、版本和日期边界。"""

    data_kind: str
    schema_versions: frozenset[str]
    files: frozenset[str]
    first_bar_summary_key: str
    last_bar_summary_key: str
    session_table: str | None = None


def declared_contracts(factory):
    """核验插件返回的具名表合同，文件须为版本目录内的普通表。"""
    contracts = factory()
    if not isinstance(contracts, dict) or not contracts:
        raise ValueError("跨频插件必须返回非空的具名合同")
    for name, contract in contracts.items():
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(contract, MixedDataContract)
        ):
            raise ValueError("跨频输入合同身份或类型无效")
        read_data_kind(contract.data_kind)
        if (
            (
                contract.session_table is not None
                and f"{contract.session_table}.parquet" not in contract.files
            )
            or not contract.schema_versions
            or not contract.files
            or any(
                Path(file).name != file or not file.endswith(".parquet")
                for file in contract.files
            )
        ):
            raise ValueError("跨频合同缺少版本或文件名无效")
    return contracts


def mixed_contracts() -> dict[str, MixedDataContract]:
    """读取当前工作区登记或冻结快照中的确切合同。"""
    result = {}
    for plugin in plugin_entries("qrs.mixed_data_contracts").values():
        values = declared_contracts(plugin.load())
        if result.keys() & values.keys():
            raise ValueError("跨频输入合同身份重复")
        result.update(values)
    return result


@dataclass(frozen=True)
class MixedDatasetBundle:
    """保存经过复核的跨频输入路径、元数据和具名表。"""

    path: Path
    manifest: dict[str, Any]
    quality_report: dict[str, Any]
    tables: dict[str, pd.DataFrame]


class MixedDataSourceAdapter(ABC):
    """定义动态证券范围跨频数据的最小正式读取接口。"""

    definition: DataSourceDefinition

    @abstractmethod
    def validate_reference(
        self,
        settings: Settings,
        reference: CrossFrequencyDatasetRef,
    ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        """验证精确引用、质量等级和全部内容哈希。"""

    @abstractmethod
    def load_bundle(
        self,
        settings: Settings,
        reference: CrossFrequencyDatasetRef,
        *,
        columns: dict[str, list[str] | None] | None = None,
    ) -> MixedDatasetBundle:
        """读取经过验证的具名跨频表。"""


class DerivedMixedAdapter(MixedDataSourceAdapter):
    """读取本项目从不可变父版本派生的跨频研究输入。"""

    definition = DataSourceDefinition(
        source_id="derived",
        name="Derived cross-frequency datasets",
        description="由已发布来源版本派生并保留完整血缘的跨频研究输入。",
        markets=["us_equity"],
        frequencies=["mixed"],
        supports_incremental_update=False,
        data_kinds=[
            "cross_frequency_bars",
        ],
        supports_ingestion=False,
        research_ready=False,
    )

    def validate_reference(self, settings, reference):
        """版本登记与读取共用完全相同的身份、摘要和表边界检查。"""
        bundle = self.load_bundle(settings, reference, columns={})
        return bundle.path, bundle.manifest, bundle.quality_report

    def load_bundle(self, settings, reference, *, columns=None):
        """在同一组文件描述符上核验整个版本，只解码指定的表和列。"""
        try:
            contract = mixed_contracts()[reference.data_contract]
        except KeyError as exc:
            raise ValueError(
                f"derived 不支持跨频合同: {reference.data_contract}"
            ) from exc
        from qrs.data.assets.reference_access import check_dataset_access

        check_dataset_access(
            settings,
            reference.source_id,
            reference.dataset_id,
            reference.revision,
            "derive",
        )
        path = resolve_dataset(
            settings, reference.source_id, reference.dataset_id, reference.revision
        )
        report = read_json(dataset_file(path, "quality_report.json"))
        with ExitStack() as stack:
            manifest_file = stack.enter_context(
                open_verified_dataset_file(
                    path, "manifest.json", report.get("manifest_sha256")
                )
            )
            manifest = json.load(manifest_file)
            for field in ("source_id", "dataset_id", "revision"):
                expected = getattr(reference, field)
                if manifest.get(field) != expected or report.get(field) != expected:
                    raise ValueError(f"跨频输入 {field} 与配置引用不一致")
            if manifest.get("schema_version") not in contract.schema_versions:
                raise ValueError("跨频输入 schema_version 不受支持")
            if read_data_kind(manifest["data_kind"]) != read_data_kind(
                contract.data_kind
            ):
                raise ValueError("跨频输入 data_kind 与合同不一致")
            if report.get("status") != "passed":
                raise ValueError("跨频输入质量审计没有通过")
            if report.get(reference.quality_requirement) is not True:
                raise ValueError(f"跨频输入不满足 {reference.quality_requirement}")
            entries = manifest.get("files")
            if (
                not isinstance(entries, list)
                or len(entries) != len(contract.files)
                or {item.get("path") for item in entries} != contract.files
            ):
                raise ValueError("跨频输入文件集合与合同不一致")
            summary = read_json(dataset_file(path, "summary.json"))
            first = pd.Timestamp(summary[contract.first_bar_summary_key]).date()
            last = pd.Timestamp(summary[contract.last_bar_summary_key]).date()
            if (
                first != reference.start
                or last < first
                or last >= reference.end_exclusive
            ):
                raise ValueError("跨频引用日期与分钟输入边界不一致")
            batch = _batch.get()
            files = {}
            for entry in entries:
                name = entry["path"]
                handle = stack.enter_context(
                    open_verified_dataset_file(
                        path, name, entry["sha256"], reuse_digest=batch is not None
                    )
                )
                parquet = pq.ParquetFile(handle)
                if parquet.metadata.num_rows != int(entry["rows"]):
                    raise RuntimeError(f"跨频输入读取行数与 manifest 不一致: {name}")
                files[Path(name).stem] = (parquet, entry["sha256"])
            session = contract.session_table or (
                "five_minute_bars" if "five_minute_bars" in files else "one_minute_bars"
            )
            if session not in files or not files[session][0].metadata.num_rows:
                raise RuntimeError("跨频合同缺少分钟行情表")
            _check_dates(files[session][0], reference)
            selected = dict.fromkeys(sorted(files)) if columns is None else columns
            if not selected.keys() <= files.keys():
                raise ValueError("跨频请求包含未声明的表")
            tables = {}
            for name, fields in selected.items():
                parquet, digest = files[name]
                if fields is not None and (
                    not fields
                    or len(set(fields)) != len(fields)
                    or not set(fields) <= set(parquet.schema_arrow.names)
                ):
                    raise ValueError(f"跨频输入 {name} 缺少指定列或存在重复列")
                key = (
                    reference.model_dump_json(),
                    report["manifest_sha256"],
                    name,
                    digest,
                    tuple(fields) if fields else None,
                )
                table = batch["tables"].get(key) if batch else None
                if table is None:
                    table = parquet.read(columns=fields, use_threads=False)
                    if batch and table.get_total_buffer_size() <= batch["remaining"]:
                        batch["tables"][key] = table
                        batch["remaining"] -= table.get_total_buffer_size()
                # 每次独立构造可变视图。禁止把共享列的底层缓冲区交给可写的 NumPy 视图。
                tables[name] = table.to_pandas(use_threads=False)
            if report != read_json(
                path / "quality_report.json"
            ) or summary != read_json(path / "summary.json"):
                raise ValueError("跨频输入资格或边界在读取时变化")
        return MixedDatasetBundle(path, manifest, report, tables)


def _check_dates(parquet, reference):
    """只信任非空日期类型的完整行组统计。其余格式仅解码交易日列。"""
    schema = parquet.schema_arrow
    if "session_date" not in schema.names:
        raise ValueError("分钟行情缺少 session_date")
    bounds = []
    if pa.types.is_date(schema.field("session_date").type):
        index = parquet.schema.names.index("session_date")
        for i in range(parquet.num_row_groups):
            stats = parquet.metadata.row_group(i).column(index).statistics
            if not stats or not stats.has_min_max or stats.null_count != 0:
                bounds.clear()
                break
            bounds.append((stats.min, stats.max))
    if bounds:
        first, last = min(v[0] for v in bounds), max(v[1] for v in bounds)
    else:
        dates = pd.to_datetime(
            parquet.read(columns=["session_date"], use_threads=False)
            .column(0)
            .to_pandas(),
            errors="raise",
        )
        if dates.isna().any():
            raise RuntimeError("跨频分钟表存在空交易日")
        first, last = dates.min().date(), dates.max().date()
    if first != reference.start or last >= reference.end_exclusive:
        raise RuntimeError("跨频分钟表的实际日期超出冻结引用")


_batch = ContextVar("mixed_input_batch", default=None)


@contextmanager
def mixed_input_batch(max_bytes=2 << 30):
    """仅在当前串行批次内复用有界的 Arrow 列，退出或异常时释放所有引用。"""
    if max_bytes < 0:
        raise ValueError("输入预算不得为负")
    batch = {"tables": {}, "remaining": max_bytes}
    token = _batch.set(batch)
    try:
        yield
    finally:
        batch["tables"].clear()
        _batch.reset(token)


_MIXED_SOURCES: dict[str, MixedDataSourceAdapter] = {
    "derived": DerivedMixedAdapter(),
}


def get_mixed_data_source(source_id: str) -> MixedDataSourceAdapter:
    """按稳定来源 ID 返回跨频适配器。"""
    try:
        return _MIXED_SOURCES[source_id]
    except KeyError as exc:
        raise ValueError(f"未知 mixed data source: {source_id}") from exc


def validate_mixed_dataset_ref(
    settings: Settings,
    reference: CrossFrequencyDatasetRef,
) -> dict[str, Any]:
    """验证跨频引用并返回 manifest。"""
    _, manifest, _ = get_mixed_data_source(reference.source_id).validate_reference(
        settings, reference
    )
    return manifest


def load_mixed_dataset(
    settings: Settings,
    reference: CrossFrequencyDatasetRef,
    *,
    columns: dict[str, list[str] | None] | None = None,
) -> MixedDatasetBundle:
    """省略 columns 读取全部表，空字典只核验完整版本，表名对应 None 表示全列。"""
    return get_mixed_data_source(reference.source_id).load_bundle(
        settings, reference, columns=columns
    )
