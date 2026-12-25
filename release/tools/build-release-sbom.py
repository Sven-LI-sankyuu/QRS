"""从实际锁文件与本地包元数据生成物料清单，并保留安装产物中的许可全文。

锁中但未安装的可选组件明确标为未随产物分发；不会用项目的 AGPL 替代第三方许可。
"""

import argparse
import hashlib
import importlib.metadata as metadata
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

from ci.licenses import render, verify

ROOT = Path(__file__).resolve().parents[2]
LICENSE_NAME = re.compile(r"license|licence|copyright|notice|copying", re.I)


def digest(path: Path) -> str:
    """按原始字节关联证据，保留原许可及版权声明。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect(
    paths: list[Path], origin: Path, prefix: str, texts: dict[str, bytes]
) -> list[dict]:
    """保留包内路径及原始字节，生成指向汇编的证据记录。"""
    records = []
    for path in sorted(set(paths)):
        if not path.is_file():
            continue
        if not path.resolve().is_relative_to(origin.resolve()):
            raise ValueError(f"许可文件越界 {path}")
        relative = path.relative_to(origin)
        if ".." in relative.parts:
            raise ValueError(f"许可文件越界 {path}")
        data = path.read_bytes()
        if not data or len(data) > 2_000_000:
            raise ValueError(f"许可文件大小异常 {path}")
        data.decode("utf-8")
        filename = (
            "package-metadata.json"
            if relative == Path("package.json")
            else relative.as_posix()
        )
        name = f"{prefix}/{filename}"
        if texts.setdefault(name, data) != data:
            raise ValueError(f"同名许可内容冲突 {name}")
        records.append(
            {
                "path": f"release/licenses/{prefix.split('/')[0]}.txt",
                "source": name,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return records


def python_packages(texts: dict[str, bytes], sites: list[Path]) -> list[dict]:
    """覆盖锁中直接、传递、开发和可选包，证据只来自匹配版本的安装元数据。"""
    lock = tomllib.loads((ROOT / "backend/uv.lock").read_text())
    project = tomllib.loads((ROOT / "backend/pyproject.toml").read_text())["project"]
    direct = {
        re.split(r"[<>=\[; ]", requirement)[0].lower().replace("_", "-")
        for requirement in project["dependencies"]
    }
    distributions = list(metadata.distributions())
    for site in sites:
        distributions.extend(metadata.distributions(path=[str(site.resolve())]))
    installed_versions = {
        (item.metadata["Name"].lower().replace("_", "-"), item.version): item
        for item in distributions
    }
    result = []
    for package in lock["package"]:
        name, version = package["name"], package["version"]
        if name == project["name"]:
            continue
        entry = {
            "ecosystem": "pypi",
            "name": name,
            "version": version,
            "relationship": "direct" if name in direct else "transitive_or_optional",
            "source": package["source"],
            "modified": False,
            "distributed_in_qrs_wheel": False,
            "license_evidence": [],
            "archives": [
                item
                for item in [package.get("sdist"), *package.get("wheels", [])]
                if item
            ],
        }
        try:
            installed = installed_versions[(name.lower().replace("_", "-"), version)]
        except KeyError:
            entry["status"] = "lock_only_not_distributed"
        else:
            if installed.version != version:
                entry["status"] = "different_installed_version_not_distributed"
            else:
                info = installed.metadata
                entry.update(
                    {
                        "status": "installed_metadata_verified_external_dependency",
                        "license": info.get("License-Expression")
                        or info.get("License"),
                        "license_classifiers": [
                            value
                            for value in info.get_all("Classifier", [])
                            if value.startswith("License ::")
                        ],
                        "authors": info.get("Author")
                        or info.get("Author-email")
                        or info.get("Maintainer"),
                        "project_urls": info.get_all("Project-URL", []),
                    }
                )
                files = [
                    installed.locate_file(item)
                    for item in installed.files or []
                    if LICENSE_NAME.search(str(item))
                    and (".dist-info/" in str(item) or str(item).count("/") <= 2)
                ]
                origin = Path(installed.locate_file(""))
                entry["license_evidence"] = collect(
                    files, origin, f"python/{name}-{version}", texts
                )
        result.append(entry)
    return result


def node_packages(texts: dict[str, bytes]) -> list[dict]:
    """盘点完整 pnpm 锁，并收集实际安装包的许可证和 NOTICE。"""
    lock = yaml.safe_load((ROOT / "frontend/pnpm-lock.yaml").read_text())
    result = []
    for identity, package in lock["packages"].items():
        name, version = identity.rsplit("@", 1)
        entry = {
            "ecosystem": "npm",
            "name": name,
            "version": version,
            "source": f"https://www.npmjs.com/package/{name}/v/{version}",
            "integrity": package.get("resolution", {}).get("integrity"),
            "modified": False,
            "license_evidence": [],
            "optional": bool(package.get("optional")),
        }
        candidates = sorted(
            (ROOT / "frontend/node_modules/.pnpm").glob(
                f"{name.replace('/', '+')}@{version}*/node_modules/{name}/package.json"
            )
        )
        if not candidates:
            entry.update(status="lock_only_not_distributed", installed=False)
        else:
            path = candidates[0]
            info = json.loads(path.read_text())
            if info["name"] != name or info["version"] != version:
                raise ValueError(f"前端安装版本与锁不一致: {identity}")
            entry.update(
                {
                    "installed": True,
                    "license": info.get("license"),
                    "authors": info.get("author") or info.get("contributors"),
                    "repository": info.get("repository"),
                    "status": "installed_license_evidence_collected",
                }
            )
            files = [p for p in path.parent.iterdir() if LICENSE_NAME.search(p.name)]
            files += [p for p in path.parent.glob("licenses/*") if p.is_file()]
            prefix = f"node/{name.replace('/', '+')}-{version}"
            entry["license_evidence"] = collect(files, path.parent, prefix, texts)
            if not entry["license_evidence"]:
                # 部分上游只在源码头部附条款，先保留这些原声明。
                embedded = []
                for source in path.parent.glob("*.js"):
                    text = source.read_text(errors="replace")
                    if "Copyright" in text and (
                        "Permission is hereby granted" in text
                        or "Redistribution and use in source" in text
                    ):
                        embedded.append(source)
                entry["license_evidence"] = collect(
                    embedded, path.parent, prefix, texts
                )
            if not entry["license_evidence"]:
                standard = (
                    ROOT / "release/licenses/standard" / f"{info.get('license')}.txt"
                )
                if (
                    standard.is_file()
                    and standard.parent == ROOT / "release/licenses/standard"
                ):
                    entry["license_evidence"] = [
                        {
                            "path": standard.relative_to(ROOT).as_posix(),
                            "sha256": digest(standard),
                        },
                        *collect([path], path.parent, prefix, texts),
                    ]
                    entry["status"] = (
                        "upstream_declares_license_without_notice_standard_text_preserved"
                    )
                else:
                    entry["status"] = "installed_license_text_missing"
        result.append(entry)
    return result


def main() -> None:
    """生成可复核清单；缺失证据单列，最终分发门禁继续据实际构建核验。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "release/sbom.json")
    parser.add_argument("--python-site", type=Path, action="append", default=[])
    args = parser.parse_args()
    texts = {}
    packages = python_packages(texts, args.python_site) + node_packages(texts)
    destination = args.out.parent / "licenses"
    destination.mkdir(parents=True, exist_ok=True)
    standards = ROOT / "release/licenses/standard"
    if (destination / "standard").resolve() != standards:
        shutil.copytree(standards, destination / "standard", dirs_exist_ok=True)
    for name, data in render(texts).items():
        (destination / name).write_bytes(data)
    verify(destination, packages)
    report = {
        "schema_version": "2.0",
        "format": "QRS dependency and license evidence inventory",
        "locks": {
            str(p.relative_to(ROOT)): digest(p)
            for p in [ROOT / "backend/uv.lock", ROOT / "frontend/pnpm-lock.yaml"]
        },
        "packages": packages,
        "missing_installed_license_texts": [
            f"{p['name']}@{p['version']}"
            for p in packages
            if p["status"] == "installed_license_text_missing"
        ],
        "external_runtimes": [
            {"name": name, "distributed": False, "status": "user_supplied_terms_apply"}
            for name in ("IB API", "MetaTrader 5", "Wine", "CUDA", "Mihomo")
        ],
    }
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                "packages": len(packages),
                "missing_license_texts": report["missing_installed_license_texts"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
