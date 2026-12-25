"""集中解析工作区路径配置。

用户工作区保存配置及持久事实；节点可用私有绝对路径映射接续既有存储。
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    """保存后端运行需要的稳定路径。"""

    backend_root: Path
    storage_root: Path
    workspace_root: Path | None = None

    runtime_override: Path | None = None

    @property
    def runtime_root(self) -> Path:
        """仓库共享根部运行目录，独立工作区和临时数据池各自隔离。"""
        if self.runtime_override is not None:
            return self.runtime_override
        if self.workspace_root is not None:
            if (
                self.workspace_root == self.backend_root
                and (self.backend_root / "src/qrs").is_dir()
            ):
                return self.backend_root.parent / ".runtime"
            return self.workspace_root / ".runtime"
        if (
            self.storage_root == self.backend_root / "storage"
            and (self.backend_root / "src/qrs").is_dir()
        ):
            return self.backend_root.parent / ".runtime"
        return self.storage_root / ".runtime"

    @property
    def config_root(self) -> Path:
        """独立工作区只读取自身配置，源码身份仍绑定实际安装代码。"""
        return (self.workspace_root or self.backend_root) / "configs"

    @property
    def env_path(self) -> Path:
        """凭据与用户配置归同一工作区，禁止借用开发机环境文件。"""
        return (self.workspace_root or self.backend_root) / ".env"

    @property
    def data_sources_root(self) -> Path:
        """返回多数据源管理根目录。"""
        return self.storage_root / "data_sources"

    @property
    def universes_root(self) -> Path:
        """返回独立 Universe 工件根目录。"""
        return self.storage_root / "universes"

    @property
    def experiments_root(self) -> Path:
        """返回实验工件根目录。"""
        return self.storage_root / "experiments"

    @property
    def factors_root(self) -> Path:
        """返回按唯一主类组织的 Factor 文件检索索引根目录。"""
        return self.storage_root / "factors"

    @property
    def registry_path(self) -> Path:
        """返回 Registry 的 SQLite 文件路径。"""
        return self.storage_root / "registry" / "registry.db"

    def ensure_directories(self) -> None:
        """创建运行所需目录，但不创建任何业务事实。"""
        self.data_sources_root.mkdir(parents=True, exist_ok=True)
        self.universes_root.mkdir(parents=True, exist_ok=True)
        self.experiments_root.mkdir(parents=True, exist_ok=True)
        self.factors_root.mkdir(parents=True, exist_ok=True)
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)


_active_settings = ContextVar[Settings | None]("qrs_active_settings", default=None)


@contextmanager
def settings_scope(settings: Settings):
    """让同一研究调用链中的注册表与参数校验使用调用者指定的工作区。"""
    token = _active_settings.set(settings)
    try:
        yield
    finally:
        _active_settings.reset(token)


def default_workspace_path() -> Path:
    """源码开发与独立安装使用各自固定的位置，显式工作区优先。"""
    if configured := os.environ.get("QRS_WORKSPACE"):
        workspace = Path(configured).expanduser()
        if not workspace.is_absolute():
            raise ValueError("QRS_WORKSPACE 必须使用绝对路径")
        return workspace.resolve()
    development_root = Path(__file__).resolve().parents[2]
    installed = not (development_root / "src/qrs").is_dir()
    project = os.environ.get("QRS_PROJECT_ROOT")
    repository = (
        Path(project).expanduser().resolve() if project else development_root.parent
    )
    return (
        (repository / "workspaces/local").resolve()
        if not installed or project
        else (
            Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
            / "qrs/workspace"
        )
    )


def get_settings(*, for_init: bool = False, read_only: bool = False) -> Settings:
    """从固定默认值和环境变量构造路径配置。"""
    if not for_init and (active := _active_settings.get()) is not None:
        return active
    if not for_init:
        for key in (
            "QRS_WORKSPACE",
            "QRS_PROJECT_ROOT",
            "QRS_STORAGE_ROOT",
            "QRS_RUNTIME_ROOT",
        ):
            value = os.environ.get(key)
            if value and not Path(value).expanduser().is_absolute():
                raise ValueError(f"{key} 必须使用绝对路径")
    package = Path(__file__).resolve().parent
    development_root = package.parents[1]
    installed = not (development_root / "src/qrs").is_dir()
    backend_root = package / "_distribution" if installed else development_root
    configured_storage = os.environ.get("QRS_STORAGE_ROOT")
    workspace = os.environ.get("QRS_WORKSPACE")
    project = os.environ.get("QRS_PROJECT_ROOT")
    workspace_root = None
    local_paths = {}
    if not for_init:
        if workspace or project or not configured_storage:
            workspace_root = default_workspace_path()
        if workspace_root is not None:
            import json

            marker = workspace_root / "qrs-workspace.json"
            metadata = json.loads(marker.read_text()) if marker.is_file() else None
            if (
                not isinstance(metadata, dict)
                or metadata.get("schema_version") != "1.0"
            ):
                raise ValueError(f"工作区尚未初始化或格式无效：{workspace_root}")
            mapping = workspace_root / ".qrs/paths.json"
            if mapping.is_file():
                local_paths = json.loads(mapping.read_text())
                if (
                    not isinstance(local_paths, dict)
                    or set(local_paths) - {"storage", "runtime"}
                    or any(
                        not isinstance(v, str) or not Path(v).is_absolute()
                        for v in local_paths.values()
                    )
                ):
                    raise ValueError("本地存储映射必须是明确的绝对路径")
    configured_storage = configured_storage or local_paths.get("storage")
    storage_root = (
        Path(configured_storage).expanduser().resolve()
        if configured_storage
        else workspace_root / "storage"
        if workspace_root is not None
        else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "qrs"
        if installed
        else backend_root / "storage"
    )
    runtime = os.environ.get("QRS_RUNTIME_ROOT") or local_paths.get("runtime")
    if project and not workspace_root and not runtime:
        runtime = str(Path(project).expanduser().resolve() / ".runtime")
    settings = Settings(
        backend_root=backend_root,
        storage_root=storage_root,
        workspace_root=workspace_root,
        runtime_override=Path(runtime).expanduser().resolve() if runtime else None,
    )
    if not for_init and not read_only:
        settings.ensure_directories()
    return settings
