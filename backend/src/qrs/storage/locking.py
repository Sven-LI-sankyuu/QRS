"""为共享资源提供进程级独占文件锁。"""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class ResourceBusy(RuntimeError):
    """另一进程正在写入同一资源。"""


@contextmanager
def exclusive_lock(path: Path, *, wait: bool = False) -> Iterator[None]:
    """以文件锁保护共享状态，进程退出时内核自动释放锁。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        flags = fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError:
            raise ResourceBusy("资源已有写入者") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
