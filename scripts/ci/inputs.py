"""离线比对发行清单和网站资源，提供本地推送与公开审计共用的凭据规则。"""

import hashlib
import json
import re
import subprocess
import sys
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

SECRET_PATTERN = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9]{30,}|sk-[A-Za-z0-9]{24,}|"
    r"https://open.feishu.cn/open-apis/bot/v2/hook/[0-9a-f-]{30,}|"
    r"-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----)"
)


READMES = (
    "README.md",
    "docs/readme/README.en.md",
    "docs/readme/README.ja.md",
    "docs/readme/README.ko.md",
)


class ReadmeLinks(HTMLParser):
    """读取 README 的 HTML 链接和不同主题、分辨率的候选图片。"""

    def __init__(self):
        """使用标准 HTML 解析器读取图片地址。"""
        super().__init__()
        self.targets = []

    def handle_starttag(self, tag, attrs):
        """提取导航、图片和候选资源，外部链接由调用方过滤。"""
        attributes = dict(attrs)
        if tag == "a" and (target := attributes.get("href")):
            self.targets.append(target)
        if tag in {"img", "source"}:
            if target := attributes.get("src"):
                self.targets.append(target)
            for candidate in (attributes.get("srcset") or "").split(","):
                if candidate.strip():
                    self.targets.append(candidate.split()[0])


def readme_targets(source: str) -> list[str]:
    """合并 Markdown 与 HTML 目标，供本地检查和发行树审计共用。"""
    links = ReadmeLinks()
    links.feed(source)
    links.close()
    return links.targets + re.findall(r"\]\(([^)]+)\)", source)


def user_workspace(path: Path) -> bool:
    """接收相对仓库的规范路径，工作区目录只公开官方案例。"""
    return path.is_relative_to("workspace") or (
        path.is_relative_to("workspaces")
        and not path.is_relative_to("workspaces/examples")
    )


@cache
def markdown_headings(source: str) -> set[str]:
    """按 Markdown 标题生成章节名，跳过代码示例并为同名标题编号。"""
    from markdown_it import MarkdownIt

    tokens = MarkdownIt().parse(source)
    result = set()
    for i, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        title = "".join(
            part.content
            for part in tokens[i + 1].children
            if part.type in {"text", "code_inline"}
        )
        stem = re.sub(r"[^\w \-\u0300-\u036f]", "", title.lower()).replace(" ", "-")
        anchor = stem
        index = 0
        while anchor in result:
            index += 1
            anchor = f"{stem}-{index}"
        result.add(anchor)
    return result


def check_skill_links(root: Path, files: set[str] | None = None) -> None:
    """检查公开技能的本地引用。主仓按白名单预检，导出后再核对实际章节。"""
    from markdown_it import MarkdownIt

    root = root.resolve()
    parser = MarkdownIt().enable(["table", "strikethrough"])
    for path in sorted((root / ".agents/skills").rglob("*.md")):
        relative = path.relative_to(root).as_posix()
        if files is not None and relative not in files:
            continue
        for token in parser.parse(path.read_text()):
            for part in token.children or ():
                link = part.attrGet("href") or part.attrGet("src")
                if not link:
                    continue
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                target = (
                    (path.parent / unquote(url.path)).resolve() if url.path else path
                )
                if (
                    not target.is_relative_to(root)
                    or not target.is_file()
                    or (
                        files is not None
                        and target.relative_to(root).as_posix() not in files
                    )
                ):
                    raise ValueError(f"{relative} 引用了未公开的文件 {unquote(link)}")
                if (
                    url.fragment
                    and target.suffix == ".md"
                    and unquote(url.fragment)
                    not in markdown_headings(target.read_text())
                ):
                    raise ValueError(f"{relative} 引用了不存在的章节 {unquote(link)}")


def check_public_commands(root: Path, files: set[str]) -> None:
    """从用户安装指令核对发行文件。启动器用相对路径执行的子脚本也必须到场。"""
    launchers = {
        f"scripts/web/start-{part}.sh" for part in ("backend", "frontend", "web-stack")
    }
    required = launchers | {
        "scripts/web/web-start-common.sh",
        "backend/pyproject.toml",
        "backend/uv.lock",
        "frontend/.npmrc",
        "frontend/package.json",
        "frontend/pnpm-lock.yaml",
        "frontend/server/serve.mjs",
        "frontend/server/auth-path.mjs",
        "frontend/server/check-build-inputs.mjs",
    }
    for name in (*READMES, "docs/GettingStarted.md", "CONTRIBUTING.md"):
        required.add(name)
        if name in files and (root / name).is_file():
            required.update(
                re.findall(
                    r"(?<![\w/.-])(?:scripts|workspaces/examples|backend/tests|frontend/server)/"
                    r"[\w./-]+\.(?:sh|py|mjs)\b",
                    (root / name).read_text(),
                )
            )
    for name in sorted(required):
        path = root / name
        if name not in files or not path.is_file() or path.is_symlink():
            raise ValueError(f"公开命令缺少文件：{name}")
        if name in launchers and not path.stat().st_mode & 0o100:
            raise ValueError(f"公开启动器缺少执行权限：{name}")


def changed_locks(root: Path, recorded: dict[str, str]) -> list[str]:
    """锁文件和物料清单需同步，普通输入检查与公开审计共用同一判断。"""
    expected = {"backend/uv.lock", "frontend/pnpm-lock.yaml"}
    return sorted(
        name
        for name in expected | recorded.keys()
        if name not in expected
        or not (root / name).is_file()
        or hashlib.sha256((root / name).read_bytes()).hexdigest() != recorded.get(name)
    )


def manifest():
    """检查所有发行文件在目标索引中均为普通文件。"""
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z"], text=True)
    tracked = {
        row.split("\t", 1)[1] for row in entries.split("\0") if row.startswith("100")
    }
    files = json.loads(Path("release/public-manifest.yaml").read_text())["files"]
    if any(user_workspace(Path(path)) for path in files):
        raise ValueError("发行清单含用户工作区")
    if any(path.lower().endswith((".mp4", ".webm")) for path in files):
        raise ValueError("视频请单独托管，公开源码仅保留预览和链接")
    if len(files) != len(set(files)) or set(files) - tracked:
        raise ValueError(f"发行文件重复、缺失或含链接 {set(files) - tracked}")
    check_skill_links(Path.cwd(), set(files))
    check_public_commands(Path.cwd(), set(files))
    locks = json.loads(Path("release/sbom.json").read_text())["locks"]
    if changed := changed_locks(Path.cwd(), locks):
        raise ValueError(f"请核对依赖并同步 release/sbom.json，锁文件不一致 {changed}")


def assets():
    """核对网页构建与各语种说明直接引用的本地媒体。"""
    for name in ("LICENSE", "COMMERCIAL.md", "THIRD_PARTY_NOTICES.md"):
        if not Path(name).read_text().strip():
            raise ValueError(f"前端引用的发行文件为空 {name}")
    manual = Path("docs/manual")
    slugs = set()
    for chapter in json.loads((manual / "manifest.json").read_text()):
        slug = chapter["slug"]
        if not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", slug) or slug in slugs:
            raise ValueError(f"手册章节名称无效或重复 {slug}")
        slugs.add(slug)
        if not (manual / f"{slug}.md").is_file():
            raise ValueError(f"手册章节缺失 {slug}")
        for locale in chapter.get("translations", []):
            text = (manual / locale[:2] / f"{slug}.md").read_text()
            title = re.match(r"^# (.+)", text)
            if not title or title[1].strip() != chapter["titles"][locale]:
                raise ValueError(f"手册译文与目录标题不符 {locale}/{slug}")
    names = {"docs/assets/preview-backtest.png"}
    root = Path.cwd()
    for name in READMES:
        path = root / name
        for target in readme_targets(path.read_text()):
            target = target.strip("<>").split("#")[0]
            if not target or re.match(r"\w+://|mailto:", target):
                continue
            resolved = (path.parent / target).resolve()
            if not resolved.is_relative_to(root) or not resolved.exists():
                raise ValueError(f"{name} 引用了不可达的仓库路径 {target}")
            if resolved.is_relative_to(root / "docs/assets"):
                names.add(resolved.relative_to(root).as_posix())
    for path in manual.glob("*.md"):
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
    {"assets": assets, "inputs": manifest}[sys.argv[1]]()
