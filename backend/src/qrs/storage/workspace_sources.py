"""把显式声明的工作区源码与依赖发布为现有插件快照，并按领域保存版本指针。"""

import ast
import hashlib
import importlib.metadata as metadata
import json
import re
import shutil
import sys
import tempfile
import tomllib
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from platform import python_version

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from qrs.io import file_identity, file_lock, read_json, sha256_file, write_json

DOMAINS = {
    "strategy": ("strategies", "qrs.strategy_plugins"),
    "factor": ("factors", "qrs.factor_plugins"),
    "data_contract": ("data_contracts", "qrs.mixed_data_contracts"),
    "engine": ("backtest_engines", "qrs.backtest_engines"),
    "broker": ("broker_adapters", "qrs.broker_adapters"),
    "hook": ("deployments", "qrs.deployment_hooks"),
    "report": ("report_extensions", "qrs.report_extensions"),
}


def snapshot_root(settings):
    """沿用既有插件快照仓，注册与实验引用同一对象。"""
    return settings.storage_root / "plugin_snapshots"


def publish(settings, stage, plugins, files):
    """先写完整快照，再以内容摘要原子发布；已有对象也必须重新核对。"""
    from qrs.storage.plugin_snapshots import verify_plugin_snapshot

    data = {"schema_version": "1.0", "plugins": plugins, "files": files}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    write_json(stage / "manifest.json", data)
    root = snapshot_root(settings)
    with file_lock(root / ".publish.lock"):
        dest = root / digest
        if not dest.exists():
            stage.rename(dest)
            for item in dest.rglob("*"):
                item.chmod(0o555 if item.is_dir() else 0o444)
            dest.chmod(0o555)
        verify_plugin_snapshot(dest / "manifest.json", expected_digest=digest)
    return {"sha256": digest, "kind": "plugin_snapshot"}


def source_files(root, spec):
    """只接受相对源码、显式资源与依赖声明，拒绝链接和工作区私有状态。"""
    if set(spec) - {"source", "factory", "files"}:
        raise ValueError("工作区入口包含未知字段")
    source = Path(spec["source"])
    names = {}
    for raw in [str(source), *spec.get("files", []), "pyproject.toml", "uv.lock"]:
        rel = Path(raw)
        path = root / rel
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or not rel.parts
            or path.resolve() != path
            or not path.exists()
        ):
            raise ValueError(f"源码或资源缺失、含链接或路径越界：{rel}")
        members = sorted(path.rglob("*")) if path.is_dir() else [path]
        for f in members:
            r = f.relative_to(root)
            if "__pycache__" in r.parts or f.suffix == ".pyc":
                continue
            if (
                f.is_symlink()
                or any(
                    part.startswith(".")
                    or part in {"storage", "secrets", "credentials"}
                    for part in r.parts
                )
                or f.name in {"id_rsa", "id_ed25519", "credentials.json"}
                or f.suffix.lower()
                in {".env", ".pem", ".key", ".sqlite", ".db", ".p12"}
            ):
                raise ValueError(f"禁止冻结私有状态、秘密或链接：{r}")
            if f.is_file():
                names[r.as_posix()] = sha256_file(f)
    entry = source / "__init__.py" if (root / source).is_dir() else source
    if (
        entry.as_posix() not in names
        or entry.suffix != ".py"
        or not all(v.isidentifier() for v in entry.with_suffix("").parts)
    ):
        raise ValueError("源码入口须为有效的 Python 模块或常规包")
    return entry, names


def local_snapshot(settings, group, name, spec):
    """复制可信登记入口，在快照上校验登记合同和依赖，随后保存只读描述。"""
    from qrs.contracts import validate_parameter_descriptions
    from qrs.storage.plugin_snapshots import _dependencies

    root = settings.workspace_root
    entry, names = source_files(root, spec)
    package = (
        "qrs_ws_"
        + hashlib.sha256(json.dumps(names, sort_keys=True).encode()).hexdigest()[:24]
    )
    factory = spec.get("factory", "register")
    if not factory.isidentifier():
        raise ValueError("入口方法名无效")
    module = entry.parent if entry.name == "__init__.py" else entry.with_suffix("")
    target = f"{package}.{'.'.join(module.parts)}:{factory}"
    dependencies = {}
    project = tomllib.loads((root / "pyproject.toml").read_text())["project"]
    requirements = project.get("dependencies", [])
    requires_python = project.get("requires-python", "")
    if python_version() not in SpecifierSet(requires_python):
        raise ValueError(f"当前 Python 版本不满足工作区声明：{requires_python}")
    lock = tomllib.loads((root / "uv.lock").read_text())
    locked = {(canonicalize_name(p["name"]), p["version"]) for p in lock["package"]}
    platform = _dependencies(metadata.distribution("qrs-sven"))
    for text in requirements:
        req = Requirement(text)
        if req.marker and not req.marker.evaluate():
            continue
        dist = metadata.distribution(req.name)
        if (
            dist.version not in req.specifier
            or (canonicalize_name(req.name), dist.version) not in locked
        ):
            raise ValueError(f"工作区依赖未满足：{req}")
        dependencies[req.name] = dist.version
        dependencies.update(_dependencies(dist, req.extras))
    if any((canonicalize_name(n), v) not in locked for n, v in dependencies.items()):
        raise ValueError("工作区锁文件缺少实际使用的依赖版本")
    distributions = {canonicalize_name(n) for n in (*dependencies, *platform)}
    allowed = {"qrs", *sys.stdlib_module_names}
    for namespace, providers in metadata.packages_distributions().items():
        if any(canonicalize_name(n) in distributions for n in providers):
            allowed.add(namespace)
    store = snapshot_root(settings)
    store.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store) as tmp:
        stage = Path(tmp) / "stage"
        src = stage / "src"
        files = {}
        for relative, digest in names.items():
            to = src / package / relative
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / relative, to)
            if sha256_file(to) != digest:
                raise ValueError("登记期间源码发生变化")
            if to.suffix == ".py":
                for node in ast.walk(ast.parse(to.read_bytes())):
                    imports = []
                    if isinstance(node, ast.Import):
                        imports = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom) and not node.level:
                        imports = [node.module]
                    if any(mod.split(".")[0] not in allowed for mod in imports):
                        raise ValueError(f"未声明的模块依赖：{imports}")
                    if isinstance(node, ast.ImportFrom) and node.level:
                        base = to.parent
                        for _ in range(node.level - 1):
                            base = base.parent
                        if not base.is_relative_to(src / package):
                            raise ValueError("相对导入越出工作区快照")
                        local = base.joinpath(*(node.module or "").split("."))
                        if not node.module:
                            for alias in node.names:
                                dep = local.relative_to(src / package) / alias.name
                                if (
                                    str(dep) + ".py" not in names
                                    and (dep / "__init__.py").as_posix() not in names
                                    and (
                                        (root / (str(dep) + ".py")).exists()
                                        or (root / dep).is_dir()
                                        or (dep.parent / "__init__.py").as_posix()
                                        not in names
                                    )
                                ):
                                    raise ValueError(
                                        f"本地依赖未加入 files：{alias.name}"
                                    )
                        if node.module and not any(
                            v in names
                            for v in (
                                (local.relative_to(src / package).as_posix() + ".py"),
                                (
                                    local.relative_to(src / package) / "__init__.py"
                                ).as_posix(),
                            )
                        ):
                            raise ValueError(f"本地依赖未加入 files：{node.module}")
            files[to.relative_to(stage).as_posix()] = digest
        plugin = {
            "group": group,
            "name": name,
            "entrypoint": target,
            "distribution": "qrs-workspace",
            "version": "1",
            "dependencies": dependencies,
            "requirements": requirements,
            "requires_python": requires_python,
            "workspace_files": names,
            "spec": spec,
        }
        sys.path.insert(0, str(src))
        try:
            loaded = metadata.EntryPoint(name=name, value=target, group=group).load()
            if group in {
                "qrs.deployment_hooks",
                "qrs.report_extensions",
                "qrs.backtest_engines",
                "qrs.broker_adapters",
            }:
                if not callable(loaded):
                    raise ValueError("登记的运行入口必须可调用")
            elif group == "qrs.mixed_data_contracts":
                from qrs.data.research.mixed import declared_contracts

                if set(declared_contracts(loaded)) != {name}:
                    raise ValueError("工作区数据合同须按登记名独立冻结")
            else:
                result = loaded()
                definition, params = (
                    (result.definition, result.parameter_model)
                    if group == "qrs.factor_plugins"
                    else (result[0], result[2])
                )
                identity = (
                    definition.factor_id
                    if group == "qrs.factor_plugins"
                    else definition.strategy_id
                )
                if (
                    group == "qrs.factor_plugins"
                    and result.validate_dependencies is not None
                ):
                    result.validate_dependencies()
                if identity != name:
                    raise ValueError("声明身份与实现返回的登记身份不一致")
                validate_parameter_descriptions(params)
                plugin.update(
                    definition=definition.model_dump(mode="json"),
                    parameter_schema=params.model_json_schema(),
                )
        finally:
            sys.path.remove(str(src))
            for key in list(sys.modules):
                if key == package or key.startswith(package + "."):
                    sys.modules.pop(key)
        for cache in src.rglob("__pycache__"):
            shutil.rmtree(cache)
        return publish(settings, stage, [plugin], files)


@lru_cache(maxsize=128)
def _registration_pointer(path, identity):
    """同一指针只解析一次，缓存内容不直接交给调用者修改。"""
    row = read_json(path)
    if not re.fullmatch("[0-9a-f]{64}", row["snapshot"]):
        raise ValueError("登记记录的快照摘要无效")
    if file_identity(path) != identity:
        raise ValueError("登记指针在读取期间发生变化")
    return row


@lru_cache(maxsize=128)
def _registration_version(pointer, identity, path, manifest_identity, group):
    """按指针及清单身份复用原有摘要核验，任一原件改动立即重新验证。"""
    row = _registration_pointer(pointer, identity)
    manifest = read_json(path)
    actual = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    plugin = row["plugin"]
    if (
        row["snapshot"] != actual
        or plugin not in manifest["plugins"]
        or (plugin["name"], plugin["group"]) != (pointer.parent.name, group)
        or file_identity(pointer) != identity
        or file_identity(path) != manifest_identity
    ):
        raise ValueError("登记描述与冻结快照不一致")
    return row


def _registered_rows(settings, group, names=None):
    """逐项核验指针及清单，内部消费者只读取缓存值。"""
    domain = next(d for d, g in DOMAINS.values() if g == group)
    directory = settings.storage_root / domain / "registrations"
    for pointer in directory.glob("*/current.json"):
        if names is not None and pointer.parent.name not in names:
            continue
        identity = file_identity(pointer)
        row = _registration_pointer(pointer, identity)
        digest = row["snapshot"]
        path = snapshot_root(settings) / digest / "manifest.json"
        yield (
            pointer.parent.name,
            _registration_version(pointer, identity, path, file_identity(path), group),
        )


def registration_versions(settings, group):
    """版本身份复用完整核验，无需复制参数 Schema 等未消费的描述。"""
    return tuple(
        sorted(
            (name, row["snapshot"]) for name, row in _registered_rows(settings, group)
        )
    )


def records(settings, group, *, names=None):
    """按领域读取已发布指针，返回独立副本，不装载用户模块。"""
    return {
        name: deepcopy(row) for name, row in _registered_rows(settings, group, names)
    }


def combine(settings, rows):
    """实验或发布仅带入实际使用的已登记入口，复用现有冻结执行格式。"""
    from qrs.storage.plugin_snapshots import verify_plugin_snapshot

    root = snapshot_root(settings)
    if len(rows) == 1:
        digest = rows[0]["snapshot"]
        verify_plugin_snapshot(root / digest / "manifest.json")
        return {"sha256": digest, "kind": "plugin_snapshot"}
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "stage"
        files = {}
        plugins = []
        for row in rows:
            parent = root / row["snapshot"]
            m = verify_plugin_snapshot(parent / "manifest.json")
            plugins.extend(m["plugins"])
            for rel, digest in m["files"].items():
                if rel in files and files[rel] != digest:
                    raise ValueError("冻结插件声明了冲突的模块或资源")
                dest = stage / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(parent / rel, dest)
                files[rel] = digest
        return publish(
            settings,
            stage,
            sorted(plugins, key=lambda p: (p["group"], p["name"])),
            files,
        )
