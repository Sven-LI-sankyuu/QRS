"""按实际时钟记录处理时间，完整同步后原子发布 JSON。"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utc_now() -> str:
    """返回带时区的实际处理时刻。"""
    return datetime.now(UTC).isoformat()


def atomic_json(path: Path, value: Any) -> None:
    """完整同步独立临时文件并原子提交，支持多目录内各自的单写者。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(
                value, handle, ensure_ascii=False, allow_nan=False, sort_keys=True
            )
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
