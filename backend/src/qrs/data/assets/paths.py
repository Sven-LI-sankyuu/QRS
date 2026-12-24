"""集中定义多数据源 Dataset 的物理路径规则。"""

import hashlib
import os
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import BinaryIO

from qrs.config import Settings
from qrs.io import sha256_file


class DatasetIntegrityError(ValueError):
    """共享分区身份或内容异常，所有依赖该分区的结果均须拒绝。"""


def resolve_dataset(
    settings: Settings, source_id: str, dataset_id: str, revision: str
) -> Path:
    """返回精确 Dataset 路径，缺失时明确失败。"""
    if any(
        Path(item).name != item or item in {"", ".", ".."}
        for item in (source_id, dataset_id, revision)
    ):
        raise ValueError("Dataset source_id、dataset_id、revision 必须为单层标识")
    if source_id == "data_feed":
        from .reference_access import check_dataset_access

        check_dataset_access(settings, source_id, dataset_id, revision)
        path = (
            settings.storage_root / "data_feeds" / dataset_id / "revisions" / revision
        )
        if not path.is_dir():
            raise FileNotFoundError(f"标准源版本目录缺失: {dataset_id}@{revision}")
        return path
    path = (
        settings.data_sources_root
        / source_id
        / "datasets"
        / dataset_id
        / "revisions"
        / revision
    )
    if not path.is_dir():
        raise FileNotFoundError(
            f"Dataset revision 不存在: {source_id}/{dataset_id}/{revision}"
        )
    from .reference_access import check_dataset_access

    check_dataset_access(settings, source_id, dataset_id, revision)
    return path


def dataset_file(root: Path, name: str) -> Path:
    """定位版本内的普通文件，拒绝绝对路径和越界链接。"""
    relative = Path(name)
    path = root / relative
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise ValueError(f"Dataset manifest 含越界文件: {name}")
    if not path.is_file():
        raise FileNotFoundError(f"Dataset 工件缺失: {path}")
    return path


def verified_dataset_file(root: Path, name: str, digest: str) -> Path:
    """按版本清单核对文件内容，以便在读取或清理前拒绝已损坏的输入。"""
    path = dataset_file(root, name)
    if sha256_file(path) != digest:
        raise DatasetIntegrityError(f"Dataset 工件 SHA-256 不匹配: {path}")
    return path


# 只读行情查询与批量登记复用已核对的不可变文件。相同文件的并发请求只校验一次。
_verified: OrderedDict[tuple, None] = OrderedDict()
_locks = tuple(Lock() for _ in range(32))
_cache_lock = Lock()


def _identity(stat):
    """即使等长替换或回拨修改时间，也必须重新核验。"""
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _verify_partition(handle, identity, digest):
    """锁内只共享校验结论，读取仍使用调用方自己的文件描述符。"""
    key = (handle.name, identity, digest)
    with _locks[hash(key) % len(_locks)]:
        with _cache_lock:
            if key in _verified:
                _verified.move_to_end(key)
                return
        if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
            raise DatasetIntegrityError(
                f"Dataset 工件 SHA-256 不匹配: {Path(handle.name).name}"
            )
        if _identity(os.fstat(handle.fileno())) != identity:
            raise DatasetIntegrityError("Dataset 工件在校验时变化")
        with _cache_lock:
            _verified[key] = None
            if len(_verified) > 512:
                _verified.popitem(last=False)


@contextmanager
def open_verified_dataset_file(
    root: Path, name: str, digest: str, *, reuse_digest: bool = False
) -> Iterator[BinaryIO]:
    """用同一个打开的文件校验摘要和读取，拒绝读取时改写。"""
    try:
        handle = dataset_file(root, name).open("rb")
    except FileNotFoundError as exc:
        raise DatasetIntegrityError(f"Dataset 工件缺失: {name}") from exc
    with handle:
        before = _identity(os.fstat(handle.fileno()))
        if reuse_digest:
            _verify_partition(handle, before, digest)
        elif hashlib.file_digest(handle, "sha256").hexdigest() != digest:
            raise DatasetIntegrityError(f"Dataset 工件 SHA-256 不匹配: {name}")
        handle.seek(0)
        yield handle
        if before != _identity(os.fstat(handle.fileno())) or before != _identity(
            os.stat(handle.name)
        ):
            raise DatasetIntegrityError(f"Dataset 工件在读取时变化: {name}")
