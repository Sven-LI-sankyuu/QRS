"""只读统计各存储支柱的逻辑字节、实际分配空间和硬链接复用。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

DIRECTORIES = (
    "data_sources",
    "data_feeds",
    "data_jobs",
    "experiments",
    "source_snapshots",
    "broker_trading",
)


def directory_storage(root: Path) -> dict[str, Any]:
    """逐目录统计，不跟随符号链接；全域物理空间按设备及 inode 去重。"""
    directories: list[dict[str, Any]] = []
    global_inodes: set[tuple[int, int]] = set()
    unique_bytes = 0
    for name in DIRECTORIES:
        base = root / name
        summary: dict[str, Any] = {
            "name": name,
            "logical_bytes": 0,
            "physical_bytes": 0,
            "file_count": 0,
            "symlink_count": 0,
        }
        inodes: set[tuple[int, int]] = set()
        pending = [base] if base.exists() else []
        while pending:
            directory = pending.pop()
            if directory.is_symlink():
                raise ValueError(f"空间统计禁止跟随目录符号链接: {directory}")
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        summary["symlink_count"] += 1
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        stat = entry.stat(follow_symlinks=False)
                        identity = (stat.st_dev, stat.st_ino)
                        summary["file_count"] += 1
                        summary["logical_bytes"] += stat.st_size
                        if identity not in inodes:
                            summary["physical_bytes"] += stat.st_blocks * 512
                            inodes.add(identity)
                        if identity not in global_inodes:
                            unique_bytes += stat.st_blocks * 512
                            global_inodes.add(identity)
        directories.append(summary)
    return {
        "directories": directories,
        "logical_bytes": sum(item["logical_bytes"] for item in directories),
        "unique_physical_bytes": unique_bytes,
        "file_count": sum(item["file_count"] for item in directories),
        "symlinks_followed": False,
    }
