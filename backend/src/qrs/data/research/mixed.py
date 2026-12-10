"""验证并读取正式框架消费的跨频 Dataset。

跨频输入以具名表组成，不伪装成固定证券列表的日线行情。本模块集中管理来源适配器
注册、质量等级、内容哈希和日期边界，Experiment 注册与 Run 执行共享同一校验。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from qrs.config import Settings
from qrs.data.assets.catalog_contracts import read_data_kind
from qrs.data.assets.contracts import CrossFrequencyDatasetRef, DataSourceDefinition
from qrs.data.assets.paths import resolve_dataset
from qrs.io import read_json, sha256_file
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

    def validate_reference(
        self,
        settings: Settings,
        reference: CrossFrequencyDatasetRef,
    ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        """验证跨频版本的身份、资格和文件集合。"""
        try:
            contract = mixed_contracts()[reference.data_contract]
        except KeyError as exc:
            raise ValueError(
                f"derived 不支持跨频合同: {reference.data_contract}"
            ) from exc
        path = resolve_dataset(
            settings,
            reference.source_id,
            reference.dataset_id,
            reference.revision,
        )
        manifest = read_json(path / "manifest.json")
        report = read_json(path / "quality_report.json")
        identity = {
            "source_id": reference.source_id,
            "dataset_id": reference.dataset_id,
            "revision": reference.revision,
        }
        for field, expected in identity.items():
            if manifest.get(field) != expected or report.get(field) != expected:
                raise ValueError(f"跨频输入 {field} 与配置引用不一致")
        if manifest.get("schema_version") not in contract.schema_versions:
            raise ValueError("跨频输入 schema_version 不受支持")
        if read_data_kind(manifest["data_kind"]) != read_data_kind(contract.data_kind):
            raise ValueError("跨频输入 data_kind 与合同不一致")
        if report.get("status") != "passed":
            raise ValueError("跨频输入质量审计没有通过")
        readiness = reference.quality_requirement
        if report.get(readiness) is not True:
            raise ValueError(f"跨频输入不满足 {readiness}")
        if report.get("manifest_sha256") != sha256_file(path / "manifest.json"):
            raise ValueError("跨频输入 manifest 与质量报告哈希不一致")
        entries = manifest.get("files")
        if not isinstance(entries, list):
            raise ValueError("跨频输入 manifest 缺少文件清单")
        names = {str(item.get("path")) for item in entries}
        if names != contract.files:
            raise ValueError("跨频输入文件集合与合同不一致")
        for entry in entries:
            file_path = path / str(entry["path"])
            if not file_path.is_file():
                raise FileNotFoundError(f"跨频输入文件不存在: {file_path}")
            if sha256_file(file_path) != entry.get("sha256"):
                raise ValueError(f"跨频输入文件哈希不一致: {entry['path']}")
        summary = read_json(path / "summary.json")
        first = pd.Timestamp(summary[contract.first_bar_summary_key]).date()
        last = pd.Timestamp(summary[contract.last_bar_summary_key]).date()
        if first != reference.start or last >= reference.end_exclusive:
            raise ValueError(
                "跨频引用日期与分钟输入边界不一致: "
                f"实际 [{first}, {last}]，引用 "
                f"[{reference.start}, {reference.end_exclusive})"
            )
        return path, manifest, report

    def load_bundle(
        self,
        settings: Settings,
        reference: CrossFrequencyDatasetRef,
    ) -> MixedDatasetBundle:
        """加载合同声明的全部表，并复核 manifest 行数。"""
        path, manifest, report = self.validate_reference(settings, reference)
        rows = {str(item["path"]): int(item["rows"]) for item in manifest["files"]}
        contract = mixed_contracts()[reference.data_contract]
        tables = {
            name.removesuffix(".parquet"): pd.read_parquet(path / name)
            for name in sorted(contract.files)
        }
        for name, frame in tables.items():
            file_name = f"{name}.parquet"
            if len(frame) != rows[file_name]:
                raise RuntimeError(f"跨频输入读取行数与 manifest 不一致: {file_name}")
        bars = (
            tables[contract.session_table]
            if contract.session_table
            else tables.get("five_minute_bars", tables.get("one_minute_bars"))
        )
        if bars is None or bars.empty:
            raise RuntimeError("跨频合同缺少分钟行情表")
        dates = pd.to_datetime(bars["session_date"], errors="raise").dt.date
        if dates.min() != reference.start or dates.max() >= reference.end_exclusive:
            raise RuntimeError("跨频分钟表的实际日期超出冻结引用")
        return MixedDatasetBundle(path, manifest, report, tables)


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
) -> MixedDatasetBundle:
    """通过来源注册表读取跨频 Dataset。"""
    return get_mixed_data_source(reference.source_id).load_bundle(settings, reference)
