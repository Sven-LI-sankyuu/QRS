"""管理用户工作区自己的 Git，仅对指定根目录与实际参与冻结的文件取证。"""

import os
import subprocess
from pathlib import Path


def git(root: Path, *args: str, check: bool = True):
    """固定工作树，避免调用方的 Git 设置将提交导向平台索引。"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        }
    }
    return subprocess.run(
        ["git", "-C", str(root), *args],
        env=env,
        check=check,
        capture_output=True,
        text=True,
    )


def initialize_git(root: Path) -> dict:
    """仅在新建的工作区保存骨架；缺少有效作者时保留可用的未提交仓库。"""
    git(root, "init", "-b", "main")
    git(root, "add", "--", ".")
    for role in ("AUTHOR", "COMMITTER"):
        if git(
            root,
            "-c",
            "user.useConfigOnly=true",
            "var",
            f"GIT_{role}_IDENT",
            check=False,
        ).returncode:
            return {
                "commit": None,
                "message": "工作区已就绪，配置本地 Git 身份后可首次提交",
            }
    git(root, "commit", "-m", "初始化 QRS 用户工作区")
    return {"commit": git(root, "rev-parse", "HEAD").stdout.strip()}


def provenance(root: Path, paths: list[str]) -> dict:
    """仅记录自身仓库的基准和相关文件状态，内容校验由冻结清单承担。"""
    head = None
    changes = {}
    if (root / ".git").exists():
        if (
            Path(git(root, "rev-parse", "--show-toplevel").stdout.strip())
            != root.resolve()
        ):
            raise ValueError("Git 工作区根与用户工作区不一致")
        revision = git(root, "rev-parse", "--verify", "HEAD", check=False)
        if not revision.returncode:
            head = revision.stdout.strip()
        for name in sorted(set(paths)):
            row = git(
                root, "status", "--porcelain=v1", "--untracked-files=all", "--", name
            ).stdout
            changes[name] = row[:2] if row else "clean"
    return {"commit": head, "files": changes}


def freeze_evidence(
    settings, plan: Path | None, plugins, *, destination: Path | None = None
) -> dict:
    """冻结当时的平台版本、工作区基准、实际文件摘要和参与的方案。"""
    from importlib.metadata import version

    from qrs.io import read_json, sha256_file

    evidence = {"platform_version": version("qrs-sven")}
    platform = settings.backend_root.parent
    if (platform / ".git").exists():
        evidence["platform_commit"] = provenance(platform, [])["commit"]
    root = settings.workspace_root
    if root is None:
        return evidence
    paths = {"qrs-workspace.json", "pyproject.toml", "uv.lock"}
    frozen_files = {}
    if plugins:
        manifest = read_json(
            settings.storage_root
            / "plugin_snapshots"
            / plugins["sha256"]
            / "manifest.json"
        )
        for plugin in manifest["plugins"]:
            frozen_files.update(plugin.get("workspace_files", {}))
        paths.update(frozen_files)
    if plan and plan.is_file():
        evidence["plan_sha256"] = sha256_file(plan)
        if plan.resolve().is_relative_to(root):
            paths.add(plan.resolve().relative_to(root).as_posix())
    if destination is not None:
        import shutil

        inputs = destination / "workspace-inputs"
        inputs.mkdir()
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copyfile(root / name, inputs / name)
        if plan and plan.is_file():
            shutil.copyfile(plan, inputs / "plan")
        evidence["inputs"] = {p.name: sha256_file(p) for p in sorted(inputs.iterdir())}
    evidence["workspace_git"] = provenance(root, sorted(paths))
    evidence["files"] = {name: sha256_file(root / name) for name in sorted(paths)}
    if destination and (
        any(
            evidence["inputs"][n] != evidence["files"][n]
            for n in ("pyproject.toml", "uv.lock")
        )
        or (
            "plan" in evidence["inputs"]
            and evidence["inputs"]["plan"] != evidence["plan_sha256"]
        )
    ):
        raise ValueError("冻结期间方案或锁文件发生变化")
    if any(evidence["files"][key] != digest for key, digest in frozen_files.items()):
        raise ValueError("登记与冻结之间源码发生变化，请重新登记")
    return evidence
