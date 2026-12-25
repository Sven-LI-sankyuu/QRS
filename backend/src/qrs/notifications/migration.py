"""显式迁移通知索引；先备份并核对事件、回执及人工确认均保持原文。"""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate_store(path: Path, backup: Path) -> dict:
    """离线升级已排空的二版发件箱，不生成新投递或重发未知消息。"""
    if not path.is_file() or backup.exists():
        raise ValueError("源通知库须存在，备份目标须尚未存在")
    backup.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        if (
            db.execute("PRAGMA user_version").fetchone()[0] != 1
            or db.execute("PRAGMA application_id").fetchone()[0] != 1364341554
        ):
            raise ValueError("迁移只接受二版通知库")
        db.execute("BEGIN IMMEDIATE")
        if db.execute(
            "SELECT 1 FROM deliveries WHERE state IN ('pending','sending')"
        ).fetchone():
            raise ValueError("旧队列须先按原目标排空或明确取消")
        backup.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(backup)) as dest:
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as src:
                src.backup(dest)
            if dest.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("备份完整性检查失败")
        before = {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in ("events", "deliveries")
        }
        for statement in (
            "ALTER TABLE deliveries ADD COLUMN target_digest TEXT",
            "ALTER TABLE deliveries ADD COLUMN priority INTEGER",
            "ALTER TABLE deliveries ADD COLUMN incident TEXT",
            "ALTER TABLE channel_schedule ADD COLUMN account_streak "
            "INTEGER NOT NULL DEFAULT 0",
            "CREATE INDEX queued_channel ON "
            "deliveries(channel_id,state,priority,next_attempt_at)",
            "CREATE INDEX queued_incident ON deliveries(channel_id,incident,state)",
            "PRAGMA application_id=1364341555",
        ):
            db.execute(statement)
        after = {
            table: [
                row[:-3] if table == "deliveries" else row
                for row in db.execute(f"SELECT * FROM {table} ORDER BY 1")
            ]
            for table in before
        }
        if before != after:
            raise RuntimeError("迁移改变了不可变事实或回执")
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("迁移后的通知库完整性检查失败")
        db.commit()
    return {
        "schema_version": 3,
        "events": len(before["events"]),
        "deliveries": len(before["deliveries"]),
        "backup": str(backup),
        "backup_sha256": hashlib.sha256(backup.read_bytes()).hexdigest(),
    }
