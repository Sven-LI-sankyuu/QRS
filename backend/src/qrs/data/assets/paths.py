"""集中定义多数据源 Dataset 的物理路径规则。"""

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from qrs.config import Settings
from qrs.io import sha256_file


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
        from qrs.data.assets.index import DataIndex

        from .feed_index import feed_version

        return Path(feed_version(DataIndex(settings), dataset_id, revision)["path"])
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
        raise ValueError(f"Dataset 工件 SHA-256 不匹配: {path}")
    return path


@contextmanager
def open_verified_dataset_file(
    root: Path, name: str, digest: str
) -> Iterator[BinaryIO]:
    """用同一个打开的文件校验摘要和读取，拒绝读取时改写。"""
    try:
        handle = dataset_file(root, name).open("rb")
    except FileNotFoundError as exc:
        raise ValueError(f"Dataset 工件缺失: {name}") from exc
    with handle:
        before = os.fstat(handle.fileno())
        if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
            raise ValueError(f"Dataset 工件 SHA-256 不匹配: {name}")
        handle.seek(0)
        yield handle
        after = os.fstat(handle.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ValueError(f"Dataset 工件在读取时变化: {name}")
