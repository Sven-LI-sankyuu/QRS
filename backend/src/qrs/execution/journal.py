"""账户单写日志。一次提交包含决策状态、回报消费水位、原始事实与可外发的确定指令。"""

import fcntl
import hashlib
import json
import os
import stat
import struct
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path
from time import monotonic_ns

from pydantic import BaseModel
from pydantic_core import to_json


def encode(value):
    """跨进程和持久格式均保留小数原值和带时区时间。"""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value.isoformat()
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    raise TypeError(f"不支持的账户事实类型 {type(value)}")


def as_bytes(value):
    """生成确定的 UTF-8 表示，禁止特殊浮点数。"""
    return json.dumps(
        value,
        default=encode,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()


# 账户和本地撮合各自拥有顺序日志。读水位只在整批数据已同步后更新。
PAGE = 4096
EXTENT = 4 << 20
HEADER = struct.Struct(">8sQQ32s")
MAGIC = b"QRSLOG01"


def cursor_path(path: Path) -> Path:
    """观察水位与主日志同目录，单独更新，禁止跨工作区共享。"""
    return path.with_suffix(path.suffix + ".cursor")


def write_at(fd, data, offset):
    """短写不能继续使用内存中的授权视图。"""
    if os.pwrite(fd, data, offset) != len(data):
        raise OSError("交易日志短写")


def read_at(fd, length, offset):
    """禁止用缺失的字节补齐记录或水位。"""
    chunk = os.pread(fd, length, offset)
    if len(chunk) != length:
        raise ValueError(f"账户日志断裂 {offset}")
    return chunk


class Journal:
    """独占顺序写入，按已持久提交的位置只读。内存实例仅供回测。"""

    def __init__(self, path: Path | None = None, *, create=False, readonly=False):
        """新建和重连互斥。预留连续空间后同步目录和原始文件。"""
        self.fd = None
        self.cursor = None
        self.readonly = readonly
        self.digest = bytes(32)
        self.sequence = 0
        self.loaded = False
        self.failed = False
        self.offset = 0
        self.recovered = 0
        self.committed_ns = None
        if not path:
            if readonly:
                raise ValueError("观察必须指定已登记的账户库")
            self.loaded = True
            return
        if create and readonly:
            raise ValueError("观察方无建库权限")
        flags = os.O_RDONLY if readonly else os.O_RDWR
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        self.fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(self.fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size % PAGE
            ):
                raise ValueError("账户日志要求独立常规文件")
            if not readonly:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.cursor = os.open(cursor_path(path), flags | os.O_NOFOLLOW, 0o600)
            header = os.fstat(self.cursor)
            if (
                not stat.S_ISREG(header.st_mode)
                or header.st_nlink != 1
                or not create
                and header.st_size != HEADER.size + 32
            ):
                raise ValueError("观察水位需要独立常规文件")
            self.size = info.st_size
            if create:
                self._reserve(PAGE)
                self._publish()
                os.fsync(self.fd)
                os.fsync(self.cursor)
                fd = os.open(path.parent, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                self.loaded = True
        except BaseException:
            self.close()
            raise

    def _reserve(self, end):
        """按需预留空间，空间不足立即拒绝提交。"""
        if self.size < end:
            new_size = (end + EXTENT - 1) // EXTENT * EXTENT
            os.posix_fallocate(self.fd, self.size, new_size - self.size)
            self.size = new_size

    def _publish(self):
        """同步完成后发布只读边界。被强杀时有效但尚未发布的尾记录仅由写端先复核。"""
        head = HEADER.pack(MAGIC, self.sequence, self.offset, self.digest)
        write_at(self.cursor, head + hashlib.sha256(head).digest(), 0)

    def _limit(self):
        """固定一次观察的边界。水位无效时暴露错误。"""
        info = read_at(self.cursor, HEADER.size + 32, 0)
        h = info[: HEADER.size]
        flag, seq, end, digest = HEADER.unpack(h)
        if (
            hashlib.sha256(h).digest() != info[HEADER.size :]
            or flag != MAGIC
            or end % PAGE
            or bool(end) != bool(seq)
            or not 0 <= end <= os.fstat(self.fd).st_size
        ):
            raise ValueError("账户日志水位错误")
        return seq, end, digest

    def read(self) -> Iterable[dict]:
        """按整个提交批次核对链与边界。写端额外扫描水位后的原件，完整尾批仍须查原票。"""
        if self.loaded or self.sequence:
            raise RuntimeError("账户日志已初始化")
        yield from self._batches()

    def follow(self) -> Iterable[dict]:
        """常驻只读者从上次核实的摘要继续。中断、损坏或倒退须重新打开原件。"""
        if not self.readonly or not self.loaded:
            raise RuntimeError("增量读取要求上次完成核对的只读账本")
        self.loaded = False
        yield from self._batches()

    def _batches(self):
        """每次只验证开始读取时已经发布的完整批次。"""
        seq, end, digest = self._limit()
        if end < self.offset or seq < self.sequence:
            raise ValueError("账户日志水位倒退")
        bound = end if self.readonly else self.size
        start = self.offset
        block = b""

        def part(offset, length):
            """只读方合并相邻读取，最多预读到本次水位。写端继续逐段检查未发布尾部。"""
            nonlocal start, block
            if not self.readonly:
                return read_at(self.fd, length, offset)
            if offset + length > start + len(block):
                start = offset
                # 只读预取与写端磁盘预留分开。大块连续解码会拖慢同进程的其他查询。
                size = min(end - start, max(DEFAULT_BUFFER_SIZE, length))
                block = read_at(self.fd, size, start)
            index = offset - start
            return block[index : index + length]

        while self.offset < bound:
            if self.offset == end and (self.sequence, self.digest) != (seq, digest):
                raise ValueError("账户日志水位与已读原件不符")
            raw = part(self.offset, HEADER.size)
            if raw == bytes(HEADER.size) and self.offset >= end:
                if read_at(self.fd, bound - self.offset, self.offset).strip(b"\0"):
                    raise ValueError("账户日志尾部存在残缺批次")
                break
            flag, n, length, stamp = HEADER.unpack(raw)
            head = self.offset + HEADER.size
            if (
                flag != MAGIC
                or n != self.sequence + 1
                or not length
                or head + length > bound
            ):
                raise ValueError(f"账户日志断裂 {self.offset}")
            body = part(head, length)
            if hashlib.sha256(self.digest + body).digest() != stamp:
                raise ValueError(f"账户日志摘要断裂 {n}")
            self.digest = stamp
            self.sequence = n
            self.offset = (head + length + PAGE - 1) // PAGE * PAGE
            if (self.offset > end) != (n > seq):
                raise ValueError("原件越过已提交边界")
            yield json.loads(body)
        if (
            not self.sequence
            or self.offset < end
            or (self.offset == end and (seq, digest) != (self.sequence, self.digest))
        ):
            raise ValueError("账户日志缺少接管或提交依据")
        if self.offset > end:
            self.recovered = self.sequence - seq
            os.fdatasync(self.fd)
            self._publish()
            os.fsync(self.cursor)
        self.loaded = True

    def commit(self, events, at):
        """提交失败后整个内存视图作废，须由持久事实恢复。"""
        if not self.loaded or self.failed or self.readonly:
            raise RuntimeError("账本不可写")
        if not events:
            return
        self.failed = True
        body = to_json(
            dict(
                at=at,
                recorded=datetime.now(UTC),
                commit_ns=monotonic_ns(),
                previous_committed_ns=self.committed_ns,
                events=events,
            )
        )
        if b"NaN" in body or b"Infinity" in body:
            # 原件可以包含同名字符串。非有限数字必须在落盘前失败。
            from pydantic_core import from_json

            from_json(body, allow_inf_nan=False)
        digest = hashlib.sha256(self.digest + body).digest()
        seq = self.sequence + 1
        if self.fd is not None:
            frame = HEADER.pack(MAGIC, seq, len(body), digest) + body
            extent = (len(frame) + PAGE - 1) // PAGE * PAGE
            self._reserve(self.offset + extent)
            write_at(self.fd, frame.ljust(extent, b"\x00"), self.offset)
            os.fdatasync(self.fd)
            self.offset += extent
        self.sequence = seq
        self.digest = digest
        if self.fd is not None:
            self._publish()
            # 下一批携带此次提交返回的证据。进程中断造成的缺失保持未知。
            self.committed_ns = monotonic_ns()
        self.failed = False

    def close(self):
        """释放原件与独占发送端持有的描述符。"""
        self.loaded = False
        try:
            if self.cursor is not None:
                try:
                    if not self.readonly and not self.failed:
                        os.fsync(self.cursor)
                finally:
                    os.close(self.cursor)
                    self.cursor = None
        finally:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
