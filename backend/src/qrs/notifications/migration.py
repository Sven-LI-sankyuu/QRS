"""显式迁移通知索引；先备份并核对事件、回执及人工确认均保持原文。"""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate_store(path: Path, backup: Path) -> dict:
    """从一版索引补建路由决策，不生成新投递或重发未知消息。"""
    if not path.is_file() or backup.exists():
        raise ValueError("源通知库须存在，备份目标须尚未存在")
    backup.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        if (
            db.execute("PRAGMA user_version").fetchone()[0] != 1
            or db.execute("PRAGMA application_id").fetchone()[0] != 0
        ):
            raise ValueError("迁移只接受一版通知库")
        with closing(sqlite3.connect(backup)) as dest:
            db.backup(dest)
        before = {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in ("events", "deliveries")
        }
        db.executescript("""BEGIN IMMEDIATE;
        CREATE TABLE routing_decisions (
          event_id TEXT PRIMARY KEY REFERENCES events(event_id),
          reason TEXT NOT NULL, recorded_at TEXT NOT NULL);
        INSERT INTO routing_decisions
          SELECT event_id,'migrated_frozen',created_at FROM events;
        CREATE TABLE channel_schedule (
          channel_id TEXT PRIMARY KEY, urgent_streak INTEGER NOT NULL);
        CREATE TABLE content_projections (
          event_id TEXT PRIMARY KEY REFERENCES events(event_id),
          payload_json TEXT NOT NULL, source_sha256 TEXT NOT NULL);
        PRAGMA application_id=1364341554;
        COMMIT;""")
        after = {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in before
        }
        if before != after:
            raise RuntimeError("迁移改变了不可变事实或回执")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("迁移后的通知库完整性检查失败")
    return {
        "schema_version": 2,
        "events": len(before["events"]),
        "deliveries": len(before["deliveries"]),
        "backup": str(backup),
        "backup_sha256": hashlib.sha256(backup.read_bytes()).hexdigest(),
    }
