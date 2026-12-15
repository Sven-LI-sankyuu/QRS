"""解析 Git 推送或单次预览，从提交对象提取选中输入，用现有开发环境运行快检。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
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
from contextlib import contextmanager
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


def requires_full(paths, unknown):
    """只将影响明确的文档、界面和单领域改动留在快检，其余追加完整验证。"""
    if unknown:
        return True
    domains = set()
    for path in paths:
        if path.startswith(("frontend/src/", "frontend/public/")) and path.endswith(
            (".ts", ".tsx", ".css", ".json", ".svg", ".png", ".webp", ".ico")
        ):
            domains.add("frontend")
        elif match := re.fullmatch(
            r"backend/(?:src/qrs|tests/unit)/(analytics|data|experiment|factor|strategy)/(.+\.py)",
            path,
        ):
            if ENTRY.match(path) or re.search(
                r"/(?:__init__|.*(?:contract|schema)s?)\.py$", path
            ):
                return True
            domains.add(match[1])
        elif not (
            (
                path.startswith("docs/")
                and path.endswith(
                    (".md", ".png", ".svg", ".jpg", ".json", ".webp", ".webm", ".mp4")
                )
            )
            or path
            in {
                "README.md",
                "README.en.md",
                "README.ko.md",
                "README.ja.md",
                "CONTRIBUTING.md",
                "CHANGELOG.md",
                "AGENTS.md",
            }
        ):
            return True
    return len(domains) > 1


def event_scope(event, payload, sha):
    """从推送前位置或拉取请求目标分支到实际合并提交计算范围，无法证明时扩大。"""
    if not re.fullmatch("[0-9a-f]{40}", sha) or resolve("HEAD") != sha:
        raise ValueError("事件提交与检出位置不符")
    match event, payload:
        case "push", {"before": str(base), "after": after} if after == sha:
            pass
        case "pull_request", {"pull_request": {"base": {"sha": str(base)}}}:
            pass
        case _:
            base = None
    if (
        not base
        or not re.fullmatch("[0-9a-f]{40}", base)
        or base == ZERO
        or subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, sha], stderr=subprocess.DEVNULL
        ).returncode
    ):
        return None, set(git("ls-tree", "-r", "--name-only", "-z", sha).split("\0")) - {
            ""
        }
    return base, set(
        git("diff", "--no-renames", "--name-only", "-z", base, sha).split("\0")
    ) - {""}


def remote_checks(scope_only):
    """工作流先选择依赖，再独立复算并执行提交快检，无本地钩子或历史回执依赖。"""
    root = Path.cwd()
    sha = os.environ["GITHUB_SHA"]
    event = os.environ["GITHUB_EVENT_NAME"]
    payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    base, paths = event_scope(event, payload, sha)
    jobs = jobs_for(paths)
    full = requires_full(paths, base is None) or (
        os.environ["GITHUB_REPOSITORY"] == "Sven-LI-sankyuu/QRS"
        and os.environ["GITHUB_REF"] == "refs/heads/main"
    )
    print(
        "提交", sha, "基点", base or "未知", "完整验证", full, "快检", *jobs, flush=True
    )
    if scope_only:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
            for key, value in {
                "full": full,
                "python": bool(
                    jobs.keys() & {"unit", "entry", "style", "lock", "ci-contracts"}
                ),
                "node": "node" in jobs,
                "ibkr": any(
                    "/ibkr/" in p or "/unit/brokers/" in p for p in jobs.get("unit", [])
                ),
            }.items():
                print(f"{key}={str(value).lower()}", file=out)
        return 0
    timing = {}
    output = root / "temp/ci-quick"
    results = validate(root, sha, jobs, output, remote=True, timing=timing)
    print(json.dumps(dict(results=results, timing=timing), ensure_ascii=False))
    return int(any(v in ("失败", "未验证") for v in results.values()))


def pages_paths(pages):
    """从当前工作流读取推送路径，格式变化时要求重新核对。"""
    paths = re.findall(r"^      - '([^']+)'$", pages, re.M)
    if not paths or "branches: [main]" not in pages:
        raise ValueError("官网触发规则变化")
    return paths


def forecast(sha: str, ref: str, url: str, paths: set[str], unknown: bool) -> list[str]:
    """从目标提交读取官网路径，远端策略、手工触发和大差异注明不确定。"""
    public = url.removesuffix(".git").endswith(
        ("/Sven-LI-sankyuu/QRS", ":Sven-LI-sankyuu/QRS")
    )
    full = (public and ref == "refs/heads/main") or requires_full(paths, unknown)
    result = [
        "quick.yml → 快检",
        "ci.yml → "
        + (", ".join(CORE) if full else "预计仅快检，远端基点不明则追加完整验证"),
    ]
    try:
        pages = git("show", f"{sha}:.github/workflows/pages.yml")
        ci = git("show", f"{sha}:.github/workflows/ci.yml")
        patterns = pages_paths(pages)
        if (
            not all(f"  {name}:\n" in ci for name in CORE)
            or "\n  push:\n  pull_request:" not in ci
            or "--remote" not in git("show", f"{sha}:.github/workflows/quick.yml")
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
    if not public:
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
        if path.endswith((".tsbuildinfo", ".eslintcache")) or path.startswith(
            ("frontend/node_modules/", "backend/.venv/")
        ):
            raise ValueError(f"禁止在提交中携带依赖或检查缓存 {path}")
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


@contextmanager
def snapshot_path(root, output, enabled):
    """锁定稳定路径供工具定位输入。并发、历史和远端检查各用独立的新目录。"""
    output.mkdir(parents=True, exist_ok=True)
    fresh = output / "source"
    if not enabled or os.name != "posix":
        yield fresh, None
        return
    import fcntl

    cache = root / "temp/quick-frontend"
    if cache.is_symlink() or (cache / "lock").is_symlink():
        yield fresh, None
        return
    cache.mkdir(mode=0o700, exist_ok=True)
    with (cache / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield fresh, None
            return
        source = cache / "source"
        if source.exists() or source.is_symlink():
            # 上次中断留下的源码不作为输入，也不清理来源不明的目录。
            yield fresh, None
            return
        try:
            yield source, cache
        finally:
            if source.exists():
                source.rename(fresh)


def cache_key(source):
    """增删、改名、配置或依赖变化时清空增量输入，普通源码编辑交给工具按内容判断。"""
    deps = (source / "frontend/node_modules").resolve()
    digest = hashlib.sha256()
    for path in (
        deps / ".pnpm/lock.yaml",
        deps / ".modules.yaml",
        deps / ".bin/tsc",
        deps / ".bin/eslint",
    ):
        if not path.is_file():
            return None
        digest.update(os.fsencode(path))
        digest.update(str(path.stat().st_ctime_ns).encode())
        digest.update(path.read_bytes())
    for row in subprocess.check_output(
        [
            "git",
            "ls-files",
            "--stage",
            "-z",
            "--",
            "frontend",
            "docs/manual",
            "scripts/ci",
            "scripts/check-ci.sh",
        ],
        cwd=source,
    ).split(b"\0"):
        if not row:
            continue
        _, name = row.split(b"\t", 1)
        digest.update(
            (
                name
                if name.startswith(b"frontend/src/")
                and name.endswith((b".ts", b".tsx"))
                else row
            )
            + b"\0"
        )
    return digest.hexdigest()


@contextmanager
def incremental(source, cache, timing):
    """仅复用同一安装及配置生成的原生文件。始终让编译器重新读取源码和跨文件依赖。"""
    timing["incremental"] = False
    if cache is None or not (key := cache_key(source)):
        yield
        return
    state = cache / "inputs.sha256"
    names = ("tsconfig.app.tsbuildinfo", "tsconfig.node.tsbuildinfo", ".eslintcache")

    def signature(folder):
        """将工具文件字节和输入绑定，截断、替换或中断写入均令下次冷启。"""
        hashes = [key]
        for name in names:
            path = folder / name
            if path.is_symlink() or not path.is_file():
                return None
            hashes.append(hashlib.sha256(path.read_bytes()).hexdigest())
        return " ".join(hashes)

    frontend = source / "frontend"
    if (
        state.is_file()
        and not state.is_symlink()
        and (saved := signature(cache))
        and state.read_bytes() == saved.encode()
    ):
        for name in names:
            target = frontend / name
            (cache / name).replace(target)
            if name.endswith(".tsbuildinfo"):
                os.utime(target, (1, 1))
        timing["incremental"] = True
    state.unlink(missing_ok=True)
    yield
    if (value := signature(frontend)) and key == cache_key(source):
        for name in names:
            (frontend / name).replace(cache / name)
        state.write_text(value)


def validate(root, sha, jobs, output, *, historical=False, timing=None, remote=False):
    """每次从 Git 重新提取，任一输入准备失败均不放行。"""
    start = time.monotonic()
    timing = timing if timing is not None else {}
    enabled = "types" in jobs and not historical and not remote
    try:
        with snapshot_path(root, output, enabled) as (source, cache):
            inputs(sha, jobs, source, root)
            with incremental(source, cache, timing):
                timing["snapshot"] = round(time.monotonic() - start, 3)
                return run_checks(root, source, jobs, output, historical, timing)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"准备或检查提交失败 {exc}", file=sys.stderr)
        return {name: "失败" if name == "boundary" else "未验证" for name in jobs}


def run_checks(root, source, jobs, output, historical, timing):
    """失败不截断其他独立检查，分别记录等待和命令运行时间。"""
    results = {}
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
        started = time.monotonic()
        status = subprocess.run(
            command, env=dict(os.environ, QRS_CI_OUTPUT=str(output / job))
        ).returncode
        timing["jobs"][job] = {
            "queue": round(started - queued, 3),
            "command": round(time.monotonic() - started, 3),
        }
        return "通过" if not status else "未验证" if status in (126, 127) else "失败"

    selected = [job for job in jobs if job != "boundary"]
    selected.sort(key=lambda job: job not in {"types", "node", "lint"})
    timing["jobs"] = {}
    queued = time.monotonic()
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
    mode.add_argument("--scope", action="store_true", help="从 Actions 事件选择检查")
    mode.add_argument(
        "--remote",
        dest="event_check",
        action="store_true",
        help="执行 Actions 事件快检",
    )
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
    if args.event_check or args.scope:
        return remote_checks(args.scope)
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
                root,
                sha,
                jobs,
                output / sha,
                historical=args.historical,
                timing=target.setdefault("timing", {}),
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
    print("远端快检和完整验证分别核实，官网按触发范围另查")
    print(f"耗时 {time.monotonic() - start:.1f}s")
    (output / "targets.json").write_text(
        json.dumps(targets, indent=2, ensure_ascii=False) + "\n"
    )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
