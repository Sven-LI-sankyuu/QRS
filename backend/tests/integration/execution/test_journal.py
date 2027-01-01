"""通过可控写入故障、并发读写和强杀核对发布边界与恢复。"""

import os
from contextlib import closing
from datetime import UTC, datetime

import pytest

from qrs.execution import journal
from qrs.execution.journal import HEADER, PAGE, Journal


def submit(store, i):
    """写入可独立复核的序列。"""
    store.commit([("sample", {"key": i})], datetime.now(UTC))


def read(path, readonly=True):
    """只在全部记录都被核实后返回。"""
    db = Journal(path, readonly=readonly)
    try:
        return [b["events"][0][1]["key"] for b in db.read()]
    finally:
        db.close()


def test_writer_only_and_slow_reader(tmp_path):
    """观察方只使用开始读取时的水位。持有未完成的迭代器也不阻塞写入。"""
    path = tmp_path / "account.db"
    db = Journal(path, create=True)
    submit(db, 1)
    submit(db, 2)
    with pytest.raises(BlockingIOError):
        Journal(path)
    first = Journal(path, readonly=True)
    cursor = first.read()
    assert next(cursor)["events"][0][1]["key"] == 1
    for i in range(3, 10):
        submit(db, i)
    assert [b["events"][0][1]["key"] for b in cursor] == [2]
    assert [b["events"][0][1]["key"] for b in first.follow()] == list(range(3, 10))
    assert list(first.follow()) == []
    with pytest.raises(RuntimeError, match="只读"):
        list(db.follow())
    with pytest.raises(RuntimeError):
        submit(first, 10)
    first.close()
    db.close()
    assert read(path, False) == list(range(1, 10))


def test_incremental_regression(tmp_path):
    """已提交水位倒退时拒绝沿用旧视图。"""
    path = tmp_path / "account.journal"
    writer = Journal(path, create=True)
    submit(writer, 1)
    watermark = journal.cursor_path(path)
    previous = watermark.read_bytes()
    submit(writer, 2)
    writer.close()
    reader = Journal(path, readonly=True)
    try:
        assert len(list(reader.read())) == 2
        watermark.write_bytes(previous)
        with pytest.raises(ValueError, match="倒退"):
            list(reader.follow())
        with pytest.raises(RuntimeError):
            list(reader.follow())
    finally:
        reader.close()


@pytest.mark.parametrize("failure", ["short", "sync", "publish"])
def test_unsynced_data_not_published(tmp_path, monkeypatch, failure):
    """先中断数据、同步或发布。未通过全部边界不能返回成功。"""
    path = tmp_path / "account.db"
    db = Journal(path, create=True)
    submit(db, 1)
    original = os.pwrite

    def broken(fd, data, off):
        """模拟部分写入和同步后水位更新失败。"""
        if failure == "short":
            return original(fd, data[: HEADER.size + 7], off)
        if failure == "publish" and off == 0:
            raise OSError("publish")
        return original(fd, data, off)

    def sync(fd):
        """模拟磁盘无法同步。"""
        raise OSError("sync")

    with monkeypatch.context() as patch:
        patch.setattr(os, "pwrite", broken)
        if failure == "sync":
            patch.setattr(os, "fdatasync", sync)
        with pytest.raises(OSError):
            submit(db, 2)
    assert db.failed and read(path) == [1]
    with pytest.raises(RuntimeError):
        submit(db, 3)
    db.close()
    if failure == "short":
        with pytest.raises(ValueError):
            read(path, False)
    else:
        assert read(path, False) == [1, 2] and read(path) == [1, 2]


@pytest.mark.parametrize(
    "location", [None, 0, PAGE, PAGE + HEADER.size, PAGE * 2, PAGE * 4]
)
def test_corrupt_frame(tmp_path, location):
    """水位、头部、原文、中间批次或未发布尾部任一损坏即停止接管。"""
    path = tmp_path / "account.db"
    db = Journal(path, create=True)
    for i in range(3):
        submit(db, i)
    db.close()
    artifact = path if location is not None else journal.cursor_path(path)
    with artifact.open("r+b") as stream:
        stream.seek(location or 0)
        stream.write(b"?")
    with pytest.raises(ValueError):
        read(path, False)


def test_capacity_and_restart(tmp_path, monkeypatch):
    """跨过数次预留边界和多页单批，重启后仍可连续提交。"""
    monkeypatch.setattr(journal, "EXTENT", PAGE * 3)
    path = tmp_path / "account.db"
    values = ["x" * n for n in (1, 3999, 4123, 12587, 1)]
    db = Journal(path, create=True)
    for value in values:
        submit(db, value)
    db.close()
    assert read(path) == values
    db = Journal(path)
    assert len(list(db.read())) == len(values)
    submit(db, "done")
    db.close()
    assert read(path) == values + ["done"]


def test_reader_ranges(tmp_path, monkeypatch):
    """跨块和超大批次仍须逐条核验。只读范围以本次开始时的已提交水位为限。"""
    monkeypatch.setattr(journal, "DEFAULT_BUFFER_SIZE", PAGE * 4)
    path = tmp_path / "account.db"
    values = [0, 1, 2, "x" * (PAGE * 2), "y" * (PAGE * 6), *range(25)]
    with closing(Journal(path, create=True)) as writer:
        for value in values:
            submit(writer, value)
        limit = writer.offset
        with closing(Journal(path, readonly=True)) as reader:
            reads = []
            pread = os.pread

            def counted(fd, length, offset):
                """记录本次观察读取的字节区间，排除水位和写端操作。"""
                if fd == reader.fd:
                    reads.append((offset, offset + length))
                return pread(fd, length, offset)

            monkeypatch.setattr(os, "pread", counted)
            records = iter(reader.read())
            assert next(records)["events"][0][1]["key"] == 0
            submit(writer, "later")
            assert [b["events"][0][1]["key"] for b in records] == values[1:]
            assert reads and max(end for _, end in reads) <= limit
            assert len(reads) < len(values)
            reads.clear()
            assert [b["events"][0][1]["key"] for b in reader.follow()] == ["later"]
            assert min(start for start, _ in reads) == limit
            assert max(end for _, end in reads) <= writer.offset
    assert read(path, False) == values + ["later"]


@pytest.mark.parametrize("failure", ["short", "body"])
def test_reader_chunk_integrity(tmp_path, monkeypatch, failure):
    """未读全的块和块中间的错账均须中止观察，禁止继续沿用损坏视图。"""
    monkeypatch.setattr(journal, "DEFAULT_BUFFER_SIZE", 3 * PAGE)
    path = tmp_path / "account.db"
    with closing(Journal(path, create=True)) as writer:
        for i in range(8):
            submit(writer, i)
    with closing(Journal(path, readonly=True)) as reader:
        pread = os.pread

        def broken(fd, length, offset):
            """仅在测试读者的第五批正文内截断或翻转一个字节。"""
            raw = pread(fd, length, offset)
            index = 4 * PAGE + HEADER.size - offset
            if fd == reader.fd and 0 <= index < length:
                if failure == "short":
                    return raw[:index]
                return raw[:index] + b"?" + raw[index + 1 :]
            return raw

        monkeypatch.setattr(os, "pread", broken)
        with pytest.raises(ValueError, match="断裂"):
            list(reader.read())
        with pytest.raises(RuntimeError):
            list(reader.follow())
