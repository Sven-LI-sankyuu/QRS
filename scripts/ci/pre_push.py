"""验证本次推送的各个提交快照，按改动范围调用与 Actions 相同的检查入口。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def git(root: Path, *arguments: str) -> str:
    """从明确仓库读取 Git 事实，失败时保留原始诊断。"""
    return subprocess.check_output(["git", "-C", str(root), *arguments], text=True)


def jobs_for(paths: list[str]) -> list[str]:
    """构建与共享流程覆盖全作业，后端修改始终运行完整核心测试。"""
    jobs: set[str] = set()
    for name in paths:
        if name.startswith(
            ("scripts/", ".github/", ".githooks/", "release/")
        ) or name in {
            "pyproject.toml",
            "Dockerfile",
            ".dockerignore",
            ".python-version",
        }:
            return ["all"]
        if name.startswith(("backend/", "examples/")):
            jobs.update(("python-style", "core-tests"))
            if name in {
                "backend/pyproject.toml",
                "backend/uv.lock",
                "backend/hatch_build.py",
                "backend/LICENSE",
            }:
                jobs.add("minimal-wheel")
        elif name.startswith(("frontend/", "docs/manual/")):
            jobs.add("frontend")
        elif name in {
            "LICENSE",
            "THIRD_PARTY_NOTICES.md",
            "COMMERCIAL.md",
            "README.md",
        }:
            jobs.update(("minimal-wheel", "frontend"))
        elif not name.endswith(".md"):
            return ["all"]
    return [
        job
        for job in ("python-style", "core-tests", "minimal-wheel", "frontend")
        if job in jobs
    ]


def validate(root: Path, sha: str, jobs: list[str], output: Path) -> None:
    """在独立 Git 快照执行目标提交的脚本，工作目录的未提交修改不参与检查。"""
    snapshot = output / sha / "source"
    snapshot.mkdir(parents=True)
    environment = dict(os.environ)
    # 推送钩子的 Git 上下文不能泄漏到隔离快照的构建边界检查。
    for key in git(root, "rev-parse", "--local-env-vars").splitlines():
        environment.pop(key, None)
    if not environment.get("QRS_DOWNLOAD_LAUNCHER"):
        configured = subprocess.run(
            ["git", "-C", str(root), "config", "--get", "qrs.downloadLauncher"],
            text=True,
            capture_output=True,
        )
        if configured.returncode not in (0, 1):
            configured.check_returncode()
        if configured.stdout.strip():
            environment["QRS_DOWNLOAD_LAUNCHER"] = configured.stdout.strip()
    subprocess.run(["git", "init", "-q", str(snapshot)], env=environment, check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(snapshot),
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            str(root),
            sha,
        ],
        env=environment,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(snapshot), "checkout", "--quiet", "--detach", sha],
        env=environment,
        check=True,
    )
    environment["QRS_CI_ENV_ROOT"] = str(root / "temp/ci-environments")
    for job in jobs:
        environment["QRS_CI_OUTPUT"] = str(output / sha / job)
        subprocess.run(
            ["bash", str(snapshot / "scripts/check-ci.sh"), job],
            cwd=snapshot,
            env=environment,
            check=True,
        )


def main() -> None:
    """合并同一提交的多个引用，删除引用无需验证；未知远端基点按完整树检查。"""
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    targets: dict[str, set[str]] = {}
    for line in sys.stdin:
        _, local, _, remote = line.split()
        if set(local) == {"0"}:
            continue
        sha = git(root, "rev-parse", f"{local}^{{commit}}").strip()
        known = (
            set(remote) != {"0"}
            and subprocess.run(
                ["git", "-C", str(root), "cat-file", "-e", f"{remote}^{{commit}}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        if known:
            names = git(root, "diff", "--name-only", "-z", remote, sha).split("\0")
        else:
            names = git(root, "ls-tree", "-r", "--name-only", "-z", sha).split("\0")
        targets.setdefault(sha, set()).update(filter(None, names))
    (root / "temp").mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="pre-push-", dir=root / "temp"))
    receipt = {sha: jobs_for(sorted(names)) for sha, names in targets.items()}
    (output / "targets.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(f"推送前检查：{output}", flush=True)
    for sha, jobs in receipt.items():
        if jobs:
            validate(root, sha, jobs, output)
    (output / "passed").touch()


if __name__ == "__main__":
    main()
