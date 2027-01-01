"""为共享资源提供进程级独占文件锁。"""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class ResourceBusy(RuntimeError):
    """另一进程正在写入同一资源。"""


def locked(path: Path) -> bool:
    """只探测已有独占锁，不建文件。返回后状态可变，实际写入仍须另取独占锁。"""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return False
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def require_isolation(root: Path, paths: Iterator[Path] | list[Path]) -> None:
    """在回放创建首个文件前检查实际解析路径及任何已存在的链接。"""
    root = root.resolve(strict=True)
    for path in paths:
        actual = path.resolve()
        if (
            not actual.is_relative_to(root)
            or actual != path.absolute()
            or (path.is_file() and path.stat().st_nlink != 1)
        ):
            raise ValueError(f"回放写入路径未隔离：{path}")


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
