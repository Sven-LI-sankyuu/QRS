"""校验发行输入的真实位置和平台 Git 索引，供构建、提交钩子和持续集成共用。"""

import json
import os
import re
import subprocess
import sys
from functools import cache
from pathlib import Path

BACKEND = Path(__file__).resolve().parent
PLATFORM = BACKEND.parent


@cache
def marked(path):
    """同一次构建内复用已检查的父目录。"""
    return (path / "qrs-workspace.json").is_file() or (
        path.parent != path and marked(path.parent)
    )


def check_path(path):
    """拒绝工作区边界、其中的实际文件和嵌套工作区标记。"""
    configured = os.environ.get("QRS_WORKSPACE")
    roots = [PLATFORM / "workspace"]
    if configured:
        roots.append(Path(configured).expanduser().resolve())
    for tested in {path.absolute(), path.resolve()}:
        if (
            any(tested.is_relative_to(root) for root in roots)
            or (
                tested.is_relative_to(PLATFORM / "workspaces")
                and not tested.is_relative_to(PLATFORM / "workspaces/examples")
            )
            or tested.name == "qrs-workspace.json"
            or marked(tested)
        ):
            raise ValueError(f"平台输入引用用户工作区：{path}")


def check_index():
    """检查所有暂存项，包括强制加入的文件、链接和子模块。"""
    entries = subprocess.check_output(
        ["git", "-C", str(PLATFORM), "ls-files", "--stage", "-z"]
    )
    for line in entries.split(b"\0"):
        if line:
            mode, raw = line.split(b"\t", 1)
            if mode.startswith(b"160000 "):
                raise ValueError(f"平台仓库禁止嵌套 Git 引用：{os.fsdecode(raw)}")
            path = PLATFORM / os.fsdecode(raw)
            if path.is_relative_to(PLATFORM / "workspaces") and not mode.startswith(
                b"100"
            ):
                raise ValueError(f"公开案例仅允许普通文件：{path}")
            check_path(path)
            if mode.startswith(b"120000 "):
                blob = mode.split()[1]
                target = subprocess.check_output(
                    ["git", "-C", str(PLATFORM), "cat-file", "blob", blob]
                )
                check_path(path.parent / os.fsdecode(target))


def check_sources():
    """包源码和公开示例只接受普通文件，拒绝链接及嵌套工作区。"""
    configured = os.environ.get("QRS_WORKSPACE")
    actual = Path(configured).expanduser().resolve() if configured else None
    for source in (BACKEND / "src", PLATFORM / "workspaces/examples"):
        if actual and actual.is_relative_to(source):
            raise ValueError("构建目录包含指定工作区")
        check_path(source)
        for path in source.rglob("*"):
            if path.is_symlink() or path.name == "qrs-workspace.json":
                raise ValueError(f"构建输入含链接或工作区：{path}")


def docker_rules():
    """Docker 仅发送公开清单中构建会读取的文件，目录下新增文件默认排除。"""
    files = json.loads((PLATFORM / "release/public-manifest.yaml").read_text())["files"]
    names = set()
    manual = PLATFORM / "docs/manual/manifest.json"
    if manual.is_file():
        check_path(manual)
        names.add("docs/manual/manifest.json")
        for chapter in json.loads(manual.read_text()):
            slug = chapter["slug"]
            if not re.fullmatch(r"[a-z0-9-]+", slug):
                raise ValueError("手册章节名称无效")
            source = manual.with_name(slug + ".md")
            check_path(source)
            if not source.is_file() or source.resolve() != source:
                raise ValueError(f"手册章节缺失或含链接：{slug}")
            names.add(source.relative_to(PLATFORM).as_posix())
    for name in files:
        if name.startswith(
            (
                "backend/",
                "frontend/",
                "workspaces/examples/",
                "docs/",
                "release/",
                ".agents/skills/qrs-backtest-ingest/scripts/",
            )
        ) or name in {
            "LICENSE",
            "COMMERCIAL.md",
            "README.md",
            "THIRD_PARTY_NOTICES.md",
        }:
            if (
                not name.startswith("backend/tests/")
                and not name.startswith("release/tools/")
                and name != "frontend/vendor/README.md"
            ):
                check_path(PLATFORM / name)
                names.add(name)
    return (
        "# 逐文件构建清单由 python3 backend/hatch_build.py --dockerignore 生成。\n**\n"
        + "".join("!" + name + "\n" for name in sorted(names))
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--dockerignore"]:
        (PLATFORM / ".dockerignore").write_text(docker_rules())
    else:
        check_index()
        if (PLATFORM / ".dockerignore").read_text() != docker_rules():
            raise ValueError(
                "更新构建清单：python3 backend/hatch_build.py --dockerignore"
            )
else:
    from hatchling.builders.hooks.plugin.interface import BuildHookInterface

    class WorkspaceBoundary(BuildHookInterface):
        """在打包前核验源码和外部示例的来源。"""

        def initialize(self, version, build_data):
            """准备经核验的公开示例，同样支持从源码包重新构建。"""
            check_sources()
            for relative, packaged in (
                ("THIRD_PARTY_NOTICES.md", "qrs/_distribution/THIRD_PARTY_NOTICES.md"),
                (
                    "release/licenses/standard/CC-BY-4.0.txt",
                    "qrs/factor/library/catalogs/FACTORMINER-LICENSE.txt",
                ),
            ):
                source = BACKEND / relative
                if not source.is_file():
                    source = PLATFORM / relative
                check_path(source)
                if source.resolve() != source or not source.is_file():
                    raise ValueError(f"发行许可文件缺失或含链接：{relative}")
                target = packaged if self.target_name == "wheel" else relative
                build_data["force_include"][str(source)] = target
            examples = PLATFORM / "workspaces/examples"
            if not examples.is_dir():
                examples = BACKEND / "examples"
            for relative in (
                "classic_channel/strategy.py",
                "classic_channel/deployment.yaml",
                "classic_channel/run.py",
                "classic_channel/prices.csv",
                "protected_equity/strategy.py",
                "protected_equity/clock.py",
                "protected_equity/continuity.py",
                "protected_equity/run.py",
                "custom_factor_plugin/src/qrs_example_factor/__init__.py",
            ):
                path = examples / relative
                check_path(path)
                if path.resolve() != path or not path.is_file():
                    raise ValueError(f"公开示例文件缺失或含链接：{relative}")
                destination = (
                    "qrs/_distribution/examples/"
                    if self.target_name == "wheel"
                    else "examples/"
                )
                build_data["force_include"][str(path)] = destination + relative
