"""发布共享源码快照并解析 Git 与共享源码指针。

内容身份在发布前后校验，完整目录经原子重命名进入只读存储；读取不迁移历史文件。
"""

from __future__ import annotations

import fcntl
import hashlib
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.io import (
    read_json,
    read_yaml,
    sha256_file,
    source_digest,
    source_files,
    source_relative_path,
    write_json,
)


def source_namespace(source: Path) -> str:
    """从已核验快照识别唯一核心包，新发行与旧实验可以使用不同导入名。"""
    candidates = [
        package.name
        for package in (source / "src").iterdir()
        if (package / "config.py").is_file()
        and (package / "experiment/runs/service.py").is_file()
    ]
    if len(candidates) != 1:
        raise ValueError("冻结源码必须包含唯一核心 Python 包")
    return candidates[0]


@contextmanager
def frozen_source_tree(settings, experiment: Path, revision: str, **options):
    """共享快照直接读取，Git 身份使用独立检出且在执行后回收，不改动当前分支。"""
    source = resolve_source(settings, experiment, revision, **options)
    if source is not None:
        yield source
        return
    project = settings.backend_root.parent
    with tempfile.TemporaryDirectory(prefix="qrs-frozen-source-") as temporary:
        checkout = Path(temporary) / "checkout"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(checkout), revision[4:]],
            cwd=project,
            check=True,
            capture_output=True,
        )
        try:
            yield checkout / settings.backend_root.name
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)],
                cwd=project,
                check=True,
                capture_output=True,
            )


def _check_snapshot(source: Path, digest: str, *, publishing: bool = False) -> None:
    """仅发布锁持有者可补完中断的根目录设权，内容和内部权限必须先完整。"""
    if source.is_symlink() or not source.is_dir():
        raise ValueError("冻结源码目录无效")
    for path in source.rglob("*"):
        if path.is_symlink() or path.stat().st_mode & 0o222:
            raise ValueError("冻结源码包含链接或可写内容")
    if source_digest(source) != digest:
        raise ValueError("冻结源码摘要不一致")
    if publishing and source.stat().st_mode & 0o222:
        source.chmod(0o555)
    if source.stat().st_mode & 0o222:
        raise ValueError("冻结源码目录仍可写")


def write_source_reference(
    settings: Settings,
    experiment: Path,
    revision: str,
    *,
    plan_path: Path | None = None,
) -> None:
    """登记轻量来源指针，同一内容在跨进程锁内只发布一次。"""
    reference: dict[str, Any] = {
        "schema_version": "1.0",
        "code_revision": revision,
        "uv_lock_sha256": sha256_file(settings.backend_root / "uv.lock"),
    }
    from qrs.storage.plugin_snapshots import freeze_plugins, plugin_references

    plugins = freeze_plugins(
        settings,
        identities=plugin_references(read_yaml(experiment / "experiment.yaml")),
    )
    from qrs.workspace_git import freeze_evidence

    reference["source"] = freeze_evidence(
        settings, plan_path, plugins, destination=experiment
    )
    if plugins:
        reference["plugins"] = plugins
    if revision.startswith("git:"):
        reference["kind"] = "git_commit"
    else:
        digest = revision.removeprefix("source-sha256:")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("无法冻结未识别的源码身份")
        root = settings.storage_root / "source_snapshots"
        root.mkdir(exist_ok=True)
        destination = root / digest
        with (root / ".publish.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not destination.exists() and not destination.is_symlink():
                temporary = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
                try:
                    for source in source_files(settings.backend_root):
                        target = temporary / source_relative_path(
                            source, settings.backend_root
                        )
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, target)
                    if source_digest(temporary) != digest:
                        raise RuntimeError("冻结期间工作区源码发生变化，拒绝发布")
                    for path in temporary.rglob("*"):
                        path.chmod(0o555 if path.is_dir() else 0o444)
                    temporary.rename(destination)
                    temporary = destination
                    _check_snapshot(destination, digest, publishing=True)
                    temporary = None
                finally:
                    if temporary is not None and temporary.exists():
                        for path in [temporary, *temporary.rglob("*")]:
                            if path.is_dir():
                                path.chmod(0o755)
                        shutil.rmtree(temporary)
            else:
                _check_snapshot(destination, digest, publishing=True)
        reference.update(kind="shared_snapshot", source_sha256=digest)
    write_json(experiment / "source_ref.json", reference)
    resolve_source(settings, experiment, revision)
    (experiment / "source_ref.json").chmod(0o444)


def resolve_source(
    settings: Settings,
    experiment: Path,
    revision: str,
    *,
    expected_lock_sha256: str | None = None,
) -> Path | None:
    """验证来源指针与内容，Git 身份通过对象校验后返回空路径。"""
    reference_path = experiment / "source_ref.json"
    reference = read_json(reference_path) if reference_path.is_file() else None
    if reference is not None and reference.get("code_revision") != revision:
        raise ValueError("源码指针与冻结代码身份不一致")
    if reference is not None:
        for name, digest in reference.get("source", {}).get("inputs", {}).items():
            if (
                name not in {"pyproject.toml", "uv.lock", "plan"}
                or sha256_file(experiment / "workspace-inputs" / name) != digest
            ):
                raise ValueError("冻结的工作区方案或依赖声明校验失败")
    if reference is not None and reference.get("plugins"):
        from qrs.storage.plugin_snapshots import frozen_plugin_environment

        frozen_plugin_environment(settings, experiment)
    if revision.startswith("git:"):
        commit = revision.removeprefix("git:")
        if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise ValueError("Git 提交格式无效")
        listing = subprocess.run(
            [
                "git",
                "ls-tree",
                "--name-only",
                f"{commit}:{settings.backend_root.name}/src",
            ],
            cwd=settings.backend_root.parent,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        candidates = []
        for package in listing:
            root = f":{settings.backend_root.name}/src/{package}"
            path = f"{root}/experiment/runs/service.py"
            result = subprocess.run(
                ["git", "cat-file", "-e", commit + path],
                cwd=settings.backend_root.parent,
                capture_output=True,
            )
            if result.returncode == 0:
                candidates.append(package)
        if len(candidates) != 1:
            raise ValueError("Git 提交必须包含唯一核心 Python 包")
        for suffix in (
            "^{commit}",
            *(
                f":{settings.backend_root.name}/{name}"
                for name in (
                    "uv.lock",
                    "pyproject.toml",
                    f"src/{candidates[0]}/experiment/runs/service.py",
                )
            ),
        ):
            subprocess.run(
                ["git", "cat-file", "-e", commit + suffix],
                cwd=settings.backend_root.parent,
                check=True,
                capture_output=True,
            )
        if reference is not None or expected_lock_sha256 is not None:
            result = subprocess.run(
                ["git", "show", f"{commit}:{settings.backend_root.name}/uv.lock"],
                cwd=settings.backend_root.parent,
                check=True,
                capture_output=True,
            )
            lock_hash = hashlib.sha256(result.stdout).hexdigest()
            if reference is not None and lock_hash != reference["uv_lock_sha256"]:
                raise ValueError("Git 依赖锁与冻结指针不一致")
            if expected_lock_sha256 is not None and lock_hash != expected_lock_sha256:
                raise ValueError(
                    "冻结 uv.lock 与可用运行环境不一致，须先配置对应依赖环境"
                )
        return None
    digest = revision.removeprefix("source-sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("缺少可验证的源码身份")
    if reference is not None:
        if (
            reference.get("kind") != "shared_snapshot"
            or reference.get("source_sha256") != digest
        ):
            raise ValueError("共享源码指针无效")
        source = settings.storage_root / "source_snapshots" / digest
    else:
        raise ValueError("旧内嵌源码快照需离线转换，新运行须绑定共享源码指针")
    if (
        expected_lock_sha256 is not None
        and sha256_file(source / "uv.lock") != expected_lock_sha256
    ):
        raise ValueError("冻结 uv.lock 与可用运行环境不一致，须先配置对应依赖环境")
    _check_snapshot(source, digest)
    if (
        reference is not None
        and sha256_file(source / "uv.lock") != reference["uv_lock_sha256"]
    ):
        raise ValueError("冻结依赖锁摘要不一致")
    return source
