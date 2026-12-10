"""登记 MetaEditor 原生编译产物、编译记录及实际使用的 MQL5 源文件。"""

import re
import shutil
import tempfile
from pathlib import Path, PureWindowsPath

from qrs.io import file_lock, read_json, sha256_file, write_json
from qrs.strategy.definition.mt5 import Mt5Registration, mt5_registrations


def compiler_inputs(log, terminal, program):
    """从成功的编译回执定位主程序和每个已包含文件，只接受终端 MQL5 目录。"""
    raw = log.read_bytes()
    document = raw.decode(
        "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    )
    if not re.search(r"^Result: 0 errors, \d+ warnings?,", document, re.MULTILINE):
        raise ValueError("缺少成功的 MetaEditor 编译回执")
    inputs = {}
    roots = []
    for kind, name in re.findall(
        r" : information: (compiling|including) ([^\r\n]+)", document
    ):
        parts = PureWindowsPath(name).parts
        indices = [i for i, part in enumerate(parts) if part.casefold() == "mql5"]
        if len(indices) != 1:
            raise ValueError("编译输入不属于唯一 MQL5 根目录")
        relative = Path(*parts[indices[0] + 1 :])
        if (
            not relative.parts
            or ".." in relative.parts
            or relative.suffix.lower() not in {".mq5", ".mqh"}
        ):
            raise ValueError("编译回执中的源文件路径无效")
        actual = terminal / relative
        if actual.resolve() != actual or not actual.is_file():
            raise ValueError("实际编译源文件缺失或含链接")
        inputs[relative] = actual
        if kind == "compiling":
            roots.append(relative)
    if len(roots) != 1 or roots[0].name != program + ".mq5":
        raise ValueError("编译回执的主程序与登记不符")
    return roots[0], inputs


def register_build(settings, registration, terminal, compiler_log, terminal_build):
    """完整归档后才发布策略目录，同一模型摘要只接受相同的编译证据。"""
    from qrs.plugins import plugin_entries
    from qrs.strategy.definition.registry import STRATEGIES

    record = Mt5Registration.model_validate(read_json(registration))
    strategy = record.definition.strategy_id
    terminal = terminal.resolve(strict=True)
    if (
        terminal_build < 1
        or strategy in STRATEGIES
        or strategy in plugin_entries("qrs.strategy_plugins")
    ):
        raise ValueError("终端版本无效或策略身份已被占用")
    main, inputs = compiler_inputs(compiler_log, terminal, record.program)
    source = registration.parent / main.name
    binary = inputs[main].with_suffix(".ex5")
    if (
        source.is_symlink()
        or binary.is_symlink()
        or not binary.stat().st_size
        or sha256_file(source) != sha256_file(inputs[main])
    ):
        raise ValueError("工作区源码与编译输入不符或缺少可执行文件")
    digest = sha256_file(binary)
    root = settings.storage_root / "native_models"
    root.mkdir(parents=True, exist_ok=True)
    directory = root / digest
    catalog = settings.storage_root / "mt5_strategies.json"
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp) / "model"
        stage.mkdir()
        files = {
            Path(main.name): source,
            Path(binary.name): binary,
            Path("registration.json"): registration,
            Path("build/compiler.log"): compiler_log,
        }
        files.update({Path("build/MQL5") / path: f for path, f in inputs.items()})
        hashes = {}
        for relative, original in files.items():
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, target)
            hashes[relative.as_posix()] = sha256_file(target)
        if (
            hashes[binary.name] != digest
            or hashes[main.name] != hashes[(Path("build/MQL5") / main).as_posix()]
        ):
            raise ValueError("复制期间模型或源码改变")
        write_json(
            stage / "build/manifest.json",
            {"terminal_build": terminal_build, "files": hashes},
        )
        with file_lock(catalog.with_suffix(".lock")):
            rows = mt5_registrations(settings)
            if strategy in rows and rows[strategy] != record:
                raise ValueError("已有原生策略身份的参数或定义不同")
            candidate = Path(tmp) / "catalog.json"
            rows[strategy] = record
            write_json(
                candidate,
                {"strategies": [r.model_dump(mode="json") for r in rows.values()]},
            )
            mt5_registrations(settings, path=candidate)
            if directory.exists():
                for relative in (main.name, binary.name, "registration.json"):
                    if sha256_file(directory / relative) != hashes[relative]:
                        raise ValueError("已有模型摘要关联了不同来源")
                if (directory / "build").exists():
                    if read_json(directory / "build/manifest.json") != read_json(
                        stage / "build/manifest.json"
                    ):
                        raise ValueError("已有模型编译记录冲突")
                else:
                    (stage / "build").rename(directory / "build")
            else:
                stage.rename(directory)
            verify_build(directory, digest)
            write_json(catalog, read_json(candidate))
    return {
        "strategy_id": strategy,
        "model_sha256": digest,
        "terminal_build": terminal_build,
        "source_files": len(inputs),
    }


def verify_build(directory, digest):
    """核对整份编译输入和产物，阻断缺件、符号链接及伪造的文件列表。"""
    directory = directory.resolve(strict=True)
    proof = read_json(directory / "build/manifest.json")
    record = Mt5Registration.model_validate(read_json(directory / "registration.json"))
    files = proof["files"]
    required = {
        record.program + ".mq5",
        record.program + ".ex5",
        "registration.json",
        "build/compiler.log",
    }
    if (
        not required <= files.keys()
        or files[record.program + ".ex5"] != digest
        or proof["terminal_build"] < 1
    ):
        raise ValueError("原生编译清单缺少必需工件")
    for name, expected in files.items():
        path = directory / name
        if (
            Path(name).is_absolute()
            or ".." in Path(name).parts
            or path.resolve() != path
            or sha256_file(path) != expected
        ):
            raise ValueError("原生编译工件与摘要不符")
    return files
