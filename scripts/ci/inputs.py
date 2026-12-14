"""离线比对发行清单、网站资源和已安装的前端依赖，任何不一致均阻止快检。"""

import json
import re
import subprocess
import sys
from pathlib import Path


def frontend():
    """核对 pnpm 安装快照和直接依赖声明。"""
    import yaml

    lock = Path("pnpm-lock.yaml").read_bytes()
    if lock != Path("node_modules/.pnpm/lock.yaml").read_bytes():
        raise ValueError("已安装前端依赖与待推锁文件不同")
    installed = yaml.safe_load(lock)["importers"]["."]
    package = json.loads(Path("package.json").read_text())
    for group in ("dependencies", "devDependencies", "optionalDependencies"):
        specs = {k: v["specifier"] for k, v in installed.get(group, {}).items()}
        if specs != package.get(group, {}):
            raise ValueError(f"锁文件未同步 {group}")


def manifest():
    """检查所有发行文件在目标索引中均为普通文件。"""
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], text=True)
    tracked = {
        row.split("\t", 1)[1] for row in entries.split("\0") if row.startswith("100")
    }
    files = json.loads(Path("release/public-manifest.yaml").read_text())["files"]
    if len(files) != len(set(files)) or set(files) - tracked:
        raise ValueError(f"发行文件重复、缺失或含链接 {set(files) - tracked}")


def assets():
    """核对网页构建与各语种说明直接引用的本地媒体。"""
    for name in ("LICENSE", "COMMERCIAL.md", "THIRD_PARTY_NOTICES.md"):
        if not Path(name).read_text().strip():
            raise ValueError(f"前端引用的发行文件为空 {name}")
    sources = [*Path(".").glob("README*.md"), *Path("docs/manual").glob("*.md")]
    manual = Path("docs/manual")
    slugs = set()
    for chapter in json.loads((manual / "manifest.json").read_text()):
        slug = chapter["slug"]
        if not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", slug) or slug in slugs:
            raise ValueError(f"手册章节名称无效或重复 {slug}")
        slugs.add(slug)
        if not (manual / f"{slug}.md").is_file():
            raise ValueError(f"手册章节缺失 {slug}")
        if "en-US" in chapter.get("translations", []):
            text = (manual / "en" / f"{slug}.md").read_text()
            if not re.search("^# .+", text, re.M):
                raise ValueError(f"英文手册缺少标题 {slug}")
    names = {"docs/assets/preview-backtest.png"}
    script = Path("frontend/scripts/finalize-pages-dist.mjs")
    if script.exists():
        names.update(
            "docs/assets/" + item
            for item in re.findall(
                r"qrs-launch-[\w-]+\.(?:mp4|webm)", script.read_text()
            )
        )
    for path in sources:
        names.update(re.findall(r"docs/assets/[\w.-]+", path.read_text()))
    entries = subprocess.check_output(
        ["git", "ls-files", "--stage", "-z", "--", "docs/assets"], text=True
    )
    blobs = {}
    for row in entries.split("\0"):
        if row.startswith("100"):
            mode, path = row.split("\t", 1)
            blobs[path] = mode.split()[1]
    for name in names:
        if name not in blobs or not int(
            subprocess.check_output(["git", "cat-file", "-s", blobs[name]])
        ):
            raise ValueError(f"网页资源缺失 {name}")


if __name__ == "__main__":
    {"assets": assets, "inputs": manifest, "node": frontend}[sys.argv[1]]()
