"""登记 MetaEditor 原生编译产物、编译记录及实际使用的 MQL5 源文件。"""

import os
import re
import secrets
import shutil
import struct
import subprocess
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
        content = actual.read_bytes()
        encoding = (
            "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "latin-1"
        )
        if re.search(
            r"^\s*#\s*(?:resource|import)\b", content.decode(encoding), re.MULTILINE
        ):
            raise ValueError(
                "该程序需要额外资源或外部库，当前构建证据只覆盖源码和头文件"
            )
        inputs[relative] = actual
        if kind == "compiling":
            roots.append(relative)
    if len(roots) != 1 or roots[0].name != program + ".mq5":
        raise ValueError("编译回执的主程序与登记不符")
    return roots[0], inputs


def _windows(path):
    """返回传给 MetaEditor 的绝对 Windows 路径。"""
    return str(PureWindowsPath(path if os.name == "nt" else "Z:" + path.as_posix()))


def _tool_identity(path):
    """从可执行文件的固定版本资源取得实际版本，并记录整份文件摘要。"""
    data = path.read_bytes()
    marker = bytes.fromhex("bd04effe00000100")
    if data[:2] != b"MZ" or data.count(marker) != 1:
        raise ValueError("工具链缺少唯一的 Windows 固定版本资源")
    high, low = struct.unpack_from("<II", data, data.index(marker) + len(marker))
    return {
        "version": [high >> 16, high & 65535, low >> 16, low & 65535],
        "sha256": sha256_file(path),
    }


def register_build(settings, registration, installation):
    """在空目录运行指定 MetaEditor，只登记本次调用生成的文件。"""
    record = Mt5Registration.model_validate(read_json(registration))
    installation = installation.resolve(strict=True)
    source = registration.resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        terminal = work / "MQL5"
        experts = terminal / "Experts"
        experts.mkdir(parents=True)
        main = experts / (record.program + ".mq5")
        shutil.copyfile(source / main.name, main)
        for directory, dest in (
            (installation / "MQL5/Include", terminal / "Include"),
            (source, experts),
        ):
            for header in directory.rglob("*.mqh"):
                if header.is_symlink() or header.resolve() != header:
                    raise ValueError("编译输入含有链接")
                target = dest / header.relative_to(directory)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(header, target)
        header = experts / "QrsBuild.mqh"
        if any(p.name.casefold() == "qrsbuild.mqh" for p in experts.iterdir()):
            raise ValueError("构建标识只能由受控编译生成")
        header.write_text(
            f'#define QRS_BUILD_ID "{secrets.token_hex(32)}"\n', encoding="ascii"
        )
        editor = work / "MetaEditor64.exe"
        shutil.copyfile(installation / editor.name, editor)
        tools = {
            "compiler": _tool_identity(editor),
            "terminal": _tool_identity(installation / "terminal64.exe"),
        }
        log = work / "compile.log"
        prefix = [] if os.name == "nt" else ["wine"]
        run = subprocess.run(
            [
                *prefix,
                str(editor),
                "/portable",
                "/compile:" + _windows(main),
                "/inc:" + _windows(terminal),
                "/log:" + _windows(log),
            ],
            cwd=work,
            timeout=180,
            capture_output=True,
        )
        # MetaEditor 部分版本成功时返回 1，须同时取得本次成功回执和产物。
        if (
            run.returncode not in (0, 1)
            or not log.exists()
            or not main.with_suffix(".ex5").is_file()
        ):
            raise ValueError(
                f"MetaEditor 未生成成功回执和产物，退出码 {run.returncode}"
            )
        raw = log.read_bytes()
        document = raw.decode(
            "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        )
        names = re.findall(
            r" : information: (?:compiling|including) ([^\r\n]+)", document
        )
        if any(
            not PureWindowsPath(name).is_relative_to(_windows(terminal))
            for name in names
        ):
            raise ValueError("编译器读取了冻结目录以外的源文件")
        log.write_text(
            document.replace(_windows(terminal), r"C:\MQL5"), encoding="utf-8"
        )
        return _publish_build(settings, record, registration, terminal, log, tools)


def _publish_build(settings, record, registration, terminal, compiler_log, toolchain):
    """将隔离编译取得的源码、工具链身份及产物一同发布。"""
    from qrs.plugins import plugin_entries
    from qrs.strategy.definition.registry import STRATEGIES

    terminal_build = toolchain["terminal"]["version"][-1]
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
            {
                "schema": 2,
                "toolchain": toolchain,
                "terminal_build": terminal_build,
                "files": hashes,
            },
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
                if read_json(directory / "build/manifest.json") != read_json(
                    stage / "build/manifest.json"
                ):
                    raise ValueError("已有模型摘要关联了不同编译证据")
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
    if proof.get("schema") != 2:
        raise ValueError("新发布需要受控编译证据，请重新编译")
    for name in ("compiler", "terminal"):
        tool = proof["toolchain"][name]
        if len(tool["version"]) != 4 or not re.fullmatch(
            "[0-9a-f]{64}", tool["sha256"]
        ):
            raise ValueError("工具链身份不完整")
    if proof["terminal_build"] != proof["toolchain"]["terminal"]["version"][-1]:
        raise ValueError("终端版本不符")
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
    main, inputs = compiler_inputs(
        directory / "build/compiler.log", directory / "build/MQL5", record.program
    )
    expected = required | {f"build/MQL5/{path.as_posix()}" for path in inputs}
    if (
        set(files) != expected
        or files[main.name] != files[f"build/MQL5/{main.as_posix()}"]
    ):
        raise ValueError("编译回执与归档的实际输入不符")
    return files


def producer_build_id(directory, digest):
    """只认实际编译包含的构建标识。测试器历史构建仍按原回执核验。"""
    name = "build/MQL5/Experts/QrsBuild.mqh"
    if name not in verify_build(directory, digest):
        raise ValueError("原生目标程序必须包含受控构建标识")
    match = re.fullmatch(
        r'#define QRS_BUILD_ID "([0-9a-f]{64})"',
        (directory / name).read_text(encoding="ascii").strip(),
    )
    if not match:
        raise ValueError("无效的原生构建标识")
    return match[1]
