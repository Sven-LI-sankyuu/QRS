"""审计公开源码与实际构建产物的六类发布门禁，接口拒写通过真实应用执行核验。

文本扫描、版本许可证据、来源人工核验记录和接口结果分别报告，任一缺失均失败。
"""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path

PATTERNS = {
    "secrets": re.compile(
        r"(?:gh[pousr]_[A-Za-z0-9]{30,}|sk-[A-Za-z0-9]{24,}|"
        r"https://open.feishu.cn/open-apis/bot/v2/hook/[0-9a-f-]{30,}|"
        r"-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----)"
    ),
    "accounts_and_private_domains": re.compile(r"\b(?:DU|U)\d{6,10}\b"),
    "local_paths": re.compile(r"/(?:Users|home)/[A-Za-z0-9_-]+/"),
}


def sha256(path: Path) -> str:
    """核对证据原始字节，避免报告与待发布内容脱节。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_files(root: Path):
    """扫描白名单源文件，安装缓存和测试存储不属于公开提交内容。"""
    receipt = json.loads((root / "release/export-receipt.json").read_text())
    declared = {item["path"] for item in receipt["files"]}
    ignored = {
        ".git",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "temp",
        "dist",
        "dist-pages",
    }
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if (
            any(part in ignored for part in relative.parts)
            or path.suffix == ".tsbuildinfo"
        ):
            continue
        if path.is_file() and relative.as_posix() not in declared | {
            "release/export-receipt.json"
        }:
            raise ValueError(f"公开树出现白名单之外的文件: {relative}")
    for item in receipt["files"]:
        path = root / item["path"]
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"公开文件缺失或为软链: {item['path']}")
        if sha256(path) != item["sha256"]:
            raise ValueError(f"导出后源码发生改变: {item['path']}")
        yield item["path"], path.read_bytes()


def scan_text(name: str, data: bytes, gates: dict, private_pattern=None):
    """只记录命中位置与规则，秘密值不写入报告或控制台。"""
    if private_pattern and private_pattern.search(name):
        gates["accounts_and_private_domains"].append(
            {"file": name, "rule": "private_artifact_name"}
        )
    try:
        source = data.decode()
    except UnicodeError:
        return
    for category, pattern in PATTERNS.items():
        for match in pattern.finditer(source):
            gates[category].append(
                {"file": name, "line": source[: match.start()].count("\n") + 1}
            )
    if "/_distribution/" not in name and name.startswith(
        ("backend/src/", "frontend/src/", "docs/")
    ):
        for value in re.findall(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b", source):
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                continue
            if not address.is_loopback and not address.is_unspecified:
                gates["accounts_and_private_domains"].append(
                    {"file": name, "rule": "fixed_nonloopback_address"}
                )
    if private_pattern and private_pattern.search(source) and "/licenses/" not in name:
        gates["accounts_and_private_domains"].append(
            {"file": name, "rule": "private_release_policy"}
        )


def audit_licenses(root: Path) -> list:
    """逐项核对物料证据与上游来源处理记录，未分发组件单独表达。"""
    issues = []
    required = [
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "COMMERCIAL.md",
        "release/sbom.json",
        "release/rights-review.json",
    ]
    for name in required:
        if not (root / name).is_file():
            issues.append({"missing": name})
    if issues:
        return issues
    sbom = json.loads((root / "release/sbom.json").read_text())
    for name, checksum in sbom["locks"].items():
        if sha256(root / name) != checksum:
            issues.append({"lock_changed": name})
    for package in sbom["packages"]:
        if package["status"] == "installed_license_text_missing":
            issues.append(
                {"package": package["name"], "reason": "missing_license_text"}
            )
        for evidence in package["license_evidence"]:
            path = root / evidence["path"]
            if not path.is_file() or sha256(path) != evidence["sha256"]:
                issues.append(
                    {"package": package["name"], "evidence_invalid": evidence["path"]}
                )
    notices = (root / "THIRD_PARTY_NOTICES.md").read_text()
    if (
        "TradingView Lightweight Charts" not in notices
        or "https://www.tradingview.com/" not in notices
    ):
        issues.append({"reason": "missing_tradingview_public_notice"})
    return issues


class ReadmeImages(HTMLParser):
    """提取 README 中图片及按主题、分辨率选择的候选资源。"""

    def __init__(self):
        """使用标准 HTML 解析器读取图片地址。"""
        super().__init__()
        self.targets = []

    def handle_starttag(self, tag, attrs):
        """记录 img 和 source 的本地资源引用，交给文档链接检查。"""
        if tag in {"img", "source"}:
            attributes = dict(attrs)
            if target := attributes.get("src"):
                self.targets.append(target)
            for candidate in (attributes.get("srcset") or "").split(","):
                if candidate.strip():
                    self.targets.append(candidate.split()[0])


def audit_links(root: Path) -> list:
    """公开文档与技能的相对链接必须指向同一公开树中的可达材料。"""
    issues = []
    manual = root / "docs/manual"
    chapters = {
        item["slug"] for item in json.loads((manual / "manifest.json").read_text())
    }
    workspace_routes = {
        "/",
        "/strategies",
        "/factors",
        "/experiments",
        "/deployments",
        "/data",
        "/market-watch",
        "/settings",
    }
    paths = [
        root / "README.md",
        root / "COMMERCIAL.md",
        root / "THIRD_PARTY_NOTICES.md",
    ]
    paths += [
        root / name
        for name in ("README.en.md", "CONTRIBUTING.md")
        if (root / name).is_file()
    ]
    paths += list((root / ".github/ISSUE_TEMPLATE").glob("*.md"))
    paths += list((root / "docs").rglob("*.md")) + list(
        (root / ".agents/skills").rglob("*.md")
    )
    for path in paths:
        source = path.read_text()
        if len(re.findall(r"^```", source, flags=re.M)) % 2:
            issues.append(
                {"file": str(path.relative_to(root)), "reason": "unclosed_code_fence"}
            )
        targets = re.findall(r"\]\(([^)]+)\)", source)
        if path.parent == root and path.name in {"README.md", "README.en.md"}:
            images = ReadmeImages()
            images.feed(source)
            images.close()
            targets.extend(images.targets)
        for target in targets:
            target = target.strip("<>").split("#")[0]
            if not target or re.match(r"\w+://|mailto:", target):
                continue
            if path.is_relative_to(manual) and target.startswith("/"):
                route = target.split("?")[0].rstrip("/") or "/"
                if (
                    route in workspace_routes
                    or route == "/docs"
                    or route in {f"/docs/{slug}" for slug in chapters}
                ):
                    continue
            resolved = (path.parent / target).resolve()
            if not resolved.is_relative_to(root) or not resolved.exists():
                issues.append({"file": str(path.relative_to(root)), "target": target})
    return issues


def audit_write_guards(root: Path, python: str) -> dict:
    """在无私人环境与存储的真实 FastAPI 应用逐路由验证固定公开模式。"""
    package = [
        p.name for p in (root / "backend/src").iterdir() if (p / "api/app.py").is_file()
    ]
    if len(package) != 1:
        raise ValueError("公开树必须包含唯一 API 核心包")
    script = r"""
import json, re, socket, sys, threading, time
from http.client import HTTPConnection
from importlib import import_module
from pathlib import Path
import uvicorn

sys.path.insert(0, str(Path(sys.argv[1]) / "backend/src"))
create_app = import_module(sys.argv[3] + ".api.app").create_app
Settings = import_module(sys.argv[3] + ".config").Settings
settings = Settings(Path(sys.argv[2]) / "backend", Path(sys.argv[2]) / "storage")
settings.ensure_directories()
app = create_app(settings)
server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
results = []
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    worker = threading.Thread(
        target=server.run, kwargs={"sockets": [listener]}, daemon=True
    )
    worker.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            if not worker.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("隔离 API 未能启动")
            time.sleep(.02)
        for route in app.routes:
            if not getattr(route, "path", "").startswith("/api/"):
                continue
            for method in sorted(route.methods - {"GET", "HEAD", "OPTIONS"}):
                if route.path.startswith("/api/deployments/"):
                    raise RuntimeError("发行包含部署写路由 " + route.path)
                path = re.sub(r"\{[^}]+\}", "unavailable", route.path)
                client = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    client.request(
                        method, path, body="{}",
                        headers={"content-type": "application/json",
                                 "x-quant-reader": "workspace"},
                    )
                    response = client.getresponse()
                    results.append(
                        {"method": method, "path": route.path,
                         "status": response.status}
                    )
                    if response.status != 403:
                        raise RuntimeError((method, route.path, response.status))
                finally:
                    client.close()
    finally:
        server.should_exit = True
        worker.join(timeout=10)
if not results or worker.is_alive():
    raise RuntimeError("未核验写入路由或服务未退出")
print(json.dumps({"status": "passed", "routes": results}))
"""
    with tempfile.TemporaryDirectory(prefix="qrs-public-audit-") as work:
        environment = {
            key: os.environ[key]
            for key in ("PATH", "LANG", "LD_LIBRARY_PATH")
            if key in os.environ
        }
        environment.update(
            QRS_ACCESS_MODE="public_readonly",
            QRS_STORAGE_ROOT=work + "/storage",
        )
        result = subprocess.run(
            [python, "-I", "-B", "-c", script, str(root), work, package[0]],
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode:
            return {"status": "failed", "error": result.stderr[-5000:]}
        return json.loads(result.stdout)


def artifact_files(path):
    """按成员读取 wheel 和源码包；拒绝链接、越界名称与包内运行状态。"""
    if path.name.endswith(".tar.gz"):
        with tarfile.open(path, "r:gz") as archive:
            for member in archive:
                relative = Path(member.name)
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or not (member.isfile() or member.isdir())
                ):
                    raise ValueError("源码包成员越界或含特殊文件")
                if member.isdir():
                    continue
                name = Path(*relative.parts[1:]).as_posix()
                if not (
                    name.startswith(("src/qrs/", "examples/", "release/licenses/"))
                    or name
                    in {
                        "PKG-INFO",
                        "pyproject.toml",
                        "uv.lock",
                        "hatch_build.py",
                        "LICENSE",
                        "THIRD_PARTY_NOTICES.md",
                        ".gitignore",
                    }
                ):
                    raise ValueError(f"源码包包含非发行文件：{name}")
                yield (
                    ("backend/" + name if name.startswith("src/") else name),
                    archive.extractfile(member).read(),
                )
    else:
        with zipfile.ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise ValueError("构建产物压缩格式损坏")
            for name in archive.namelist():
                yield (
                    (
                        "backend/src/" + name
                        if name.startswith("qrs/")
                        else "artifact:" + name
                    ),
                    archive.read(name),
                )


def main() -> None:
    """写出独立审计回执，扫描、许可、来源或真实接口任一失败均返回非零。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--artifact", type=Path, action="append", default=[])
    parser.add_argument("--frontend-dist", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--policy", type=Path, help="由发行者在源码树外提供的逐行禁止模式"
    )
    args = parser.parse_args()
    private_pattern = (
        re.compile("|".join(args.policy.read_text().splitlines()), re.I)
        if args.policy
        else None
    )
    root = args.root.resolve()
    gates = {name: [] for name in (*PATTERNS, "source_rights", "license_notices")}
    for name, data in source_files(root):
        scan_text(name, data, gates, private_pattern)
    for artifact in args.artifact:
        for name, data in artifact_files(artifact):
            scan_text(name, data, gates, private_pattern)
    frontend_files = []
    if args.frontend_dist:
        if not (args.frontend_dist / "index.html").is_file():
            raise ValueError("前端产物缺少 index.html")
        for path in sorted(args.frontend_dist.rglob("*")):
            if path.is_file():
                relative = path.relative_to(args.frontend_dist).as_posix()
                scan_text(
                    "frontend-dist/" + relative,
                    path.read_bytes(),
                    gates,
                    private_pattern,
                )
                frontend_files.append({"path": relative, "sha256": sha256(path)})
    catalog = json.loads(
        (
            root / "backend/src/qrs/factor/library/catalogs/worldquant_alpha101.json"
        ).read_text()
    )
    entries = catalog["entries"]
    expected = {f"worldquant_alpha101_{i:03}" for i in range(1, 102)}
    if (
        {e["factor_id"] for e in entries} != expected
        or len(entries) != 101
        or any(
            "original_formula" in entry
            or not entry["expression"]
            or not entry["canonical_hash"]
            for entry in entries
        )
    ):
        gates["source_rights"].append({"reason": "alpha101_reproduction_contract"})
    review = (
        json.loads((root / "release/rights-review.json").read_text())
        if (root / "release/rights-review.json").is_file()
        else {}
    )
    if review.get("status") != "reviewed_for_this_distribution":
        gates["source_rights"].append({"reason": "missing_source_rights_review"})
    gates["license_notices"] = audit_licenses(root)
    links = audit_links(root)
    api = audit_write_guards(root, args.python)
    status = (
        "passed"
        if not any(gates.values()) and not links and api["status"] == "passed"
        else "failed"
    )
    report = {
        "status": status,
        "gates": gates,
        "links": links,
        "public_readonly": api,
        "artifacts": [
            {"path": item.name, "sha256": sha256(item)} for item in args.artifact
        ],
        "frontend_files": frontend_files,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {**report, "frontend_files": len(frontend_files)},
            ensure_ascii=False,
            indent=2,
        )
    )
    if status != "passed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
