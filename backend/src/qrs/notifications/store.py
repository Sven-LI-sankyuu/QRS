"""用两张 SQLite 表保存不可变事件、投递租约和人工处理事实。

新库沿用回滚日志以适应共享存储，既有库只在维护窗口显式迁移。空闲查询不取写锁，
实际变更使用独立连接与有界锁等待；网络发送继续位于数据库事务之外。
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .contracts import NotificationEvent, SendResult, timestamp

SCHEMA = """CREATE TABLE IF NOT EXISTS events (
 event_id TEXT PRIMARY KEY, deployment_id TEXT, environment TEXT NOT NULL,
 category TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL,
 dedupe_key TEXT NOT NULL, payload_json TEXT NOT NULL,
 created_at TEXT NOT NULL, expires_at TEXT);
CREATE TABLE IF NOT EXISTS deliveries (
 delivery_id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(event_id),
 channel_id TEXT NOT NULL, dedupe_key TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','sending','sent','failed','unknown')),
 attempt_count INTEGER NOT NULL DEFAULT 0, lease_until TEXT, next_attempt_at TEXT,
 last_error TEXT, external_message_id TEXT, ack_by TEXT, ack_at TEXT,
 updated_at TEXT NOT NULL, UNIQUE(channel_id,dedupe_key));
CREATE INDEX IF NOT EXISTS due_deliveries ON deliveries(state,next_attempt_at);
CREATE INDEX IF NOT EXISTS deployment_events ON events(deployment_id,created_at);
CREATE INDEX IF NOT EXISTS recent_deliveries ON deliveries(updated_at DESC,delivery_id);
CREATE INDEX IF NOT EXISTS channel_attempts ON deliveries(channel_id,updated_at);
PRAGMA user_version=1;"""


def event_from_row(row: dict[str, Any]) -> NotificationEvent:
    """从SQL投影恢复完整事件，详情链接与载荷同样保持冻结。"""
    fields = NotificationEvent.model_fields.keys() - {
        "payload",
        "details_url",
        "alert_tier",
    }
    return NotificationEvent.model_validate(
        {**{key: row[key] for key in fields}, **json.loads(row["payload_json"])}
    )


class NotificationStore:
    """每次事务持有独立连接，领取和发送结果使用租约版本核验。"""

    def __init__(self, path: Path, *, initialize: bool = True) -> None:
        """仅写入口建库，查询入口不会创建空数据库。"""
        self.path = path
        if initialize:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.touch(mode=0o600, exist_ok=True)
            with closing(self.connect()) as connection:
                if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                    connection.executescript(SCHEMA)

    def connect(self, readonly: bool = False) -> sqlite3.Connection:
        """启用外键并限制锁等待，避免通知写入阻塞上游循环。"""
        connection = sqlite3.connect(
            f"file:{self.path}?mode={'ro' if readonly else 'rw'}",
            uri=True,
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def emit_event(self, event: NotificationEvent, channels: list[str]) -> list[str]:
        """一次事务保存事件与全部目标，冲突时整体回滚。"""
        body = event.model_dump(
            mode="json", include={"payload", "details_url", "alert_tier"}
        )
        payload = json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False)
        values = (
            event.event_id,
            event.deployment_id,
            event.environment,
            event.category,
            event.severity,
            event.title,
            event.dedupe_key,
            payload,
            timestamp(event.created_at),
            timestamp(event.expires_at) if event.expires_at else None,
        )
        with closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute(
                "SELECT * FROM events WHERE event_id=?", (event.event_id,)
            ).fetchone()
            if old is not None and event_from_row(dict(old)) != event:
                raise ValueError("已冻结事件身份对应不同内容")
            connection.execute(
                "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?,?,?)", values
            )
            identities = []
            for channel in dict.fromkeys(channels):
                identity = hashlib.sha256(
                    (channel + "\0" + event.dedupe_key).encode()
                ).hexdigest()[:40]
                previous = connection.execute(
                    "SELECT event_id FROM deliveries WHERE channel_id=? AND "
                    "dedupe_key=?",
                    (channel, event.dedupe_key),
                ).fetchone()
                if previous is not None and previous[0] != event.event_id:
                    raise ValueError("渠道去重键已属于另一不可变事件")
                connection.execute(
                    "INSERT OR IGNORE INTO deliveries "
                    "(delivery_id,event_id,channel_id,dedupe_key,state,"
                    "next_attempt_at,updated_at) "
                    "VALUES (?,?,?,?, 'pending',?,?)",
                    (
                        identity,
                        event.event_id,
                        channel,
                        event.dedupe_key,
                        timestamp(),
                        timestamp(),
                    ),
                )
                identities.append(identity)
            connection.commit()
            return identities

    def claim_due(
        self,
        channel: str,
        interval: float,
        *,
        now: datetime | None = None,
        lease_seconds: float = 30,
    ) -> dict[str, Any] | None:
        """过期租约转为未知，单渠道在同一事务内领取且遵守发送间隔。"""
        now = now or datetime.now(UTC)
        at = timestamp(now)
        with closing(self.connect(readonly=True)) as connection:
            due = connection.execute(
                "SELECT 1 FROM deliveries WHERE "
                "(state='sending' AND lease_until<=?) OR "
                "(state='pending' AND ((channel_id=? AND next_attempt_at<=?) OR "
                "event_id IN (SELECT event_id FROM events WHERE expires_at<=?))) "
                "LIMIT 1",
                (at, channel, at, at),
            ).fetchone()
            if due is None:
                return None
        with closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE deliveries SET "
                "state='unknown',lease_until=NULL,last_error=?,updated_at=? "
                "WHERE state='sending' AND lease_until<=?",
                (json.dumps({"code": "lease_expired", "auto_retry": False}), at, at),
            )
            connection.execute(
                "UPDATE deliveries SET "
                "state='failed',last_error=?,updated_at=? WHERE "
                "state='pending' AND event_id IN (SELECT event_id FROM events "
                "WHERE expires_at<=?)",
                (json.dumps({"code": "expired"}), at, at),
            )
            active = connection.execute(
                "SELECT 1 FROM deliveries WHERE channel_id=? AND "
                "(state='sending' OR (attempt_count>0 AND updated_at>?)) "
                "LIMIT 1",
                (channel, timestamp(now - timedelta(seconds=interval))),
            ).fetchone()
            if active:
                connection.commit()
                return None
            row = connection.execute(
                "SELECT * FROM deliveries WHERE channel_id=? AND "
                "state='pending' AND next_attempt_at<=? ORDER BY "
                "next_attempt_at,delivery_id LIMIT 1",
                (channel, at),
            ).fetchone()
            if row is not None:
                lease = timestamp(now + timedelta(seconds=lease_seconds))
                connection.execute(
                    "UPDATE deliveries SET "
                    "state='sending',attempt_count=attempt_count+1,"
                    "lease_until=?,updated_at=? "
                    "WHERE delivery_id=?",
                    (lease, at, row["delivery_id"]),
                )
                row = connection.execute(
                    "SELECT d.*,e.* "
                    "FROM deliveries d JOIN events e USING(event_id) WHERE "
                    "delivery_id=?",
                    (row["delivery_id"],),
                ).fetchone()
            connection.commit()
            return dict(row) if row is not None else None

    def finish(
        self,
        claimed: dict[str, Any],
        result: SendResult,
        *,
        now: datetime | None = None,
    ) -> None:
        """只接受当前租约持有者的结果，未知状态永不进入自动重试。"""
        now = now or datetime.now(UTC)
        retry = result.state == "retryable_error" and claimed["attempt_count"] < 3
        state = {"sent": "sent", "unknown_timeout": "unknown"}.get(
            result.state, "pending" if retry else "failed"
        )
        error = dict(code=result.state, message=result.error)
        error = (
            json.dumps(error, ensure_ascii=False) if result.state != "sent" else None
        )
        with closing(self.connect()) as connection:
            changed = connection.execute(
                "UPDATE deliveries SET "
                "state=?,lease_until=NULL,next_attempt_at=?,last_error=?,"
                "external_message_id=?,updated_at=? "
                "WHERE delivery_id=? AND state='sending' AND lease_until=?",
                (
                    state,
                    timestamp(now + timedelta(seconds=2 ** claimed["attempt_count"]))
                    if retry
                    else None,
                    error,
                    result.external_message_id,
                    timestamp(now),
                    claimed["delivery_id"],
                    claimed["lease_until"],
                ),
            ).rowcount
            if changed != 1:
                raise ValueError("投递租约已变化，拒绝覆盖新的处理事实")

    def acknowledge(
        self, identity: str, reviewer: str, message_id: str | None = None
    ) -> dict[str, Any]:
        """人工核对后确认未知消息，保留原始传输错误及确认身份。"""
        if not reviewer.strip():
            raise ValueError("人工确认必须登记核对人")
        with closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM deliveries WHERE delivery_id=?", (identity,)
            ).fetchone()
            if row is None or row["state"] not in {"unknown", "sent"}:
                raise ValueError("只允许核对未知或已确认的投递")
            if row["channel_id"].startswith("archive:"):
                raise ValueError("历史归档只读，不能改写确认状态")
            if row["ack_by"] and (row["ack_by"], row["external_message_id"]) != (
                reviewer,
                message_id,
            ):
                raise ValueError("已有人工确认与本次声明不同")
            if row["ack_by"]:
                return dict(row)
            connection.execute(
                "UPDATE deliveries SET "
                "state='sent',ack_by=?,ack_at=COALESCE(ack_at,?),"
                "external_message_id=?,updated_at=? "
                "WHERE delivery_id=?",
                (reviewer, timestamp(), message_id, timestamp(), identity),
            )
            connection.commit()
            return dict(
                connection.execute(
                    "SELECT * FROM deliveries WHERE delivery_id=?", (identity,)
                ).fetchone()
            )

    def retry(self, identity: str) -> None:
        """明确的人工重发只重新排队失败或未知消息，过期消息拒绝复活。"""
        with closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT d.state,d.channel_id,e.expires_at "
                "FROM deliveries d JOIN events e "
                "USING(event_id) WHERE delivery_id=?",
                (identity,),
            ).fetchone()
            if row is None or row["state"] not in {"failed", "unknown"}:
                raise ValueError("只允许手动重发失败或未知投递")
            if row["channel_id"].startswith("archive:"):
                raise ValueError("历史归档只读，不能重新发送")
            if row["expires_at"] is not None and row["expires_at"] <= timestamp():
                raise ValueError("过期通知不能重发，应创建新的当前事件")
            at = timestamp()
            connection.execute(
                "UPDATE deliveries SET "
                "state='pending',next_attempt_at=?,lease_until=NULL,"
                "last_error=?,updated_at=? "
                "WHERE delivery_id=?",
                (at, '{"code":"manual_retry"}', at, identity),
            )
            connection.commit()

    def cancel_deployment(
        self,
        identity: str,
        *,
        all_categories: bool = False,
        preserve_health_alerts: bool = False,
    ) -> None:
        """暂停或结束时取消全部待发事件；活动部署故障仅暂停普通事件。"""
        predicate = (
            "state='pending' AND event_id IN (SELECT event_id FROM events "
            "WHERE deployment_id=?"
        )
        predicate += (
            ")"
            if all_categories
            else (
                " AND NOT(category='health_alert' AND "
                "(severity='error' OR COALESCE(json_extract(payload_json,"
                "'$.payload.metadata.subtype'),'')='recovery')) "
                "AND NOT(category='order' AND COALESCE(json_extract(payload_json,"
                "'$.payload.metadata.order.kind'),'')='execution') "
                "AND category<>'periodic_report')"
            )
        )
        if preserve_health_alerts:
            predicate += (
                " AND event_id IN (SELECT event_id FROM events "
                "WHERE category<>'health_alert')"
            )
        with closing(self.connect()) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM deliveries WHERE " + predicate + " LIMIT 1",
                    (identity,),
                ).fetchone()
                is None
            ):
                return
            connection.execute(
                "UPDATE deliveries SET "
                "state='failed',last_error=?,updated_at=? WHERE " + predicate,
                (
                    json.dumps(
                        {
                            "code": "deployment_inactive"
                            if all_categories
                            else "ordinary_suspended"
                        }
                    ),
                    timestamp(),
                    identity,
                ),
            )
