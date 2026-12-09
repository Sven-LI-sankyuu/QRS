"""统一投影工件温冷状态，并明确区分归档明细与意外文件缺失。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from qrs.io import read_json

CORE_FILES = frozenset(
    {
        "run.yaml",
        "manifest.json",
        "metrics.json",
        "backtest-facts.json",
        "equity.parquet",
        "trades.parquet",
        "weights.parquet",
    }
)


def required_core_files(state: dict[str, Any] | None) -> frozenset[str]:
    """兼容旧版明确归档的仓位工件，新写入运行必须保留完整轻核心。"""
    state = state or {}
    archived = set(state.get("deferred_artifacts", [])) | {
        item["path"] for item in state.get("removed_files", [])
    }
    return CORE_FILES - (archived & {"weights.parquet"})


def artifact_state(directory: Path) -> dict[str, Any]:
    """读取工件状态，历史未记录状态的完整运行按热态解释。"""
    path = directory / "artifact_state.json"
    return read_json(path) if path.is_file() else {"state": "hot"}


def core_available(state: dict[str, Any] | None) -> bool:
    """温态复原中或失败时仍允许读取已校验的轻核心。"""
    state = state or {"state": "hot"}
    return state.get("state") in {"hot", "warm"} or (
        state.get("state") in {"cooling", "rehydrating", "rehydrate_failed"}
        and state.get("readable_core") is True
    )


class WarmArtifactsUnavailable(Exception):
    """表达已有温态核心、尚待确定性复原的明细请求。"""

    def __init__(self, run_id: str, missing: list[str]) -> None:
        """保留可直接返回客户端的状态与缺失工件清单。"""
        self.payload = {
            "status": "warm_rehydratable",
            "run_id": run_id,
            "missing_artifacts": missing,
        }
        super().__init__("重明细已归档为温态")


def require_artifacts(directory: Path, names: list[str]) -> None:
    """仅对明示归档的缺失给出可复原状态，意外缺失仍忠实报错。"""
    missing = [name for name in names if not (directory / name).is_file()]
    state = artifact_state(directory)
    manifest_path = directory / "manifest.json"
    manifest = read_json(manifest_path) if manifest_path.is_file() else {"files": []}
    archived = {entry["path"] for entry in manifest["files"]} | set(
        state.get("deferred_artifacts", [])
    )
    if (
        missing
        and not set(missing) & required_core_files(state)
        and set(missing) <= archived
        and core_available(state)
        and state.get("state") != "hot"
    ):
        raise WarmArtifactsUnavailable(directory.name, missing)
    if missing:
        raise FileNotFoundError(f"Run 工件缺失: {missing}")
