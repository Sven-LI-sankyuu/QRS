"""显式发布和读取因子值，沿用 Dataset / Revision 身份与审计工件。

发布只接受已完成 Run 的指定阶段输出，保存公式、参数、代码和行情来源；
消费端按冻结引用读取完整数值，口径冲突、缺失或损坏直接失败。
"""

from __future__ import annotations

import secrets
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd
from pydantic import Field

from qrs.config import Settings
from qrs.contracts import StrictModel
from qrs.data.assets.access import authorization_scope
from qrs.data.assets.contracts import DatasetRef
from qrs.io import read_json, read_yaml, sha256_file, write_json

if TYPE_CHECKING:
    from qrs.experiment.definition.index import Registry

from qrs.data.assets.paths import resolve_dataset
from qrs.data.sources.factor_values import audit_factor_values


def _factor_source(
    settings: Settings, factor_id: str, experiment: Path | None = None
) -> str | None:
    """发布读取源实验快照，消费读取本次登记或冻结执行中的真实因子版本。"""
    from qrs.factor.definition.registry import FACTORS
    from qrs.storage.plugin_snapshots import (
        freeze_plugins,
        plugin_snapshot_reference,
        plugin_source_identity,
    )

    if factor_id in FACTORS or factor_id == "combined":
        return None
    group = "qrs.factor_plugins"
    reference = (
        plugin_snapshot_reference(experiment)
        if experiment is not None
        else freeze_plugins(settings, identities={(group, factor_id)})
    )
    identity = plugin_source_identity(settings, reference, group, factor_id)
    if identity is None:
        raise ValueError(f"因子值缺少冻结源码身份：{factor_id}")
    return identity


class FactorValuesRef(StrictModel):
    """精确绑定一份派生数据与源输出，标签评价继续读取原行情。"""

    source_id: Literal["factor_values"] = "factor_values"
    dataset_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    revision: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    output_key: str
    stage: Literal["raw", "processed", "combined"] = "raw"


def combination_parameters(
    specification: dict[str, Any], output_key: str, sample: dict[str, Any] | None = None
) -> dict[str, Any]:
    """截取当前输出依赖的子图，剔除数值读取位置，保留计算语义与处理顺序。"""
    leaves = {x["factor_key"]: x for x in specification["factors"]}
    nodes = {x["output_key"]: x for x in specification["combinations"]}
    inputs: dict[str, dict[str, Any]] = {}

    def visit(key: str) -> None:
        """同一输入仅保存一次。"""
        if key in inputs:
            return
        item = dict(leaves[key] if key in leaves else nodes[key])
        item.pop("values_ref", None)
        inputs[key] = item
        if key in nodes:
            for child in item["weights"] if "weights" in item else item["factor_keys"]:
                visit(child)
            if "horizon" in item:
                evaluation = specification["evaluation"]
                item["fit_sample"] = sample
                if evaluation["schema_version"] == "3.0":
                    item["fit_labels"] = [
                        x
                        for x in evaluation["labels"]
                        if x["horizon"] == item["horizon"]
                    ]
                else:
                    item["fit_evaluation"] = evaluation

    visit(output_key)
    return {"inputs": inputs}


def _dependency_sources(
    settings: Settings, parameters: dict[str, Any], experiment: Path | None
) -> dict[str, str | None]:
    """对计算子图中的每个外部插件逐项核对源码、资源和依赖。"""
    return {
        key: _factor_source(settings, item["factor_id"], experiment)
        for key, item in parameters["inputs"].items()
        if item.get("factor_id")
    }


def publish_factor_values(
    settings: Settings,
    registry: Registry,
    run_id: str,
    output_key: str,
    dataset_id: str,
    stage: str = "raw",
) -> dict[str, Any]:
    """从真实成功工件原子发布一个指定阶段的特征 revision，拒绝同名覆盖。"""
    if stage not in ("raw", "processed", "combined"):
        raise ValueError(f"未知因子数值阶段 {stage}")
    run_path = registry.get_run_path(run_id)
    record = read_yaml(run_path / "run.yaml")
    if record["status"] != "completed":
        raise ValueError("只允许发布成功 Run 的数值")
    manifest = read_json(run_path / "manifest.json")
    entry = next(
        item for item in manifest["files"] if item["path"] == "factors.parquet"
    )
    if sha256_file(run_path / "factors.parquet") != entry["sha256"]:
        raise ValueError("源 Run 因子工件完整性损坏")
    files = {item["path"]: item for item in manifest["files"]}
    for name in ["factor_metrics.json"] + (
        ["factor_combination.parquet"] if stage == "combined" else []
    ):
        if name not in files or sha256_file(run_path / name) != files[name]["sha256"]:
            raise ValueError(f"缺少或损坏的源工件 {name}")
    metrics = read_json(run_path / "factor_metrics.json")
    definitions = metrics["definitions"]
    if output_key not in definitions:
        raise ValueError("只能发布有冻结公式身份的因子输出")
    resolved = record["resolved_config"]
    from qrs.data.assets.reference_access import check_run_access

    check_run_access(settings, run_path)
    spec = resolved.get("research_specification") or {}
    parents = {}
    for node in [*spec.get("factors", []), *spec.get("combinations", [])]:
        if ref := node.get("values_ref"):
            key = node.get("factor_key") or node["output_key"]
            if key == output_key and ref["stage"] == stage:
                raise ValueError("引用值无需重复发布")
            parents[key] = ref
    factor_source = _factor_source(
        settings,
        definitions[output_key]["definition"]["factor_id"],
        run_path.parent.parent,
    )
    values = pd.read_parquet(
        run_path / "factors.parquet",
        filters=[("output_key", "==", output_key), ("stage", "==", stage)],
    )
    if values.empty:
        raise ValueError("源 Run 没有指定阶段输出；引用值无需重复发布")
    revision = (
        f"rev-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{secrets.token_hex(3)}"
    )
    reference = FactorValuesRef.model_validate(
        dict(
            dataset_id=dataset_id, revision=revision, output_key=output_key, stage=stage
        )
    )
    root = (
        settings.data_sources_root
        / "factor_values/datasets"
        / reference.dataset_id
        / "revisions"
    )
    root.mkdir(parents=True, exist_ok=True)
    final = root / revision
    temporary = root / f".{revision}.tmp"
    temporary.mkdir()
    try:
        values.to_parquet(temporary / "values.parquet", index=False, compression="zstd")
        path = temporary / "values.parquet"
        published = {
            "authorization_scope": authorization_scope(
                settings, f"native:factor_values/{dataset_id}"
            ),
            "schema_version": "2.0",
            "source_id": "factor_values",
            "dataset_id": dataset_id,
            "revision": revision,
            "created_at": datetime.now(UTC).isoformat(),
            "data_type": "factor_values",
            "stage": stage,
            "source_experiment_id": record["experiment_id"],
            "parents": parents,
            "evaluation": metrics.get("evaluation"),
            "dependency_sources": _dependency_sources(
                settings, definitions[output_key]["parameters"], run_path.parent.parent
            )
            if stage == "combined"
            else {},
            "output_key": output_key,
            "source_run_id": run_id,
            "code_revision": resolved["code_revision"],
            "factor_source_sha256": factor_source,
            "data": metrics.get("factor_data", resolved["data"]),
            "pit_panel": metrics.get("pit_panel"),
            "auxiliary_inputs": resolved.get("auxiliary_fred"),
            "formula": definitions[output_key],
            "files": [
                {
                    "file": "values.parquet",
                    "rows": len(values),
                    "bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            ],
        }
        if stage == "combined":
            parts = pd.read_parquet(
                run_path / "factor_combination.parquet",
                filters=[("output_key", "==", output_key)],
            )
            if parts.empty:
                raise ValueError(f"{output_key} 缺少贡献")
            part_path = temporary / "contributions.parquet"
            parts.to_parquet(part_path, index=False, compression="zstd")
            published["files"].append(
                dict(
                    file=part_path.name,
                    rows=len(parts),
                    bytes=part_path.stat().st_size,
                    sha256=sha256_file(part_path),
                )
            )
        write_json(temporary / "manifest.json", published)
        audit_factor_values(temporary)
        temporary.rename(final)
        registry.register_dataset(published, "passed", final)
    except Exception:
        if temporary.exists():
            shutil.rmtree(temporary)
        raise
    return reference.model_dump(mode="json")


def validate_factor_values_reference(
    settings: Settings,
    reference: FactorValuesRef,
    factor_id: str,
    parameters: dict[str, Any],
    data: DatasetRef,
    code_revision: str,
    *,
    processing: dict[str, Any] | None = None,
    pit_panel: dict[str, Any] | None = None,
    experiment: Path | None = None,
    auxiliary_inputs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """核对实际计算版本；历史查询显式绑定消费实验的冻结源码。"""
    directory = resolve_dataset(
        settings, reference.source_id, reference.dataset_id, reference.revision
    )
    manifest = read_json(directory / "manifest.json")
    report = read_json(directory / "quality_report.json")
    if (
        report["status"] != "passed"
        or report["manifest_sha256"] != sha256_file(directory / "manifest.json")
        or report["values_sha256"] != manifest["files"][0]["sha256"]
    ):
        raise ValueError("派生因子值缺少一致的审计证据")
    if any(
        manifest[key] != getattr(reference, key)
        for key in ["source_id", "dataset_id", "revision", "output_key", "stage"]
    ):
        raise ValueError("派生因子值引用身份不一致")
    formula = manifest["formula"]
    if reference.stage == "combined" and "inputs" in parameters:
        source = formula["parameters"].get("inputs", {})
        current = parameters["inputs"]
        for key in sorted(source.keys() | current.keys()):
            if source.get(key) != current.get(key):
                raise ValueError(
                    f"{reference.output_key} 的输入 {key} 公式或参数不一致"
                )
    if (
        formula["definition"]["factor_id"] != factor_id
        or formula["parameters"] != parameters
    ):
        raise ValueError(f"{reference.output_key} 派生因子值公式或参数不一致")
    if reference.stage == "processed" and formula["processing"] != processing:
        raise ValueError(f"{reference.output_key} 处理顺序或方向不一致")
    if reference.stage == "combined":
        for key, source in _dependency_sources(
            settings, parameters, experiment
        ).items():
            if (
                key not in manifest["dependency_sources"]
                or source != manifest["dependency_sources"][key]
            ):
                raise ValueError(f"{key} 依赖版本不一致")
        path = directory / "contributions.parquet"
        if sha256_file(path) != manifest["files"][1]["sha256"]:
            raise ValueError(f"{reference.output_key} 贡献工件损坏")
    if manifest["code_revision"] != code_revision:
        raise ValueError("派生因子值代码版本与实验不一致")
    if manifest["schema_version"] != "2.0" or "factor_source_sha256" not in manifest:
        raise ValueError("派生因子值缺少冻结源码身份，请从源Run重新发布")
    if manifest["factor_source_sha256"] != _factor_source(
        settings, factor_id, experiment
    ):
        raise ValueError("派生因子值的因子源码、资源或依赖版本与实验不一致")
    if manifest.get("pit_panel") != pit_panel:
        raise ValueError("派生因子值的PIT辅助来源、频率或决策网格不一致")
    if manifest.get("auxiliary_inputs") != auxiliary_inputs:
        raise ValueError("派生因子值的独立辅助输入不一致")
    source = DatasetRef.model_validate(manifest["data"]).model_dump(mode="json")
    actual = data.model_dump(mode="json")
    mismatches = [key for key in actual if source.get(key) != actual[key]]
    if mismatches:
        raise ValueError("派生因子值的计算输入不一致：" + ", ".join(mismatches))
    if (directory / "values.parquet").stat().st_size != manifest["files"][0]["bytes"]:
        raise ValueError("派生因子值文件大小与发布证据不一致")
    if sha256_file(directory / "values.parquet") != manifest["files"][0]["sha256"]:
        raise ValueError("消费的派生因子值内容损坏，请重新审计")
    return manifest


def load_factor_values(
    settings: Settings,
    reference: FactorValuesRef,
    factor_id: str,
    parameters: dict[str, Any],
    data: DatasetRef,
    code_revision: str,
    factor_key: str,
    *,
    processing: dict[str, Any] | None = None,
    pit_panel: dict[str, Any] | None = None,
    instrument_ids: set[str] | None = None,
    auxiliary_inputs: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """读取绑定的数值表并映射实验实例身份，保持来源表原样。"""
    from qrs.data.assets.factor_frame import validate_factor_frame

    validate_factor_values_reference(
        settings,
        reference,
        factor_id,
        parameters,
        data,
        code_revision,
        processing=processing,
        pit_panel=pit_panel,
        auxiliary_inputs=auxiliary_inputs,
    )
    directory = resolve_dataset(
        settings, reference.source_id, reference.dataset_id, reference.revision
    )
    values = pd.read_parquet(directory / "values.parquet")
    validate_factor_frame(values)
    dates = pd.to_datetime(values["date"])
    zone = "UTC" if dates.dt.tz is not None else None
    selected = (dates >= pd.Timestamp(data.start, tz=zone)) & (
        dates < pd.Timestamp(data.end_exclusive, tz=zone)
    )
    if data.frequency in {"1h", "4h"}:
        selected = (dates > pd.Timestamp(data.start, tz=zone)) & (
            dates <= pd.Timestamp(data.end_exclusive, tz=zone)
        )
    if instrument_ids is None:
        from qrs.data.research.frames import panel_frames
        from qrs.data.research.input import prepare_research_input
        from qrs.data.research.pit_panel import PITPanelRequest
        from qrs.factor.definition.base import instrument_id_for_frame

        panel = prepare_research_input(
            settings,
            data,
            PITPanelRequest.model_validate(pit_panel) if pit_panel else None,
        )
        instrument_ids = {
            instrument_id_for_frame(frame, symbol)
            for symbol, frame in panel_frames(panel).items()
        }
    values = values.loc[selected & values["instrument_id"].isin(instrument_ids)].copy()
    if values.empty or set(values.instrument_id) != instrument_ids:
        raise ValueError("派生因子值的标准标的身份与冻结输入不一致")
    values["factor_key"] = factor_key
    values["output_key"] = factor_key
    return values


def referenced_inputs(
    specification: dict[str, Any], sample: dict[str, Any] | None = None
) -> Iterator[dict[str, Any]]:
    """登记和复现按同一规则遍历直接及合成引用。"""
    yield from specification.get("factors", [])
    for combo in specification.get("combinations", []):
        if combo.get("values_ref"):
            yield dict(
                factor_id=combo.get("factor_id") or "combined",
                parameters=combination_parameters(
                    specification, combo["output_key"], sample
                ),
                values_ref=combo["values_ref"],
            )
