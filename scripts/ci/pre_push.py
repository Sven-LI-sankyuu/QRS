"""解析 Git 推送或单次预览，从提交对象提取选中输入，用现有开发环境运行快检。"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CORE = ("python-style", "core-tests", "minimal-wheel", "frontend")
ZERO = "0" * 40
BUILD = {
    "Dockerfile",
    ".dockerignore",
    "LICENSE",
    "COMMERCIAL.md",
    "THIRD_PARTY_NOTICES.md",
    "release/public-manifest.yaml",
    "backend/hatch_build.py",
}
CONFIG = {
    "backend/pyproject.toml",
    "backend/uv.lock",
    "pyproject.toml",
    ".python-version",
}
ENTRY = re.compile(
    r"^backend/(?:src/qrs/(?:__init__|__main__|config|cli/|api/|data/(?:query|sources)/"
    r"|brokers/(?:registry|adapters)/?|strategy/definition/|.*(?:access|doctor|optional|probe))"
    r"|tests/(?:conftest|integration/(?:platform|data)/))"
)


def git(*args: str) -> str:
    """保留以零字节分隔的原始路径。"""
    return subprocess.check_output(["git", *args], text=True, errors="surrogateescape")


def jobs_for(paths: set[str]) -> dict[str, list[str]]:
    """每项检查给出直接命中的路径，多个引用取并集。"""
    jobs: dict[str, list[str]] = {}
    for path in sorted(paths):
        selected = {"boundary"}
        if path.startswith(("backend/", "examples/")) or path in CONFIG:
            selected.update(("style", "unit"))
        if ENTRY.match(path) or path in CONFIG:
            selected.add("entry")
        if path in CONFIG:
            selected.update(("lock", "inputs"))
        if (
            path.startswith(
                (
                    "frontend/",
                    "docs/manual/",
                    "docs/assets/qrs-launch-",
                    "release/licenses/",
                )
            )
            or path == "docs/assets/preview-backtest.png"
        ):
            selected.update(("node", "types", "lint", "assets"))
        if path.startswith(("scripts/", ".githooks/")):
            selected.add("syntax")
        if path.startswith(".github/workflows/"):
            selected.update(("syntax", "actionlint"))
        if path in BUILD or path.startswith(("release/", "docs/manual/", "README")):
            selected.add("inputs")
        if path.startswith(("README", "docs/assets/")):
            selected.add("assets")
        if path.startswith(
            ("scripts/ci/", "scripts/check-ci", ".github/workflows/")
        ) or (path.startswith("scripts/") and path.endswith("release.py")):
            selected.update(("style", "ci-contracts"))
        for job in sorted(selected):
            jobs.setdefault(job, []).append(path)
    return jobs or {"boundary": []}


def pages_paths(pages):
    """从当前工作流读取推送路径，格式变化时要求重新核对。"""
    paths = re.findall(r"^      - '([^']+)'$", pages, re.M)
    if not paths or "branches: [main]" not in pages:
        raise ValueError("官网触发规则变化")
    return paths


def forecast(sha: str, ref: str, url: str, paths: set[str], unknown: bool) -> list[str]:
    """从目标提交读取官网路径，远端策略、手工触发和大差异注明不确定。"""
    repo = url.removesuffix(".git").split("/")[-1]
    result = [f"ci.yml push → {', '.join(CORE)}（权限与触发限制待远端确认）"]
    try:
        pages = git("show", f"{sha}:.github/workflows/pages.yml")
        ci = git("show", f"{sha}:.github/workflows/ci.yml")
        patterns = pages_paths(pages)
        if (
            not all(f"  {name}:\n" in ci for name in CORE)
            or "\n  push:\n  pull_request:" not in ci
        ):
            raise ValueError
    except (subprocess.CalledProcessError, ValueError):
        return ["工作流缺失或触发规则变化，需远端确认"]
    hit = any(fnmatch.fnmatchcase(p, rule) for p in paths for rule in patterns)
    if ref != "refs/heads/main":
        state = "分支不匹配"
    elif unknown or len(paths) > 300:
        state = "路径范围待远端确认"
    else:
        state = "预计触发" if hit else "路径不匹配"
    if (
        not url.removesuffix(".git").endswith(
            ("/Sven-LI-sankyuu/QRS", ":Sven-LI-sankyuu/QRS")
        )
        or repo != "QRS"
    ):
        state += "，部署仓库身份不符或未知"
    return [*result, f"pages.yml push → {state}，手工运行单独判断"]


def inputs(sha: str, jobs: dict, dest: Path, root: Path) -> None:
    """只提取所需提交文件。独立索引保留全树，开发目录的修改无法进入快检。"""
    subprocess.run(["git", "init", "-q", str(dest)], check=True)
    objects = Path(git("rev-parse", "--git-path", "objects").strip()).resolve()
    (dest / ".git/objects/info/alternates").write_text(f"{objects}\n")
    subprocess.run(["git", "-C", str(dest), "read-tree", sha], check=True)
    prefixes = ["scripts/check-ci.sh", "scripts/ci/"]
    if jobs.keys() & {"syntax", "style", "actionlint"}:
        prefixes.extend((".githooks/", "scripts/", ".github/"))
    if "inputs" in jobs:
        prefixes.extend(
            (
                "backend/hatch_build.py",
                "release/public-manifest.yaml",
                ".dockerignore",
                "docs/manual/",
            )
        )
    if jobs.keys() & {"unit", "style", "entry", "lock", "inputs"}:
        prefixes.extend(("backend/", "examples/", "pyproject.toml", ".python-version"))
    if jobs.keys() & {"assets", "node"}:
        prefixes.extend(
            (
                "docs/manual/",
                "frontend/scripts/",
                "README",
                "release/",
                "LICENSE",
                "THIRD_PARTY_NOTICES.md",
                "COMMERCIAL.md",
                "Dockerfile",
            )
        )
    if "node" in jobs:
        prefixes.append("frontend/")
    names = []
    links = []
    for row in git("ls-tree", "-rz", sha).split("\0"):
        if not row:
            continue
        mode, path = row.split("\t", 1)
        if (
            "types" in jobs
            and path.startswith("frontend/")
            and path.endswith(".tsbuildinfo")
        ):
            raise ValueError(f"禁止在提交中携带编译缓存 {path}")
        if (
            mode.startswith("160000")
            or "workspace" in Path(path).parts[:1]
            or Path(path).name == "qrs-workspace.json"
        ):
            raise ValueError(f"平台边界冲突 {path}")
        if mode.startswith("120000"):
            links.append(dest / path)
        if path.startswith(tuple(prefixes)) or mode.startswith("120000"):
            names.append(os.fsencode(path))
    subprocess.run(
        ["git", "-C", str(dest), "checkout-index", "-z", "--stdin"],
        input=b"".join(name + b"\0" for name in names),
        check=True,
    )
    for path in links:
        if not path.is_symlink():
            raise ValueError(f"未能按原样检出符号链接 {path}")
        actual = path.resolve()
        if not actual.is_relative_to(dest) or actual.is_relative_to(dest / "workspace"):
            raise ValueError(f"平台链接越界 {path}")
    deps = root / "frontend/node_modules"
    if "node" in jobs and deps.is_dir():
        (dest / "frontend/node_modules").symlink_to(deps, target_is_directory=True)


def validate(
    root: Path, sha: str, jobs: dict, output: Path, *, historical=False
) -> dict:
    """失败不截断其他独立检查。每项回执保留状态、耗时和复现入口。"""
    source = output / "source"
    results = {}
    try:
        inputs(sha, jobs, source, root)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"提取提交失败 {exc}", file=sys.stderr)
        results = {name: "未验证" for name in jobs}
        if isinstance(exc, ValueError):
            results["boundary"] = "失败"
        return results
    driver = source
    if historical:
        # 历史复测使用本次工具的固定副本，长检查期间编辑脚本不影响正在执行的 Bash。
        driver = output / "driver"
        for folder in ("scripts/ci", ".github/workflows"):
            shutil.copytree(
                root / folder,
                driver / folder,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        shutil.copyfile(root / "scripts/check-ci.sh", driver / "scripts/check-ci.sh")
    if (
        jobs.keys() & {"unit", "entry"}
        and not (source / "backend/src/qrs/__init__.py").is_file()
    ):
        print("目标提交缺少核心包", file=sys.stderr)
        return {name: "未验证" for name in jobs}
    units = set()
    for path in jobs.get("unit", []):
        if (
            path.startswith("backend/tests/unit/")
            and (source / path).is_file()
            and path.endswith(".py")
        ):
            units.add(path)
            continue
        for domain in (
            "analytics",
            "brokers",
            "data",
            "experiment",
            "factor",
            "strategy",
        ):
            folder = Path("backend/tests/unit") / domain
            if domain == "brokers" and "/ibkr/" not in path:
                continue
            if f"/{domain}/" in path and (source / folder).is_dir():
                units.add(str(folder))
    units = sorted(u for u in units if not any(u.startswith(d + "/") for d in units))
    (output / "units.txt").write_text("".join(f"{u}\n" for u in units))
    results["boundary"] = "通过"
    if "lint" in jobs:
        files = [
            p.removeprefix("frontend/")
            for p in jobs["lint"]
            if p.startswith("frontend/")
            and p.endswith((".ts", ".tsx", ".mjs"))
            and (source / p).is_file()
            and not p.startswith("frontend/vendor/")
        ]
        if any(
            p.endswith(("package.json", "pnpm-lock.yaml", "eslint.config.js"))
            for p in jobs["lint"]
        ):
            files = ["."]
        (output / "lint.paths").write_bytes(
            b"".join(
                os.fsencode(p) + b"\0" for p in (files or ["vite.pages.config.ts"])
            )
        )

    def check(job):
        """独立步骤共享只读源码与开发依赖，各自输出到独立目录。"""
        if job == "actionlint" and not shutil.which(job):
            return "可选工具缺失"
        command = [
            "bash",
            str(driver / "scripts/check-ci.sh"),
            "quick",
            job,
            str(source),
            str(root / "backend/.venv/bin/python"),
        ]
        status = subprocess.run(
            command, env=dict(os.environ, QRS_CI_OUTPUT=str(output / job))
        ).returncode
        return "通过" if not status else "未验证" if status in (126, 127) else "失败"

    selected = [job for job in jobs if job != "boundary"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        results.update(zip(selected, pool.map(check, selected), strict=True))
    return results


def resolve(rev: str) -> str:
    """只接受可解析的提交，支持带注释标签。"""
    return git("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()


def main() -> int:
    """命令行和 Git 共用目标解析，删除引用免构建，基点不明扩大范围。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("remote", nargs="?", default="origin")
    parser.add_argument("url", nargs="?")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--hook", action="store_true")
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--quick", action="store_true")
    parser.add_argument("--target", default="HEAD")
    parser.add_argument("--branch")
    parser.add_argument("--base")
    parser.add_argument(
        "--historical",
        action="store_true",
        help="使用当前工具复测引入快检之前的历史源码",
    )
    args = parser.parse_args()
    if args.historical and not args.quick:
        parser.error("历史工具模式仅供 --quick 独立复测")
    start = time.monotonic()
    root = Path(git("rev-parse", "--show-toplevel").strip())
    os.chdir(root)
    for key in git("rev-parse", "--local-env-vars").splitlines():
        os.environ.pop(key, None)
    url = args.url or (
        git("remote", "get-url", "--push", args.remote).strip()
        if args.remote in git("remote").splitlines()
        else args.remote
    )
    destination = re.sub(r"(?<=://)[^/]+@", "", url).split("?")[0]
    print("目标", destination, flush=True)
    refs = []
    if args.hook:
        refs = [line.split() for line in sys.stdin]
    else:
        branch = args.branch or git("branch", "--show-current").strip()
        if not branch:
            parser.error("游离提交请指定 --branch")
        refs.append(
            [
                "-",
                resolve(args.target),
                f"refs/heads/{branch}",
                resolve(args.base) if args.base else ZERO,
            ]
        )
    targets = {}
    for _, local, ref, remote in refs:
        if not local.strip("0"):
            print("删除引用，免构建", ref)
            continue
        sha = resolve(local)
        new = not remote.strip("0")
        if new and not args.base:
            query = ["git", "ls-remote", "--refs", url, "refs/heads/main"]
            if not args.hook:
                query.append(ref)
            try:
                rows = subprocess.check_output(
                    query, text=True, timeout=12, stderr=subprocess.DEVNULL
                )
                tips = {line.split()[1]: line.split()[0] for line in rows.splitlines()}
                remote = tips.get(ref, tips.get("refs/heads/main", ZERO))
            except (subprocess.SubprocessError, OSError):
                remote = ZERO
        known = (
            bool(remote.strip("0"))
            and subprocess.run(
                ["git", "cat-file", "-e", f"{remote}^{{commit}}"],
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
        paths = set(
            (
                git("diff", "--no-renames", "--name-only", "-z", remote, sha)
                if known
                else git("ls-tree", "-r", "--name-only", "-z", sha)
            ).split("\0")
        ) - {""}
        target = targets.setdefault(sha, {"refs": [], "paths": set()})
        target["paths"].update(paths)
        workflows = forecast(sha, ref, url, paths, not known)
        target["refs"].append(
            dict(
                destination=destination,
                ref=ref,
                base=remote if known else None,
                workflows=workflows,
            )
        )
        print(
            ref,
            sha,
            "基点",
            remote if known else "未知，检查全树",
            *workflows,
            sep="\n",
        )
    if not targets:
        return 0
    (root / "temp").mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="pre-push-", dir=root / "temp"))
    print("检查回执", output)
    failed = False
    for sha, target in targets.items():
        jobs = target["jobs"] = jobs_for(target.pop("paths"))
        for name, paths in jobs.items():
            print(
                f"  {name} ← {', '.join(paths[:2]) or '引用核对'} ({len(paths)})",
                flush=True,
            )
        if not args.preview:
            checking = time.monotonic()
            result = target["results"] = validate(
                root, sha, jobs, output / sha, historical=args.historical
            )
            target["seconds"] = round(time.monotonic() - checking, 2)
            if any(value in ("失败", "未验证") for value in result.values()):
                failed = True
                for row in target["refs"]:
                    command = [
                        "python3",
                        "scripts/ci/pre_push.py",
                        "--quick",
                        "--target",
                        sha,
                        "--branch",
                        row["ref"].removeprefix("refs/heads/"),
                    ]
                    if row["base"]:
                        command.extend(["--base", row["base"]])
                    if args.historical:
                        command.append("--historical")
                    print("复现", shlex.join(command))
            for state in ("通过", "失败", "未验证", "可选工具缺失"):
                print(state, [key for key, value in result.items() if value == state])
    print("仅远端完整验证", *CORE, "及符合条件的官网作业")
    print(f"耗时 {time.monotonic() - start:.1f}s")
    (output / "targets.json").write_text(
        json.dumps(targets, indent=2, ensure_ascii=False) + "\n"
    )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
