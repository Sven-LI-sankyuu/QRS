"""直接读取待推 Git 对象，核对仓库边界、常见凭据和基础语法。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from inputs import SECRET_PATTERN, user_workspace

ZERO = "0" * 40


def git(*args: str, data=None) -> str:
    """保留零字节分隔的路径，不读取工作树文件。"""
    return subprocess.check_output(
        ["git", *args], input=data, text=True, errors="surrogateescape"
    )


def resolve(rev: str) -> str:
    """只接受可解析的提交，支持带注释标签。"""
    return git("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").strip()


def check_path(mode, path):
    """检查目标树和新增文件名，拒绝工作区、嵌套仓库、凭据和检查缓存。"""
    name = Path(path).name
    if (
        mode == "160000"
        or user_workspace(Path(path))
        or (mode == "120000" and path.startswith("workspaces/"))
        or name == "qrs-workspace.json"
    ):
        raise ValueError(f"平台边界冲突 {path}")
    if path.startswith(
        (".cache/", "frontend/node_modules/", "backend/.venv/")
    ) or path.endswith((".tsbuildinfo", ".eslintcache")):
        raise ValueError(f"禁止提交依赖或检查缓存 {path}")
    if (
        path.startswith(".runtime/")
        or name in {".env", "id_rsa", "id_ed25519", "credentials.json"}
        or (
            name.startswith(".env.")
            and not name.endswith((".example", ".sample", ".template"))
        )
        or name.endswith((".p12", ".pfx", ".key"))
    ):
        raise ValueError(f"疑似本机凭据文件 {path}")


def tree(sha):
    """核对整棵目录树，只在临时目录还原链接，防止链接链条越界。"""
    files = {}
    links = {}
    for row in git("ls-tree", "-rz", sha).split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            mode, _, blob = meta.split()
            check_path(mode, path)
            files[path] = blob
            if mode == "120000":
                links[path] = git("cat-file", "blob", blob)
    if links:
        with tempfile.TemporaryDirectory(dir="temp") as directory:
            root = Path(directory).resolve()
            for path, target in links.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).symlink_to(target)
            for path in links:
                actual = (root / path).resolve()
                if not actual.is_relative_to(root) or user_workspace(
                    actual.relative_to(root)
                ):
                    raise ValueError(f"平台链接越界 {path}")
    return files


def additions(base, sha, files):
    """已知基点时也检查中途加入又删除的内容。没有本地基点时检查整个目标树。"""
    if not base:
        return set(files.items())
    commits = git("rev-list", sha, "^" + base)
    if not commits:
        return set()
    changes = git(
        "diff-tree",
        "--stdin",
        "-r",
        "-m",
        "--root",
        "--no-renames",
        "--no-commit-id",
        "--raw",
        "--no-abbrev",
        "-z",
        data=commits,
    ).split("\0")
    added = set()
    for meta, path in zip(changes[:-1:2], changes[1::2], strict=True):
        _, mode, _, blob, _ = meta.split()
        if mode != "000000":
            check_path(mode, path)
            added.add((path, blob))
    return added


def inspect_blob(path, data, syntax):
    """只报告文件名和位置。历史内容仅查凭据，语法错误允许在后续提交修正。"""
    if b"\0" not in data[:8192] and SECRET_PATTERN.search(
        data.decode("utf-8", "replace")
    ):
        raise ValueError(f"疑似凭据，请检查推送历史中的 {path}")
    if not syntax:
        return
    try:
        if path.endswith(".py"):
            compile(data, path, "exec")
        elif path.endswith(".json") and not path.startswith(
            (".vscode/", "frontend/vendor/")
        ):
            try:
                json.loads(data)
            except UnicodeDecodeError as exc:
                # UTF-8 BOM 会先被解码器移除，位置应对应原文件。
                position = len(data) - len(exc.object) + exc.start + 1
                raise ValueError(f"JSON 编码错误 {path}:字节 {position}") from None
        elif path.endswith(".sh") or path.startswith(".githooks/"):
            shell = "sh" if data.startswith(b"#!/bin/sh\n") else "bash"
            if subprocess.run(
                [shell, "-n"], input=data, stderr=subprocess.DEVNULL
            ).returncode:
                raise ValueError(f"Shell 语法错误 {path}")
    except (SyntaxError, json.JSONDecodeError) as exc:
        raise ValueError(f"语法错误 {path}:{exc.lineno}") from None


def check(blobs, files):
    """通过一个 Git 进程依次读对象，避免为每个文件创建检出目录或解释器。"""
    with subprocess.Popen(
        ["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        for path, blob in sorted(blobs):
            process.stdin.write((blob + "\n").encode())
            process.stdin.flush()
            oid, kind, size = process.stdout.readline().split()
            if oid.decode() != blob or kind != b"blob":
                raise ValueError(f"无法读取待推内容 {path}")
            data = process.stdout.read(int(size))
            if len(data) != int(size) or process.stdout.read(1) != b"\n":
                raise ValueError(f"对象读取不完整 {path}")
            inspect_blob(path, data, files.get(path) == blob)
        process.stdin.close()
        if process.wait():
            raise ValueError("Git 对象读取失败")


def main():
    """钩子采用 Git 提供的真实推送目标，独立复测可指定基点，预览不读文件正文。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("remote", nargs="?", default="origin")
    parser.add_argument("url", nargs="?")
    mode = parser.add_mutually_exclusive_group(required=True)
    for option in ("--hook", "--preview", "--quick"):
        mode.add_argument(option, action="store_true")
    parser.add_argument("--target", default="HEAD")
    parser.add_argument("--branch")
    parser.add_argument("--base")
    args = parser.parse_args()
    start = time.monotonic()
    os.chdir(git("rev-parse", "--show-toplevel").strip())
    if args.hook:
        refs = [line.split() for line in sys.stdin]
    else:
        branch = args.branch or git("branch", "--show-current").strip()
        if not branch:
            parser.error("游离提交请指定 --branch")
        ref = "refs/heads/" + branch
        if args.base:
            base = resolve(args.base)
        else:
            line = git("ls-remote", "--refs", "--", args.remote, ref)
            base = line.split()[0] if line else ZERO
        refs = [("-", resolve(args.target), ref, base)]
    targets = {}
    for _, local, ref, remote in refs:
        if local == ZERO:
            continue
        sha = resolve(local)
        base = (
            remote
            if remote != ZERO
            and subprocess.run(
                ["git", "cat-file", "-e", f"{remote}^{{commit}}"],
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
            else None
        )
        targets.setdefault(sha, []).append(dict(ref=ref, base=base))
    if not targets:
        return 0
    Path("temp").mkdir(exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="pre-push-", dir="temp"))
    print("本地推送检查", output, flush=True)
    records = {}
    failed = False
    for sha, rows in targets.items():
        started = time.monotonic()
        record = records[sha] = dict(refs=rows, status="未验证")
        try:
            files = tree(sha)
            blobs = set()
            for base in {row["base"] for row in rows}:
                blobs.update(additions(base, sha, files))
            record["count"] = len(blobs)
            print(sha, len(files), "项边界检查，待查内容", len(blobs), flush=True)
            if not args.preview:
                check(blobs, files)
                record["status"] = "通过"
        except (
            OSError,
            ValueError,
            RuntimeError,
            subprocess.CalledProcessError,
        ) as exc:
            failed = True
            print(f"{sha} 推送检查失败 {exc}", file=sys.stderr)
            record["status"] = "失败"
        record["seconds"] = round(time.monotonic() - started, 3)
    (output / "targets.json").write_text(
        json.dumps(records, indent=2, ensure_ascii=False) + "\n"
    )
    print(f"耗时 {time.monotonic() - start:.1f}s")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
