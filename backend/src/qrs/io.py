"""提供工件读写、内容哈希和代码身份等通用基础能力。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

type FileIdentity = tuple[int, int, int, int, int]


def file_identity(path: Path) -> FileIdentity:
    """识别原子替换和原地改写，供数据层及查询层复用已核验工件。"""
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@contextmanager
def file_lock(path: Path, *, shared: bool = False) -> Iterator[None]:
    """持有可由内核随进程退出释放的非阻塞文件锁。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def write_json(path: Path, value: object) -> None:
    """用进程独立临时文件原子替换 JSON，避免并行研究争用同名暂存文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        prefix=f".{path.name}-", suffix=".tmp", dir=path.parent
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(
                json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
            )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def publish_json(path: Path, value: object) -> None:
    """同步完整 JSON 后用硬链接原子发布，已有事实绝不覆盖。"""
    content = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def ensure_private_directory(directory: Path) -> None:
    """建立仅当前用户可访问的事实或操作记录目录。"""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)


def write_private_bytes(path: Path, raw: bytes) -> None:
    """同步私有文件和目录后原子替换，保持文件权限为仅当前用户读写。"""
    ensure_private_directory(path.parent)
    descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def write_private_json(path: Path, value: object) -> None:
    """以稳定 JSON 字节保存仅当前用户可读写的可更新操作记录。"""
    write_private_bytes(
        path, json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    )


def read_json(path: Path) -> dict[str, Any]:
    """读取 JSON 对象，顶层类型异常时失败。"""
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError(f"JSON 顶层必须是对象: {path}")
    return value


def write_yaml(path: Path, value: object) -> None:
    """以 UTF-8 和原子替换方式写人类可读 YAML。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    temporary.replace(path)


def read_yaml(path: Path) -> dict[str, Any]:
    """读取 YAML 对象，拒绝空文件和非对象顶层。"""
    return _parse_yaml(path, path.read_text(encoding="utf-8"))


def _parse_yaml(path: Path, text: str) -> dict[str, Any]:
    """统一校验普通读取和缓存读取的配置结构。"""
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    value = yaml.load(text, Loader=loader)
    if not isinstance(value, dict):
        raise TypeError(f"YAML 顶层必须是对象: {path}")
    return value


_yaml_version = lru_cache(maxsize=128)(_parse_yaml)


def read_yaml_cached(path: Path) -> dict[str, Any]:
    """轻量配置按原文复用解析结果，避免同一时钟刻度内等长改写命中旧值。"""
    identity = file_identity(path)
    text = path.read_text(encoding="utf-8")
    if file_identity(path) != identity:
        raise ValueError(f"配置在读取期间发生变化: {path}")
    return deepcopy(_yaml_version(path, text))


def sha256_file(path: Path) -> str:
    """流式计算文件 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def detect_code_revision(backend_root: Path, *, workspace: bool = False) -> str:
    """优先使用干净 Git 提交，否则对源代码和锁文件计算诚实的内容身份。"""
    if workspace:
        return f"source-sha256:{source_digest(backend_root)}"
    project_root = backend_root.parent
    try:
        # 存储目录中的冻结副本必须使用自身内容身份，不能继承外围仓库的提交。
        if not (project_root / ".git").exists():
            raise OSError("当前源码根目录不是 Git 工作树根目录")
        revision = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=project_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=project_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if revision and not dirty:
            return f"git:{revision}"
    except (OSError, subprocess.CalledProcessError):
        pass

    return f"source-sha256:{source_digest(backend_root)}"


def source_files(backend_root: Path) -> list[Path]:
    """列出源码、资源、项目声明与依赖锁，排除解释器产生的缓存。"""
    required = [backend_root / name for name in ("pyproject.toml", "uv.lock")]
    if not all(path.is_file() for path in required):
        raise FileNotFoundError("源码身份缺少 pyproject.toml 或 uv.lock")
    package = Path(__file__).resolve().parent
    installed = backend_root.resolve() == package / "_distribution"
    source_root = package if installed else backend_root / "src"
    members = [
        path
        for path in source_root.rglob("*")
        if "__pycache__" not in path.parts
        and "_distribution" not in path.relative_to(source_root).parts
    ]
    if any(path.is_symlink() for path in members + required):
        raise ValueError("冻结源码禁止符号链接")
    files = [
        path
        for path in members
        if path.is_file() and path.suffix not in {".pyc", ".pyo"}
    ]
    if not files:
        raise RuntimeError("源码身份缺少 src 文件")
    return sorted(
        files + required,
        key=lambda path: source_relative_path(path, backend_root).as_posix(),
    )


def source_relative_path(path: Path, backend_root: Path) -> Path:
    """把 wheel 内的唯一源码副本映射为既有冻结目录，保持摘要算法一致。"""
    if path.is_relative_to(backend_root):
        return path.relative_to(backend_root)
    package = Path(__file__).resolve().parent
    if backend_root.resolve() != package / "_distribution" or not path.is_relative_to(
        package
    ):
        raise ValueError("源码文件超出运行代码边界")
    return Path("src/qrs") / path.relative_to(package)


def source_digest(backend_root: Path) -> str:
    """以相对路径、长度和文件内容摘要标识现行源码及依赖。"""
    digest = hashlib.sha256(b"qrs-source-v2\0")
    for path in source_files(backend_root):
        name = source_relative_path(path, backend_root).as_posix().encode("utf-8")
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(path.stat().st_size.to_bytes(8, "big"))
        digest.update(bytes.fromhex(sha256_file(path)))
    return digest.hexdigest()
