"""管理确定性回测结果的磁盘占用和显式冷却。

扫描阶段只读取 Run、Experiment、数据版本和 Git 对象；清理阶段仅在完整重算配方
可用时，把保留期以外的结果工件转为温态或冷态，并保留原始 manifest 供审计。
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.contracts import ExternalDatasetRef
from qrs.experiment.artifacts.lifecycle import (
    CORE_FILES,
    core_available,
    required_core_files,
)
from qrs.experiment.definition.contracts import RunRecord
from qrs.experiment.definition.index import Registry
from qrs.experiment.runs.frozen_replay import replay_frozen, verified_source
from qrs.experiment.runs.reproducibility import verify_backtest_inputs
from qrs.io import (
    file_lock,
    read_json,
    read_yaml,
    sha256_file,
    write_json,
)
from qrs.storage.observation import directory_storage

STATE_FILE = "artifact_state.json"
PRESERVED_FILES = {"run.yaml", "manifest.json", STATE_FILE}
LOGGER = logging.getLogger(__name__)


def _manifest_outputs(
    run_path: Path,
    *,
    allow_missing: bool = False,
    verify_contents: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """校验完整清单，返回仍保留且可由原配方重算的工件。"""
    entries, problems = _manifest_entries(run_path)
    outputs: list[dict[str, Any]] = []
    for name, raw in entries.items():
        path = run_path / name
        if not path.is_file():
            if not allow_missing or name == "run.yaml":
                problems.append(f"结果工件缺失: {name}")
            continue
        if path.stat().st_size != raw["bytes"] or (
            verify_contents and sha256_file(path) != raw["sha256"]
        ):
            problems.append(f"结果工件与原清单不一致: {name}")
            continue
        if name not in PRESERVED_FILES:
            outputs.append(raw)
    return outputs, problems


def _valid_artifact_path(name: str) -> bool:
    """允许根级工件与同次运行的规范包目录，拒绝绝对路径和上级跳转。"""
    path = Path(name)
    parts = path.parts
    return (
        bool(parts)
        and not path.is_absolute()
        and path.as_posix() == name
        and all(part not in {"", ".", ".."} for part in parts)
        and (
            len(parts) == 1
            or len(parts) == 2
            and parts[0] == "canonical"
            or len(parts) == 3
            and parts[:2] == ("canonical", "raw")
        )
    )


def _manifest_entries(run_path: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """验证清单身份、路径和摘要字段，允许冷态工件暂缺。"""
    manifest_path = run_path / "manifest.json"
    if not manifest_path.is_file():
        return {}, ["缺少成功 Run manifest"]
    manifest = read_json(manifest_path)
    entries: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    if manifest.get("run_id") != run_path.name:
        problems.append("manifest Run 身份与目录不一致")
    files = manifest.get("files")
    if not isinstance(files, list):
        return {}, ["manifest 缺少文件列表"]
    for raw in files:
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("path"), str)
            or not isinstance(raw.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", raw["sha256"])
            or not isinstance(raw.get("bytes"), int)
            or raw["bytes"] < 0
        ):
            problems.append("manifest 文件项格式无效")
            continue
        relative = Path(raw["path"])
        if not _valid_artifact_path(raw["path"]):
            problems.append(f"manifest 包含越界路径: {relative}")
            continue
        if raw["path"] in entries or raw["path"] in {"manifest.json", STATE_FILE}:
            problems.append(f"manifest 含重复或保留的路径: {relative}")
            continue
        if any(
            (run_path / Path(*relative.parts[:i])).is_symlink()
            for i in range(1, len(relative.parts) + 1)
        ):
            problems.append(f"结果工件不能是符号链接: {relative}")
            continue
        entries[raw["path"]] = raw
    if not {"run.yaml", "metrics.json", "equity.parquet"} <= entries.keys():
        problems.append("manifest 缺少 Run 记录、指标或账户时序")
    return entries, problems


def inspect_run_for_cooling(
    settings: Settings,
    run_path: Path,
    cutoff: datetime,
    tier: str = "cold",
) -> dict[str, Any]:
    """判断一个 Run 是否可安全冷却，并返回机器可读原因。"""
    record = RunRecord.model_validate(read_yaml(run_path / "run.yaml"))
    state_path = run_path / STATE_FILE
    result: dict[str, Any] = {
        "run_id": record.run_id,
        "experiment_id": record.experiment_id,
        "finished_at": record.finished_at.isoformat() if record.finished_at else None,
        "eligible": False,
        "reclaimable_bytes": 0,
        "reasons": [],
    }
    reasons: list[str] = result["reasons"]
    if (
        record.run_id != run_path.name
        or record.experiment_id != run_path.parents[1].name
        or run_path.parents[2].resolve() != settings.experiments_root.resolve()
        or any(
            path.is_symlink()
            for path in (run_path, run_path.parent, run_path.parents[1])
        )
    ):
        reasons.append("Run 身份、归属或路径与冻结目录不一致")
        return result
    if (
        isinstance(record.resolved_config.data, ExternalDatasetRef)
        or (run_path / "raw").exists()
        or (run_path / "events.sqlite3").exists()
    ):
        reasons.append("独立引擎（含 MT5）原生报告与成交属于不可在本平台重算的来源事实")
        return result
    state = read_json(state_path) if state_path.is_file() else None
    state_name = state.get("state") if state else None
    if state_name == "cooling" and (state or {}).get("target_tier", "cold") != tier:
        reasons.append("已有未完成清理，须沿原 target_tier 接续")
        return result
    if state_name == "cold":
        reasons.append("结果已经处于 cold 状态")
        return result
    if state is not None and state_name not in {"hot", "warm", "cooling"}:
        reasons.append(f"无法识别的工件状态: {state_name}")
        return result
    if record.status.value != "completed" or record.finished_at is None:
        reasons.append("只清理已有完成时间的成功回测")
    elif record.finished_at > cutoff:
        reasons.append("完成时间尚未超过保留期")
    if record.resolved_config.mode.value != "backtest":
        reasons.append("模拟或实盘执行事实禁止清理")
    if reasons:
        return result
    try:
        verified_source(settings, run_path, record)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        reasons.append("代码 revision 不是本地可恢复的干净 Git 提交")
        reasons.append(f"共享或历史源码也不可验证: {exc}")
        return result
    try:
        verify_backtest_inputs(settings, record.resolved_config)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        reasons.append(f"重算依赖不可用: {exc}")
        return result
    outputs, manifest_problems = _manifest_outputs(
        run_path, allow_missing=state_name in {"cooling", "warm"}, verify_contents=True
    )
    reclaimable = {
        "warm": sum(
            int(entry["bytes"]) for entry in outputs if entry["path"] not in CORE_FILES
        ),
        "cold": sum(int(entry["bytes"]) for entry in outputs),
    }
    if tier == "warm" or core_available(state) and state_name == "warm":
        for name in required_core_files(state) - {"manifest.json"}:
            if not (run_path / name).is_file():
                manifest_problems.append(f"温态轻核心缺失: {name}")
    if tier == "warm":
        outputs = [item for item in outputs if item["path"] not in CORE_FILES]
    reasons.extend(manifest_problems)
    if not reasons:
        if not all((run_path / name).is_file() for name in CORE_FILES):
            reclaimable["warm"] = 0
        result["reclaimable_bytes_by_tier"] = reclaimable
    if not outputs and state_name != "cooling":
        reasons.append("没有可冷却的结果工件")
    if reasons:
        return result
    result["eligible"] = True
    result["reclaimable_bytes"] = sum(
        (run_path / str(item["path"])).stat().st_size for item in outputs
    )
    return result


def storage_report(
    settings: Settings,
    retention_days: int = 30,
    now: datetime | None = None,
    *,
    tier: str = "warm",
    candidates_only: bool = False,
) -> dict[str, Any]:
    """扫描全部 Run，报告空间、候选项和拒绝原因，不修改任何文件。"""
    if retention_days < 1:
        raise ValueError("retention_days 必须大于等于 1")
    if tier not in {"warm", "cold"}:
        raise ValueError("tier 必须为 warm 或 cold")
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=retention_days)
    inspections: list[dict[str, Any]] = []
    total_bytes = 0
    for run_yaml in sorted(settings.experiments_root.glob("*/runs/*/run.yaml")):
        run_path = run_yaml.parent
        if run_path.name.startswith("."):
            continue
        if not candidates_only:
            total_bytes += sum(
                path.stat().st_size for path in run_path.rglob("*") if path.is_file()
            )
        inspections.append(inspect_run_for_cooling(settings, run_path, cutoff, tier))
    candidates = [item for item in inspections if item["eligible"]]
    estimates = {
        tier: sum(
            item.get("reclaimable_bytes_by_tier", {}).get(tier, 0)
            for item in inspections
        )
        for tier in ("warm", "cold")
    }
    return {
        "schema_version": "1.0",
        "tier": tier,
        "storage": None
        if candidates_only
        else directory_storage(settings.storage_root),
        "volume_scan_skipped": candidates_only,
        "reclaimable_bytes_by_tier": estimates,
        "generated_at": current.isoformat(),
        "retention_days": retention_days,
        "cutoff": cutoff.isoformat(),
        "run_count": len(inspections),
        "run_storage_bytes": None if candidates_only else total_bytes,
        "candidate_count": len(candidates),
        "reclaimable_bytes": sum(item["reclaimable_bytes"] for item in candidates),
        "candidates": candidates,
        "blocked": [item for item in inspections if not item["eligible"]],
        "orphan_jobs": orphan_jobs_report(settings),
    }


def orphan_jobs_report(settings: Settings) -> dict:
    """报告历史任务目录；缺少完整引用与写者证明的对象一律保留。"""
    roots = [settings.storage_root / "data_jobs", settings.storage_root / "tmp"]
    items = [
        {
            "directory": str(path.relative_to(settings.storage_root)),
            "eligible": False,
            "reason": "unverified_persistent_references_and_active_writers",
        }
        for root in roots
        if root.is_dir()
        for path in sorted(root.iterdir())
    ]
    return {
        "scope": "legacy_jobs_and_temporary_shards",
        "mode": "report_only",
        "candidate_count": 0,
        "blocked": items,
        "required_reference_scopes": [
            "experiments",
            "runs",
            "deployment_releases",
            "data_revisions",
            "parent_revisions",
            "source_snapshots",
            "active_writers",
        ],
    }


def cool_runs(
    settings: Settings,
    registry: Registry,
    retention_days: int = 30,
    run_ids: set[str] | None = None,
    now: datetime | None = None,
    *,
    tier: str = "cold",
) -> dict[str, Any]:
    """冷却所有合格候选或显式 Run 集合，并同步清空 Registry 指标缓存。"""
    with file_lock(registry.run_lock_path, shared=True):
        return _cool_runs(settings, registry, retention_days, run_ids, now, tier)


def _cool_runs(
    settings: Settings,
    registry: Registry,
    retention_days: int,
    run_ids: set[str] | None,
    now: datetime | None,
    tier: str,
) -> dict[str, Any]:
    """逐项确认工件，清理期间保持 Registry 与最终 Run 的发布边界。"""
    report = storage_report(settings, retention_days, now, tier=tier)
    candidates = report["candidates"]
    if run_ids is not None:
        known = {str(item["run_id"]) for item in candidates}
        missing = sorted(run_ids - known)
        if missing:
            raise ValueError(f"指定 Run 不在安全候选中: {missing}")
        candidates = [item for item in candidates if item["run_id"] in run_ids]
    cooled: list[dict[str, Any]] = []
    for item in candidates:
        run_path = registry.get_run_path(str(item["run_id"]))
        with file_lock(_artifact_lock(run_path)):
            inspection = inspect_run_for_cooling(
                settings, run_path, datetime.fromisoformat(report["cutoff"]), tier
            )
            if not inspection["eligible"]:
                raise RuntimeError(f"清理前资格发生变化: {inspection['reasons']}")
            cooled.append(_cool_run(registry, run_path, retention_days, item, tier))
    return {
        "schema_version": "1.0",
        "cooled_count": len(cooled),
        "reclaimed_bytes": sum(item["reclaimed_bytes"] for item in cooled),
        "cooled": cooled,
    }


def _artifact_lock(run_path: Path) -> Path:
    """提供清理、登记和恢复共用的单 Run 工件锁。"""
    return run_path.parent / f".{run_path.name}.artifacts.lock"


def _cool_run(
    registry: Registry,
    run_path: Path,
    retention_days: int,
    item: dict[str, Any],
    tier: str,
) -> dict[str, Any]:
    """核对原工件内容后写入冷却意图，重入时继续原定删除范围。"""
    state_path = run_path / STATE_FILE
    existing_state = read_json(state_path) if state_path.is_file() else None
    if existing_state is not None and existing_state.get("state") not in {
        "hot",
        "warm",
        "cooling",
    }:
        raise RuntimeError(f"Run 工件状态已变化: {run_path.name}")
    outputs, problems = _manifest_outputs(
        run_path, allow_missing=existing_state is not None, verify_contents=True
    )
    if problems:
        raise RuntimeError(f"清理前工件状态发生变化: {problems}")
    if tier == "warm":
        outputs = [entry for entry in outputs if entry["path"] not in CORE_FILES]
    removed_files = (
        list(existing_state["removed_files"])
        if existing_state is not None and existing_state.get("state") == "cooling"
        else [{key: entry[key] for key in ("path", "bytes")} for entry in outputs]
    )
    state: dict[str, Any] = {
        "schema_version": "1.0",
        "state": "cooling",
        "cooled_at": datetime.now(UTC).isoformat(),
        "target_tier": tier,
        "readable_core": tier == "warm",
        "profile": existing_state.get("profile", "full") if existing_state else "full",
        "deferred_artifacts": existing_state.get("deferred_artifacts", [])
        if existing_state
        else [],
        "retention_days": retention_days,
        "removed_files": removed_files,
        "restore_command": f"qrs storage rehydrate {item['run_id']}",
    }
    write_json(state_path, state)
    if tier == "cold":
        registry.clear_run_metrics(str(item["run_id"]))
    for entry in outputs:
        (run_path / str(entry["path"])).unlink()
    state["state"] = tier
    write_json(state_path, state)
    registry.refresh_experiment_summary(str(item["experiment_id"]))
    return {
        "run_id": item["run_id"],
        "experiment_id": item["experiment_id"],
        "reclaimed_bytes": sum(int(entry["bytes"]) for entry in removed_files),
    }


def prepare_rehydration(
    settings: Settings, registry: Registry, run_id: str
) -> dict[str, Any]:
    """持久化重算请求，即使 HTTP 进程随后退出也能恢复。"""
    run_path = registry.get_run_path(run_id)
    try:
        with file_lock(_artifact_lock(run_path)):
            return _prepare_rehydration(settings, run_path)
    except BlockingIOError as exc:
        state_path = run_path / STATE_FILE
        if state_path.is_file():
            state = read_json(state_path)
            if state.get("state") == "rehydrating":
                return _rehydration_receipt(run_id, state, already_running=True)
        raise RuntimeError(f"Run 工件正在变更: {run_id}") from exc


def _rehydration_receipt(
    run_id: str, state: dict[str, Any], *, already_running: bool
) -> dict[str, Any]:
    """返回同一持久请求的时间与排队状态，接口据此区分新建和幂等接入。"""
    return {
        "run_id": run_id,
        "state": "rehydrating",
        "rehydrate_requested_at": state.get("rehydrate_requested_at"),
        "rehydrate_started_at": state.get("rehydrate_started_at"),
        "already_running": already_running,
    }


def _prepare_rehydration(settings: Settings, run_path: Path) -> dict[str, Any]:
    """在工件锁内登记一次请求，保留已登记而未执行的尝试。"""
    run_id = run_path.name
    state_path = run_path / STATE_FILE
    if not state_path.is_file():
        raise ValueError(f"Run 不是冷态结果: {run_id}")
    state = read_json(state_path)
    if state.get("state") not in {"warm", "cold", "rehydrate_failed", "rehydrating"}:
        raise ValueError(f"Run 当前不能恢复: {state.get('state')}")
    record = RunRecord.model_validate(read_yaml(run_path / "run.yaml"))
    _require_rehydration_revision(settings, record, run_path)
    already_running = state["state"] == "rehydrating"
    if not already_running:
        state.update(
            state="rehydrating",
            rehydrate_requested_at=datetime.now(UTC).isoformat(),
            rehydrate_attempts=0,
        )
        for key in ("rehydrate_started_at", "rehydrate_finished_at", "rehydrate_error"):
            state.pop(key, None)
        write_json(state_path, state)
    return _rehydration_receipt(run_id, state, already_running=already_running)


def _require_rehydration_revision(
    settings: Settings, record: RunRecord, run_path: Path
) -> None:
    """拒绝用不同源码或外部导入重算冻结结果。"""
    if (
        record.status.value != "completed"
        or record.resolved_config.mode.value != "backtest"
        or isinstance(record.resolved_config.data, ExternalDatasetRef)
    ):
        raise ValueError("只恢复已完成且能在平台重算的回测")
    if (run_path / "raw").exists() or (run_path / "events.sqlite3").exists():
        raise ValueError("外部原件与交易账本禁止复算覆盖")
    verified_source(settings, run_path, record)
    verify_backtest_inputs(settings, record.resolved_config)


def rehydrate_run(settings: Settings, registry: Registry, run_id: str) -> None:
    """领取持久重算任务，进程中断后锁自动释放且请求继续存在。"""
    run_path = registry.get_run_path(run_id)
    with (
        file_lock(registry.run_lock_path, shared=True),
        file_lock(_artifact_lock(run_path)),
    ):
        _rehydrate_locked(settings, registry, run_path)


def _rehydrate_locked(settings: Settings, registry: Registry, run_path: Path) -> None:
    """在锁内恢复原清单；中断的自动重试有固定上限。"""
    run_id = run_path.name
    state_path = run_path / STATE_FILE
    if not state_path.is_file():
        return
    state = read_json(state_path)
    if state.get("state") != "rehydrating":
        raise ValueError(f"Run 尚未进入 rehydrating 状态: {run_id}")
    temporary = run_path.parent / f".{run_id}.rehydrate.tmp"
    try:
        record = RunRecord.model_validate(read_yaml(run_path / "run.yaml"))
        _require_rehydration_revision(settings, record, run_path)
        attempts = int(state.get("rehydrate_attempts", 0))
        expected, problems = _manifest_entries(run_path)
        if (
            problems
            or sha256_file(run_path / "run.yaml") != expected["run.yaml"]["sha256"]
        ):
            raise RuntimeError(f"冻结 Run 清单或记录损坏: {problems}")
        expected.pop("run.yaml")
        existing = {
            name: entry
            for name, entry in expected.items()
            if (run_path / name).exists()
        }
        if mismatches := _mismatched_files(run_path, existing):
            raise RuntimeError(f"原有工件已损坏，拒绝复原提交: {mismatches}")
        if core_available(state):
            core = {
                name: entry for name, entry in expected.items() if name in CORE_FILES
            }
            if mismatches := _mismatched_files(run_path, core):
                raise RuntimeError(f"温态轻核心损坏，拒绝提交复原: {mismatches}")
        if _mismatched_files(run_path, expected) or state.get("deferred_artifacts"):
            if attempts >= 2:
                raise RuntimeError("恢复进程反复中断，请显式重试")
            state.update(
                rehydrate_attempts=attempts + 1,
                rehydrate_started_at=datetime.now(UTC).isoformat(),
            )
            write_json(state_path, state)
            if temporary.exists():
                shutil.rmtree(temporary)
            temporary.mkdir()
            replay_frozen(settings, run_path, record, temporary)
            if mismatches := _mismatched_files(temporary, expected):
                raise RuntimeError(f"重算结果与原 manifest 不一致: {mismatches}")
            generated = read_json(temporary / "manifest.json")
            generated_entries = {entry["path"]: entry for entry in generated["files"]}
            if generated.get("run_id") != run_id or any(
                not _valid_artifact_path(name) or name in {"manifest.json", STATE_FILE}
                for name in generated_entries
            ):
                raise RuntimeError("重算工件清单身份或路径无效")
            for name in generated_entries:
                (run_path / name).parent.mkdir(parents=True, exist_ok=True)
                if name != "run.yaml" and name not in CORE_FILES:
                    (temporary / name).replace(run_path / name)
                elif name != "run.yaml" and not (run_path / name).is_file():
                    (temporary / name).replace(run_path / name)
            original = read_json(run_path / "manifest.json")
            original_entries = {entry["path"]: entry for entry in original["files"]}
            generated_entries.update(original_entries)
            if set(generated_entries) != set(original_entries):
                if not state.get("deferred_artifacts"):
                    raise RuntimeError("冻结重算产生原清单以外的工件")
                original["files"] = [
                    generated_entries[name] for name in sorted(generated_entries)
                ]
                write_json(run_path / "manifest.json", original)
            if mismatches := _mismatched_files(run_path, generated_entries):
                raise RuntimeError(f"复原提交后的工件校验失败: {mismatches}")
        metrics = read_json(run_path / "metrics.json")
        registry.finish_run(record, run_path, metrics)
        state_path.unlink()
        registry.refresh_experiment_summary(record.experiment_id)
    except Exception as exc:
        state["state"] = "rehydrate_failed"
        state["rehydrate_finished_at"] = datetime.now(UTC).isoformat()
        state["rehydrate_error"] = f"{type(exc).__name__}: {exc}"
        write_json(state_path, state)
        try:
            if not core_available(state):
                registry.clear_run_metrics(run_id)
        except Exception:
            LOGGER.exception("恢复失败后未能刷新 Run 索引: %s", run_id)
        raise
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _mismatched_files(directory: Path, entries: dict[str, dict[str, Any]]) -> list[str]:
    """找出与冻结清单不一致的文件，用于重算前检查及恢复前验收。"""
    return [
        name
        for name, entry in entries.items()
        if not (directory / name).is_file()
        or (directory / name).stat().st_size != entry["bytes"]
        or sha256_file(directory / name) != entry["sha256"]
    ]


def process_rehydration_request(
    settings: Settings, registry: Registry, run_id: str
) -> None:
    """后台处理单个已登记请求，失败状态已经写入工件并保留服务器诊断。"""
    try:
        rehydrate_run(settings, registry, run_id)
    except BlockingIOError:
        return
    except Exception:
        LOGGER.exception("Run 恢复失败: %s", run_id)


def resume_rehydrations(settings: Settings, registry: Registry) -> None:
    """API 启动时接管文件中已有的请求，逐 Run 与其他恢复者互斥。"""
    for path in sorted(settings.experiments_root.glob(f"*/runs/*/{STATE_FILE}")):
        if path.parent.name.startswith("."):
            continue
        try:
            state = read_json(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            LOGGER.exception("无法读取 Run 工件状态: %s", path)
            continue
        if state.get("state") == "rehydrating":
            process_rehydration_request(settings, registry, path.parent.name)
