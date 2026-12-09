"""集中解析工作区路径配置。

源码工作区默认写入 backend/storage，wheel 安装默认写入用户数据目录；
环境变量可覆盖存储根目录，业务路径始终与当前命令目录无关。
"""

from __future__ import annotations

import os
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


def get_settings() -> Settings:
    """从固定默认值和环境变量构造路径配置。"""
    package = Path(__file__).resolve().parent
    development_root = package.parents[1]
    installed = not (development_root / "src/qrs").is_dir()
    backend_root = package / "_distribution" if installed else development_root
    configured_storage = os.environ.get("QRS_STORAGE_ROOT")
    workspace = os.environ.get("QRS_WORKSPACE")
    project = os.environ.get("QRS_PROJECT_ROOT")
    workspace_root = (
        Path(workspace).expanduser().resolve()
        if workspace
        else Path(project).expanduser().resolve() / "backend"
        if project
        else None
    )
    storage_root = (
        Path(configured_storage).expanduser().resolve()
        if configured_storage
        else workspace_root / "storage"
        if workspace_root is not None
        else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "qrs"
        if installed
        else backend_root / "storage"
    )
    runtime = os.environ.get("QRS_RUNTIME_ROOT")
    if project and not workspace and not runtime:
        runtime = str(Path(project).expanduser().resolve() / ".runtime")
    settings = Settings(
        backend_root=backend_root,
        storage_root=storage_root,
        workspace_root=workspace_root,
        runtime_override=Path(runtime).expanduser().resolve() if runtime else None,
    )
    settings.ensure_directories()
    return settings
