"""冻结外部插件代码、包内资源与精确依赖条件，并在恢复前逐文件核验。

快照与实验源码共享内容寻址方式，冻结入口独立于当前安装包，移除原包后仍能恢复。
"""

import hashlib
import importlib.metadata as metadata
import importlib.util
import json
import shutil
import tempfile
from pathlib import Path
from platform import python_version

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from qrs.io import file_lock, read_json, sha256_file, write_json
from qrs.plugins import GROUPS, frozen_plugin_manifest, plugin_entries


def _dependencies(distribution, extras=()) -> dict:
    """递归保存当前激活的依赖版本；依赖缺失直接拒绝冻结。"""
    versions, pending, visited = {}, [(distribution, frozenset(extras))], set()
    while pending:
        current, extras = pending.pop()
        identity = (current.metadata["Name"], extras)
        if identity in visited:
            continue
        visited.add(identity)
        for raw in current.requires or []:
            requirement = Requirement(raw)
            if requirement.marker and not any(
                requirement.marker.evaluate({"extra": extra}) for extra in {*extras, ""}
            ):
                continue
            installed = metadata.distribution(requirement.name)
            if installed.version not in requirement.specifier:
                raise ValueError(f"插件依赖版本不满足声明: {requirement.name}")
            versions[requirement.name] = installed.version
            pending.append((installed, frozenset(requirement.extras)))
    return dict(sorted(versions.items()))


def plugin_references(value) -> set[tuple[str, str]]:
    """从完整冻结合同提取已声明的策略和因子身份。"""
    result = set()
    if isinstance(value, dict):
        for key, item in value.items():
            groups = {
                "strategy_id": "qrs.strategy_plugins",
                "engine": "qrs.backtest_engines",
                "factor_id": "qrs.factor_plugins",
                "data_contract": "qrs.mixed_data_contracts",
            }
            if (
                key == "broker"
                and isinstance(item, dict)
                and isinstance(item.get("kind"), str)
            ):
                result.add(("qrs.broker_adapters", item["kind"]))
            if key in groups and isinstance(item, str):
                result.add((groups[key], item))
            result.update(plugin_references(item))
    elif isinstance(value, list):
        for item in value:
            result.update(plugin_references(item))
    return result


def freeze_plugins(
    settings,
    *,
    identities: set[str] | set[tuple[str, str]] | None = None,
    deployment_hook: str | None = None,
    explicit_entries=None,
) -> dict | None:
    """复制所有已显式安装的研究插件，原子发布完整资源和可恢复入口。"""
    from qrs.storage.workspace_sources import combine, records, source_files

    def requested(group, name):
        """按领域和身份选择本次合同用到的入口。"""
        if group == "qrs.deployment_hooks":
            return name == deployment_hook
        return identities is None or name in identities or (group, name) in identities

    def requested_entry(entry):
        """安装包可以一次声明多个跨频合同，按合同身份冻结整个提供者。"""
        if requested(entry.group, entry.name):
            return True
        if entry.group != "qrs.mixed_data_contracts" or not any(
            isinstance(key, str) or key[0] == entry.group for key in identities
        ):
            return False
        from qrs.data.research.mixed import declared_contracts

        return any(
            requested(entry.group, name) for name in declared_contracts(entry.load())
        )

    if explicit_entries is None and frozen_plugin_manifest() is None:
        selected = []
        for group in GROUPS:
            for name, row in records(settings, group).items():
                if not requested(group, name):
                    continue
                plugin = row["plugin"]
                if "spec" in plugin and settings.workspace_root is not None:
                    current = read_json(
                        settings.workspace_root / "qrs-workspace.json"
                    ).get("entries", {})
                    kind = {
                        "qrs.strategy_plugins": "strategy",
                        "qrs.factor_plugins": "factor",
                        "qrs.backtest_engines": "engine",
                        "qrs.broker_adapters": "broker",
                        "qrs.deployment_hooks": "hook",
                        "qrs.mixed_data_contracts": "data_contract",
                    }[group]
                    spec = current.get(kind, {}).get(name)
                    if (
                        spec != plugin["spec"]
                        or source_files(settings.workspace_root, spec)[1]
                        != plugin["workspace_files"]
                    ):
                        raise ValueError(f"登记后源码已变化，请显式刷新：{name}")
                selected.append(row)
        if selected:
            import os

            from qrs.plugins import _discover

            names = {(r["plugin"]["group"], r["plugin"]["name"]) for r in selected}
            installed = _discover(os.environ.get("QRS_PLUGIN_PATHS", ""), "")
            missing = [
                e
                for group in GROUPS
                for n, e in installed[group].items()
                if (group, n) not in names and requested_entry(e)
            ]
            for entry in missing:
                extra = freeze_plugins(settings, explicit_entries=[entry])
                selected.append(
                    {
                        "snapshot": extra["sha256"],
                        "plugin": {"name": entry.name, "group": entry.group},
                    }
                )
            if deployment_hook and not any(
                r["plugin"]["name"] == deployment_hook
                and r["plugin"]["group"] == "qrs.deployment_hooks"
                for r in selected
            ):
                raise ValueError("部署钩子尚未登记")
            return combine(settings, selected)
    entries = sorted(
        explicit_entries
        if explicit_entries is not None
        else (
            entry
            for group in GROUPS
            for entry in plugin_entries(group).values()
            if requested_entry(entry)
        ),
        key=lambda entry: (entry.group, entry.name),
    )
    if deployment_hook and not any(
        e.name == deployment_hook and e.group == "qrs.deployment_hooks" for e in entries
    ):
        raise ValueError(f"部署专属钩子未安装: {deployment_hook}")
    if not entries:
        return None
    root = settings.storage_root / "plugin_snapshots"
    root.mkdir(parents=True, exist_ok=True)
    frozen = frozen_plugin_manifest()
    if frozen is not None:
        content = verify_plugin_snapshot(frozen)
        digest = hashlib.sha256(
            json.dumps(content, sort_keys=True).encode()
        ).hexdigest()
        destination = root / digest
        with file_lock(root / ".publish.lock"):
            if not destination.exists():
                temporary = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
                try:
                    copied = temporary / digest
                    shutil.copytree(frozen.parent, copied)
                    copied.chmod(0o755)
                    copied.rename(destination)
                    destination.chmod(0o555)
                finally:
                    shutil.rmtree(temporary)
            verify_plugin_snapshot(
                destination / "manifest.json", expected_digest=digest
            )
        return {"sha256": digest, "kind": "plugin_snapshot"}
    temporary = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
    try:
        plugins, files, packages = [], {}, set()
        for entry in entries:
            distribution = entry.dist
            if distribution is None:
                raise ValueError("冻结入口不能重新冻结，请使用原实验的插件快照")
            plugins.append(
                {
                    "group": entry.group,
                    "name": entry.name,
                    "entrypoint": entry.value,
                    "distribution": distribution.metadata["Name"],
                    "version": distribution.version,
                    "requirements": list(distribution.requires or []),
                    "dependencies": _dependencies(distribution),
                }
            )
            if entry.group in {
                "qrs.deployment_hooks",
                "qrs.backtest_engines",
                "qrs.broker_adapters",
            }:
                if not callable(entry.load()):
                    raise ValueError("部署钩子必须可接收策略实例")
            elif entry.group == "qrs.mixed_data_contracts":
                from qrs.data.research.mixed import declared_contracts

                plugins[-1]["contracts"] = sorted(declared_contracts(entry.load()))
            else:
                registration = entry.load()()
                definition = (
                    registration.definition
                    if entry.group == "qrs.factor_plugins"
                    else registration[0]
                )
                parameters = (
                    registration.parameter_model
                    if entry.group == "qrs.factor_plugins"
                    else registration[2]
                )
                plugins[-1]["definition"] = definition.model_dump(mode="json")
                plugins[-1]["parameter_schema"] = parameters.model_json_schema()
            metadata_root = (
                canonicalize_name(distribution.metadata["Name"]).replace("-", "_")
                + "-"
                + distribution.version
                + ".dist-info"
            )
            for name in ("METADATA", "WHEEL", "entry_points.txt", "top_level.txt"):
                text = distribution.read_text(name)
                if text is None:
                    continue
                relative = Path("src") / metadata_root / name
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
                files[relative.as_posix()] = sha256_file(target)
            top = entry.value.split(":")[0].split(".")[0]
            if top in packages:
                continue
            packages.add(top)
            spec = importlib.util.find_spec(top)
            if spec is None or spec.origin is None:
                raise ValueError("插件须提供具有明确源码位置的常规 Python 包")
            origin = Path(spec.origin)
            source = origin.parent if spec.submodule_search_locations else origin
            members = sorted(source.rglob("*")) if source.is_dir() else [source]
            for path in members:
                if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                    continue
                if path.is_symlink():
                    raise ValueError("插件快照禁止符号链接")
                if not path.is_file():
                    continue
                relative = Path("src") / (
                    Path(top) / path.relative_to(source)
                    if source.is_dir()
                    else path.name
                )
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                digest = sha256_file(path)
                shutil.copyfile(path, target)
                if sha256_file(target) != digest or sha256_file(path) != digest:
                    raise RuntimeError("冻结期间插件源码发生变化")
                files[relative.as_posix()] = digest
        content = {"schema_version": "1.0", "plugins": plugins, "files": files}
        digest = hashlib.sha256(
            json.dumps(content, sort_keys=True).encode()
        ).hexdigest()
        write_json(temporary / "manifest.json", content)
        destination = root / digest
        with file_lock(root / ".publish.lock"):
            if not destination.exists():
                temporary.rename(destination)
            verify_plugin_snapshot(
                destination / "manifest.json", expected_digest=digest
            )
        for path in destination.rglob("*"):
            path.chmod(0o555 if path.is_dir() else 0o444)
        destination.chmod(0o555)
        return {"sha256": digest, "kind": "plugin_snapshot"}
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)


def verify_plugin_snapshot(
    path: Path, *, expected_digest: str | None = None, verify_dependencies: bool = True
) -> dict:
    """验证清单、全部源码资源和实际依赖环境，未知或篡改内容明确失败。"""
    if (
        path.is_symlink()
        or path.parent.is_symlink()
        or (path.parent / "src").is_symlink()
    ):
        raise ValueError("插件快照禁止符号链接")
    content = read_json(path)
    digest = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    if digest != (expected_digest or path.parent.name):
        raise ValueError("插件清单摘要不一致")
    if content["schema_version"] != "1.0":
        raise ValueError("插件快照版本不支持")
    expected = set(content["files"])
    actual = {
        p.relative_to(path.parent).as_posix()
        for p in (path.parent / "src").rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
    }
    if actual != expected:
        raise ValueError("插件源码文件清单不一致")
    for relative, checksum in content["files"].items():
        item = Path(relative)
        if item.is_absolute() or ".." in item.parts or item.parts[0] != "src":
            raise ValueError("插件源码路径越界")
        source = path.parent / item
        if source.resolve() != source.absolute() or sha256_file(source) != checksum:
            raise ValueError("插件源码或资源摘要不一致")
    if verify_dependencies:
        for plugin in content["plugins"]:
            requires = plugin.get("requires_python", "")
            if python_version() not in SpecifierSet(requires):
                raise ValueError(f"当前 Python 版本不满足冻结声明：{requires}")
            for name, version in plugin["dependencies"].items():
                if metadata.version(name) != version:
                    raise ValueError(f"插件依赖环境不一致: {name}=={version}")
    return content


def plugin_snapshot_reference(experiment: Path) -> dict | None:
    """兼容内部研究与外部引擎的冻结插件指针，旧实验仍保持原文。"""
    for name in ("source_ref.json", "external-plan.json"):
        path = experiment / name
        if path.is_file() and (reference := read_json(path).get("plugins")):
            return reference
    return None


def plugin_source_identity(
    settings, reference: dict | None, group: str, name: str
) -> str | None:
    """沿用插件快照格式提取单入口的源码、资源及依赖身份，不绑定无关入口。"""
    if reference is None:
        return None
    path = (
        settings.storage_root
        / "plugin_snapshots"
        / reference["sha256"]
        / "manifest.json"
    )
    content = verify_plugin_snapshot(
        path, expected_digest=reference["sha256"], verify_dependencies=False
    )
    matches = [
        plugin
        for plugin in content["plugins"]
        if (plugin["group"], plugin["name"]) == (group, name)
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("冻结快照包含重复插件入口")
    plugin = matches[0]
    top = plugin["entrypoint"].split(":")[0].split(".")[0]
    metadata_root = (
        canonicalize_name(plugin["distribution"]).replace("-", "_")
        + "-"
        + plugin["version"]
        + ".dist-info"
    )
    files = {
        relative: checksum
        for relative, checksum in content["files"].items()
        if relative.startswith((f"src/{top}/", f"src/{metadata_root}/"))
        or relative == f"src/{top}.py"
    }
    if not files:
        raise ValueError("冻结插件缺少入口源码")
    return hashlib.sha256(
        json.dumps(
            {"schema_version": "1.0", "plugins": [plugin], "files": files},
            sort_keys=True,
        ).encode()
    ).hexdigest()


def frozen_strategy_descriptor(settings, experiment: Path, strategy_id: str):
    """只读已冻结的定义和参数说明，不导入移除或升级后的插件代码。"""
    reference = plugin_snapshot_reference(experiment)
    if reference is None:
        return None
    path = (
        settings.storage_root
        / "plugin_snapshots"
        / reference["sha256"]
        / "manifest.json"
    )
    content = verify_plugin_snapshot(
        path, expected_digest=reference["sha256"], verify_dependencies=False
    )
    for plugin in content["plugins"]:
        if plugin["group"] == "qrs.strategy_plugins" and plugin["name"] == strategy_id:
            if "definition" in plugin:
                return plugin["definition"], plugin["parameter_schema"]
    return None


def frozen_plugin_environment(settings, experiment: Path) -> dict:
    """恢复环境仅引用该实验的冻结插件，未记录插件的旧实验保持原行为。"""
    plugins = plugin_snapshot_reference(experiment)
    if not plugins:
        return {}
    path = (
        settings.storage_root / "plugin_snapshots" / plugins["sha256"] / "manifest.json"
    )
    verify_plugin_snapshot(path, expected_digest=plugins["sha256"])
    return {"QRS_FROZEN_PLUGIN_SNAPSHOT": str(path.resolve()), "QRS_PLUGIN_PATHS": ""}
