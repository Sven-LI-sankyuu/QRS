"""用 SQLite 事务保存不可覆盖的运行配置、连续事件与摘要链。"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter_ns
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from qrs.data.instruments.clock import SystemClock


class StoredTradingEvent(BaseModel):
    """表示追加日志中的一个带摘要链事件。"""

    model_config = ConfigDict(extra="forbid")
    sequence: int = Field(ge=1)
    event_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    recorded_at: datetime
    payload: dict[str, Any]
    previous_digest: str | None
    digest: str = Field(min_length=64, max_length=64)


SQLITE_SCHEMA_VERSION = "sqlite-zlib-json-1.0"
# 分开计数与索引最大值，让 SQLite 直接使用 Count 操作码。两值仍在同一快照。
EVENT_WATERMARK = (
    "SELECT (SELECT COUNT(*) FROM events) AS count, "
    "(SELECT COALESCE(MAX(sequence), 0) FROM events) AS maximum"
)


def _event_digest(values: dict[str, Any]) -> str:
    """计算不包含 digest 字段的规范 JSON 摘要。"""
    content = json.dumps(
        values,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(content.encode()).hexdigest()


def _exclusive_publish(path: Path, value: dict[str, Any]) -> None:
    """完整同步临时文件后以硬链接发布，拒绝覆盖既有事件。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    descriptor, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(
                value, handle, ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            handle.write("\n")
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


class EventJournal:
    """管理一个 Run 的冻结配置、摘要链事件和策略检查点。"""

    def __init__(
        self,
        config: BaseModel,
        run_directory: Path,
        *,
        readonly: bool = False,
        clock=None,
        reuse_rollback: bool = False,
    ) -> None:
        """建立 Run 目录并核对既有冻结配置。"""
        self.clock = clock or SystemClock()
        self.config = config
        self.run_directory = run_directory
        self.events_directory = self.run_directory / "events"
        self.database_path = self.run_directory / "events.sqlite3"
        if self.events_directory.exists():
            raise ValueError("逐事件 JSON 日志需离线转换")
        self.readonly = readonly
        self.reuse_rollback = reuse_rollback
        self.timings = None
        if not readonly:
            self.run_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.run_directory.chmod(0o700)
        self.lock_path = self.run_directory / "journal.lock"
        config_path = self.run_directory / "run.json"
        serialized = config.model_dump(mode="json")
        if config_path.exists():
            previous = json.loads(config_path.read_text(encoding="utf-8"))
            if (
                type(config).model_validate(previous).model_dump(mode="json")
                != serialized
            ):
                raise ValueError("同一 run_id 对应不同冻结配置")
        elif not readonly:
            _exclusive_publish(config_path, serialized)
        else:
            raise FileNotFoundError("只读 Run 缺少冻结配置")
        self._initialized = False
        self._index: dict[str, tuple[int, str]] = {}
        self._latest: dict[str, str] = {}
        self._count = 0
        self._last_digest: str | None = None
        self._directory_stamp: int | None = None
        self._database_stamp: tuple[int, int] | None = None
        self.storage_format = SQLITE_SCHEMA_VERSION
        if readonly and not self.database_path.exists():
            raise FileNotFoundError("只读 Run 缺少事件数据库")
        if not readonly:
            self._initialize_database()

    def _connect(self, *, readonly: bool | None = None) -> sqlite3.Connection:
        """打开带完整持久化设置的短连接。"""
        use_readonly = self.readonly if readonly is None else readonly
        if use_readonly:
            connection = sqlite3.connect(
                f"file:{self.database_path}?mode=ro",
                uri=True,
                timeout=30,
            )
        else:
            connection = sqlite3.connect(self.database_path, timeout=30)
            if (
                self.reuse_rollback
                and connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
            ):
                # 持续写者复用回滚日志文件。仍用完整同步及原有文件锁，
                # 旧库若已有其他日志模式则保持原设置。
                connection.execute("PRAGMA journal_mode=PERSIST").fetchone()
            connection.execute("PRAGMA synchronous=FULL")
        connection.row_factory = sqlite3.Row
        return connection

    def read_batch(
        self,
        after_sequence: int = 0,
        previous_digest: str | None = None,
        limit: int = 500,
    ) -> list[StoredTradingEvent]:
        """短事务读取连续链段，校验锚点后立即释放数据库读取资源。"""
        if after_sequence < 0 or not 1 <= limit <= 10000:
            raise ValueError("事件读取水位或批量无效")
        if (after_sequence == 0) != (previous_digest is None):
            raise ValueError("事件水位与前序摘要必须同时提供")
        with closing(self._connect(readonly=True)) as connection:
            anchor = (
                connection.execute(
                    "SELECT * FROM events WHERE sequence = ?", (after_sequence,)
                ).fetchone()
                if after_sequence
                else None
            )
            rows = connection.execute(
                "SELECT * FROM events WHERE sequence > ? ORDER BY sequence LIMIT ?",
                (after_sequence, limit),
            ).fetchall()
        if after_sequence:
            if anchor is None or self._row_event(anchor).digest != previous_digest:
                raise RuntimeError("观察水位对应的源事件已缺失或改变")
            event = self._row_event(anchor)
            if event.digest != _event_digest(
                event.model_dump(mode="json", exclude={"digest"})
            ):
                raise RuntimeError("观察锚点事件正文摘要不一致")
        events = [self._row_event(row) for row in rows]
        for expected, event in enumerate(events, start=after_sequence + 1):
            if event.sequence != expected or event.previous_digest != previous_digest:
                raise RuntimeError("观察事件链段缺失或断裂")
            if event.digest != _event_digest(
                event.model_dump(mode="json", exclude={"digest"})
            ):
                raise RuntimeError("观察事件正文摘要不一致")
            previous_digest = event.digest
        return events

    def _initialize_database(self) -> None:
        """建立新格式事件表并固定数据库权限和格式版本。"""
        with closing(self._connect(readonly=False)) as connection, connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    previous_digest TEXT,
                    digest TEXT NOT NULL UNIQUE
                );
                CREATE INDEX IF NOT EXISTS events_kind_sequence
                    ON events(kind, sequence DESC);
                """
            )
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO metadata(key, value) VALUES('schema_version', ?)",
                    (SQLITE_SCHEMA_VERSION,),
                )
            elif row["value"] != SQLITE_SCHEMA_VERSION:
                raise RuntimeError("交易事件数据库格式版本不兼容")
        os.chmod(self.database_path, 0o600)

    @staticmethod
    def _encode_payload(payload: dict[str, Any]) -> bytes:
        """将规范 JSON 压缩为数据库正文。"""
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        return zlib.compress(raw, level=6)

    @staticmethod
    def _decode_payload(value: bytes) -> dict[str, Any]:
        """解压并验证数据库事件正文。"""
        try:
            payload = json.loads(zlib.decompress(value))
        except Exception as exc:
            raise RuntimeError("交易事件压缩正文损坏") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("交易事件正文必须是对象")
        return payload

    def _database_signature(self) -> tuple[int, int]:
        """返回数据库当前事件数量和最后序号。"""
        with closing(self._connect(readonly=True)) as connection:
            row = connection.execute(EVENT_WATERMARK).fetchone()
        return int(row["count"]), int(row["maximum"])

    def _initialize_database_head(self) -> None:
        """用数据库约束和链尾快速恢复追加水位，完整审计仍扫描全链。"""
        with closing(self._connect(readonly=True)) as connection:
            connection.execute("BEGIN")
            if not self.readonly:
                check = connection.execute("PRAGMA quick_check").fetchone()[0]
                if check != "ok":
                    raise RuntimeError(f"交易事件数据库完整性检查失败: {check}")
            row = connection.execute(EVENT_WATERMARK).fetchone()
            signature = int(row["count"]), int(row["maximum"])
            if signature[0] != signature[1]:
                raise RuntimeError("交易事件数据库序列存在缺口")
            row = connection.execute(
                "SELECT sequence, event_id, kind, recorded_at, payload, "
                "previous_digest, digest FROM events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            if row is None:
                last_digest = None
            else:
                event = self._row_event(row)
                values = event.model_dump(mode="json", exclude={"digest"})
                if event.digest != _event_digest(values):
                    raise RuntimeError("交易事件链尾摘要校验失败")
                if event.sequence > 1:
                    previous = connection.execute(
                        "SELECT digest FROM events WHERE sequence = ?",
                        (event.sequence - 1,),
                    ).fetchone()
                    if previous is None or event.previous_digest != previous["digest"]:
                        raise RuntimeError("交易事件链尾连接断裂")
                last_digest = event.digest
        self._count, self._last_digest = signature[0], last_digest
        self._database_stamp = signature
        self._initialized = True

    def _row_event(self, row: sqlite3.Row) -> StoredTradingEvent:
        """把数据库行还原为严格事件模型。"""
        return StoredTradingEvent.model_validate(
            {
                "sequence": row["sequence"],
                "event_id": row["event_id"],
                "kind": row["kind"],
                "recorded_at": row["recorded_at"],
                "payload": self._decode_payload(row["payload"]),
                "previous_digest": row["previous_digest"],
                "digest": row["digest"],
            }
        )

    def load_events(self) -> list[StoredTradingEvent]:
        """读取并验证完整连续摘要链。"""
        return list(self.iter_events())

    def iter_events(self) -> Iterator[StoredTradingEvent]:
        """逐条核验事件及前序摘要。"""
        yield from self._iter_database_events()

    def _iter_database_events(self) -> Iterator[StoredTradingEvent]:
        """顺序读取并验证 SQLite 日志的完整摘要链。"""
        self._initialized = False
        index: dict[str, tuple[int, str]] = {}
        latest: dict[str, str] = {}
        previous_digest: str | None = None
        with closing(self._connect(readonly=True)) as connection:
            upper_sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM events"
            ).fetchone()[0]
        after_sequence = 0
        while after_sequence < upper_sequence:
            with closing(self._connect(readonly=True)) as connection:
                rows = connection.execute(
                    "SELECT sequence, event_id, kind, recorded_at, payload, "
                    "previous_digest, digest FROM events WHERE sequence > ? "
                    "AND sequence <= ? ORDER BY sequence LIMIT 100",
                    (after_sequence, upper_sequence),
                ).fetchall()
            if not rows:
                raise RuntimeError("交易事件数据库序列存在缺口")
            for row in rows:
                expected_sequence = after_sequence + 1
                try:
                    event = self._row_event(row)
                except Exception as exc:
                    raise RuntimeError(
                        f"交易事件数据库第 {expected_sequence} 行损坏"
                    ) from exc
                if event.sequence != expected_sequence:
                    raise RuntimeError("交易事件数据库序列存在缺口")
                if event.previous_digest != previous_digest:
                    raise RuntimeError("交易事件摘要链断裂")
                values = event.model_dump(mode="json", exclude={"digest"})
                if event.digest != _event_digest(values):
                    raise RuntimeError("交易事件摘要校验失败")
                if event.event_id in index:
                    raise RuntimeError("交易事件身份重复")
                index[event.event_id] = (event.sequence, event.digest)
                latest[event.kind] = event.event_id
                previous_digest = event.digest
                after_sequence = event.sequence
                yield event
        self._index, self._latest = index, latest
        self._count, self._last_digest = len(index), previous_digest
        self._initialized = True
        self._database_stamp = (self._count, self._count)

    def _refresh(self) -> None:
        """目录改变时重新验证；单写进程的连续追加复用已验证索引。"""
        signature = self._database_signature()
        if not self._initialized:
            self._initialize_database_head()
        elif signature != self._database_stamp:
            if signature[0] < self._count or signature[1] != signature[0]:
                raise RuntimeError("交易事件数据库发生删改或序列断裂")
            previous_digest = self._last_digest
            with self._connect(readonly=True) as connection:
                rows = connection.execute(
                    "SELECT sequence, event_id, kind, recorded_at, payload, "
                    "previous_digest, digest FROM events WHERE sequence > ? "
                    "AND sequence <= ? ORDER BY sequence",
                    (self._count, signature[0]),
                )
                for expected, row in enumerate(rows, start=self._count + 1):
                    event = self._row_event(row)
                    values = event.model_dump(mode="json", exclude={"digest"})
                    if (
                        event.sequence != expected
                        or event.previous_digest != previous_digest
                        or event.digest != _event_digest(values)
                    ):
                        raise RuntimeError("交易事件数据库新增链段损坏")
                    previous_digest = event.digest
            self._count = signature[0]
            self._last_digest = previous_digest
            self._database_stamp = signature
        return

    def append(self, kind, payload, event_id=None) -> StoredTradingEvent:
        """与批量写入共用摘要链事务。"""
        if self.readonly:
            raise RuntimeError("只读事件存储禁止追加")
        return self.append_many([(kind, payload, event_id)])[0]

    def append_many(
        self,
        entries: list[tuple[str, dict[str, Any], str | None]],
        *,
        expected_tail: tuple[int, str | None] | None = None,
    ) -> list[StoredTradingEvent]:
        """在同一 SQLite 事务提交互相依赖的事实，共享同一摘要链。"""
        if not entries:
            return []
        if self.readonly or any(not kind for kind, _, _ in entries):
            raise ValueError("批量事件须写入到可写日志，且类型不能为空")
        started = perf_counter_ns()
        with self.lock_path.open("a", encoding="utf-8") as lock:
            os.chmod(lock.name, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                locked = perf_counter_ns()
                if expected_tail is not None and self.read_batch(
                    *expected_tail, limit=1
                ):
                    raise ValueError("待提交的交接日志已有后续事实")
                elapsed = {}
                result = self._append_database(entries, elapsed)
                if self.timings is not None:
                    self.timings.append(
                        dict(
                            kinds=[k for k, _, _ in entries],
                            returned_at=datetime.now(UTC).isoformat(),
                            lock_ns=locked - started,
                            total_ns=perf_counter_ns() - started,
                            **elapsed,
                        )
                    )
                return result
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _append_database(
        self, entries: list[tuple[str, dict[str, Any], str | None]], elapsed
    ) -> list[StoredTradingEvent]:
        """在磁盘事务前编码，提交后一次更新已核验日志头。"""
        started = perf_counter_ns()
        self._refresh()
        prepared: dict[str, StoredTradingEvent] = {}
        results: list[StoredTradingEvent] = []
        rows = []
        previous_digest = self._last_digest
        for kind, payload, event_id in entries:
            identity = event_id or uuid4().hex
            candidate = prepared.get(identity) or self._database_event(identity)
            if candidate is not None:
                if candidate.kind != kind or candidate.payload != payload:
                    raise ValueError("相同交易事件身份对应不同内容")
                results.append(candidate)
                continue
            normalized = StoredTradingEvent(
                sequence=self._count + len(prepared) + 1,
                event_id=identity,
                kind=kind,
                recorded_at=self.clock.now(),
                payload=payload,
                previous_digest=previous_digest,
                digest="0" * 64,
            )
            digest = _event_digest(
                normalized.model_dump(mode="json", exclude={"digest"})
            )
            event = normalized.model_copy(update={"digest": digest})
            rows.append(
                (
                    event.sequence,
                    event.event_id,
                    event.kind,
                    event.recorded_at.isoformat(),
                    self._encode_payload(event.payload),
                    event.previous_digest,
                    event.digest,
                )
            )
            prepared[identity] = event
            results.append(event)
            previous_digest = digest
        if not rows:
            return results
        encoded = perf_counter_ns()
        elapsed["prepare_ns"] = encoded - started
        with closing(self._connect(readonly=False)) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                maximum = connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) FROM events"
                ).fetchone()[0]
                if int(maximum) != self._count:
                    raise RuntimeError("交易事件数据库在追加期间发生并发变化")
                connection.executemany(
                    "INSERT INTO events(sequence, event_id, kind, recorded_at, "
                    "payload, "
                    "previous_digest, digest) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                written = perf_counter_ns()
            elapsed.update(
                write_ns=written - encoded, sync_ns=perf_counter_ns() - written
            )
        for event in prepared.values():
            self._index[event.event_id] = (event.sequence, event.digest)
            self._latest[event.kind] = event.event_id
            self._count, self._last_digest = event.sequence, event.digest
        self._database_stamp = (self._count, self._count)
        return results

    def latest_event(self, kind: str) -> StoredTradingEvent | None:
        """返回指定类型最后一个已验证事件，同时保留恢复所需的序号。"""
        self._refresh()
        with self._connect(readonly=True) as connection:
            row = connection.execute(
                "SELECT sequence, event_id, kind, recorded_at, payload, "
                "previous_digest, digest FROM events WHERE kind = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (kind,),
            ).fetchone()
        if row is None:
            return None
        event = self._row_event(row)
        if event.digest != _event_digest(
            event.model_dump(mode="json", exclude={"digest"})
        ):
            raise RuntimeError("最新交易事件摘要校验失败")
        return event

    def latest_payload(self, kind: str) -> dict[str, Any] | None:
        """返回指定类型最后一个已经验证的事件内容。"""
        event = self.latest_event(kind)
        return event.payload if event else None

    def event(self, event_id: str) -> StoredTradingEvent | None:
        """按稳定身份返回已经验证的事件。"""
        self._refresh()
        return self._database_event(event_id)

    def _database_event(self, event_id: str) -> StoredTradingEvent | None:
        """按索引读取一条事实，不重复扫描调用方已核验的事件数量。"""
        with closing(self._connect(readonly=True)) as connection:
            row = connection.execute(
                "SELECT sequence, event_id, kind, recorded_at, payload, "
                "previous_digest, digest FROM events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        if row is None:
            return None
        event = self._row_event(row)
        if (
            event.event_id != event_id
            or _event_digest(event.model_dump(mode="json", exclude={"digest"}))
            != event.digest
        ):
            raise RuntimeError("已索引交易事件的正文被修改")
        return event

    def iter_kind_events(
        self,
        kinds: set[str],
        *,
        after_sequence: int = 0,
        through_sequence: int | None = None,
    ) -> Iterator[StoredTradingEvent]:
        """分批读取开始时已提交的指定类型，交还事件前释放读锁。"""
        if not kinds:
            return
        with closing(self._connect(readonly=True)) as connection:
            available_sequence = int(
                connection.execute(
                    "SELECT COALESCE(MAX(sequence), 0) FROM events"
                ).fetchone()[0]
            )
        upper_sequence = (
            available_sequence if through_sequence is None else through_sequence
        )
        if upper_sequence > available_sequence:
            raise ValueError("指定的事件水位尚未提交")
        placeholders = ",".join("?" for _ in kinds)
        query = (
            "SELECT sequence, event_id, kind, recorded_at, payload, previous_digest, "
            f"digest FROM events WHERE sequence > ? AND sequence <= ? "
            f"AND kind IN ({placeholders}) ORDER BY sequence LIMIT 100"
        )
        while after_sequence < upper_sequence:
            with closing(self._connect(readonly=True)) as connection:
                rows = connection.execute(
                    query, (after_sequence, upper_sequence, *sorted(kinds))
                ).fetchall()
            if not rows:
                break
            for row in rows:
                event = self._row_event(row)
                if event.digest != _event_digest(
                    event.model_dump(mode="json", exclude={"digest"})
                ):
                    raise RuntimeError("索引读取的交易事件摘要校验失败")
                yield event
            after_sequence = rows[-1]["sequence"]
