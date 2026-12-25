"""用 SQLite 保存冻结事件、投递租约及人工处理事实，附加可重建展示索引。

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
 updated_at TEXT NOT NULL, target_digest TEXT, priority INTEGER, incident TEXT,
   UNIQUE(channel_id,dedupe_key));
CREATE INDEX IF NOT EXISTS due_deliveries ON deliveries(state,next_attempt_at);
CREATE INDEX IF NOT EXISTS deployment_events ON events(deployment_id,created_at);
CREATE INDEX IF NOT EXISTS recent_deliveries ON deliveries(updated_at DESC,delivery_id);
CREATE INDEX IF NOT EXISTS channel_attempts ON deliveries(channel_id,updated_at);
CREATE TABLE IF NOT EXISTS routing_decisions (
 event_id TEXT PRIMARY KEY REFERENCES events(event_id),
 reason TEXT NOT NULL, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS channel_schedule (
 channel_id TEXT PRIMARY KEY, urgent_streak INTEGER NOT NULL, account_streak INTEGER
   NOT NULL);
CREATE INDEX IF NOT EXISTS queued_channel ON
  deliveries(channel_id,state,priority,next_attempt_at);
CREATE INDEX IF NOT EXISTS queued_incident ON deliveries(channel_id,incident,state);
CREATE TABLE IF NOT EXISTS content_projections (
 event_id TEXT PRIMARY KEY REFERENCES events(event_id),
 payload_json TEXT NOT NULL, source_sha256 TEXT NOT NULL);
PRAGMA user_version=1;
PRAGMA application_id=1364341555;"""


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
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    connection.executescript(SCHEMA)
                elif (
                    version != 1
                    or connection.execute("PRAGMA application_id").fetchone()[0]
                    != 1364341555
                ):
                    raise ValueError(
                        "通知库需要显式迁移：qrs notifications migrate-store"
                    )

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

    def emit_event(
        self,
        event: NotificationEvent,
        channels: list[str],
        *,
        reason: str | None = None,
        targets: dict[str, str] | None = None,
    ) -> list[str]:
        """一次事务保存事件与全部目标，冲突时整体回滚。"""
        priority = (
            0 if event.alert_tier == "L0" else 1 if event.category == "order" else 2
        )
        incident = event.payload.metadata.get("incident_group")
        if not incident and event.payload.metadata.get("incident_id"):
            incident = event.payload.metadata["incident_id"].rsplit(":", 1)[0]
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
            if event.category == "health_alert":
                connection.execute("PRAGMA busy_timeout=100")
            connection.execute("BEGIN IMMEDIATE")
            old = connection.execute(
                "SELECT * FROM events WHERE event_id=?", (event.event_id,)
            ).fetchone()
            if old is not None and event_from_row(dict(old)) != event:
                raise ValueError("已冻结事件身份对应不同内容")
            if old is not None:
                identities = [
                    row[0]
                    for row in connection.execute(
                        "SELECT delivery_id FROM deliveries "
                        "WHERE event_id=? ORDER BY delivery_id",
                        (event.event_id,),
                    )
                ]
                connection.commit()
                return identities
            connection.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?)", values
            )
            connection.execute(
                "INSERT INTO routing_decisions VALUES (?,?,?)",
                (
                    event.event_id,
                    reason or ("routed" if channels else "unmatched"),
                    timestamp(),
                ),
            )
            if incident and event.payload.metadata.get("subtype") == "recovery":
                connection.execute(
                    """
                    UPDATE deliveries SET state='failed',updated_at=?,last_error=?
                    WHERE incident=? AND state='pending' AND event_id IN (
                      SELECT event_id FROM events WHERE
                        json_extract(payload_json,
                          '$.payload.metadata.subtype') != 'recovery')
                    """,
                    (timestamp(), json.dumps(dict(code="incident_ended")), incident),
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
                    "next_attempt_at,updated_at,target_digest,priority,incident) "
                    "VALUES (?,?,?,?, 'pending',?,?,?,?,?)",
                    (
                        identity,
                        event.event_id,
                        channel,
                        event.dedupe_key,
                        timestamp(),
                        timestamp(),
                        (targets or {}).get(channel),
                        priority,
                        incident,
                    ),
                )
                identities.append(identity)
            connection.commit()
            return identities

    def fault_received(self, claimed):
        """只认本轮、原地址上的明确收件。后续升级失败不抹去首次成功。"""
        if not claimed["target_digest"]:
            return False
        with closing(self.connect(readonly=True)) as db:
            return bool(
                db.execute(
                    """
                SELECT 1 FROM deliveries d JOIN events e USING(event_id)
                WHERE d.channel_id=? AND d.incident=? AND d.target_digest=?
                  AND d.state='sent'
                  AND json_extract(e.payload_json,'$.payload.metadata.subtype')
                      IN ('fault','open','flapping','escalation')
                  AND d.rowid < (SELECT rowid FROM deliveries WHERE delivery_id=?)
                  AND NOT EXISTS (
                    SELECT 1 FROM deliveries past JOIN events p USING(event_id)
                    WHERE past.incident=d.incident AND past.channel_id=d.channel_id
                      AND past.rowid>d.rowid AND past.rowid <
                        (SELECT rowid FROM deliveries WHERE delivery_id=?)
                      AND json_extract(p.payload_json,
                          '$.payload.metadata.subtype')='recovery')
                LIMIT 1""",
                    (
                        claimed["channel_id"],
                        claimed["incident"],
                        claimed["target_digest"],
                        claimed["delivery_id"],
                        claimed["delivery_id"],
                    ),
                ).fetchone()
            )

    def expire(self, now: datetime) -> None:
        """每轮有界收尾，过期租约绝不恢复为待发。"""
        at = timestamp(now)
        query = """SELECT d.delivery_id,d.state FROM deliveries d JOIN events e
          USING(event_id)
                 WHERE (d.state='sending' AND d.lease_until<=?)
                    OR (d.state='pending' AND e.expires_at<=?) LIMIT 64"""
        with closing(self.connect(readonly=True)) as db:
            rows = db.execute(query, (at, at)).fetchall()
        if not rows:
            return
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            for identity, state in rows:
                if state == "sending":
                    db.execute(
                        """UPDATE deliveries SET
                          state='unknown',lease_until=NULL,last_error=?,updated_at=?
                        WHERE delivery_id=? AND state='sending' AND lease_until<=?""",
                        (
                            json.dumps(dict(code="lease_expired", auto_retry=False)),
                            at,
                            identity,
                            at,
                        ),
                    )
                else:
                    db.execute(
                        """UPDATE deliveries SET
                          state='failed',last_error=?,updated_at=?
                        WHERE delivery_id=? AND state='pending'""",
                        (json.dumps(dict(code="expired")), at, identity),
                    )
            db.commit()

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
        self.expire(now)
        with closing(self.connect(readonly=True)) as db:
            if not db.execute(
                "SELECT 1 FROM deliveries WHERE channel_id=? AND "
                "state='pending' AND next_attempt_at<=? LIMIT 1",
                (channel, at),
            ).fetchone():
                return None
        with closing(self.connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            active = connection.execute(
                "SELECT 1 FROM deliveries WHERE channel_id=? AND "
                "(state='sending' OR (attempt_count>0 AND updated_at>?)) "
                "LIMIT 1",
                (channel, timestamp(now - timedelta(seconds=interval))),
            ).fetchone()
            if active:
                connection.commit()
                return None
            streak = connection.execute(
                "SELECT urgent_streak,account_streak FROM "
                "channel_schedule WHERE channel_id=?",
                (channel,),
            ).fetchone()
            urgent, account = streak or (0, 0)
            priorities = [2, 1] if account >= 3 else [1, 2]
            priorities.insert(2 if urgent >= 3 else 0, 0)
            for priority in priorities:
                row = connection.execute(
                    """
                    SELECT d.delivery_id FROM deliveries d JOIN events e USING(event_id)
                    WHERE d.channel_id=? AND d.state='pending' AND d.priority=?
                      AND d.next_attempt_at<=? AND (e.expires_at IS NULL OR
                        e.expires_at>?)
                      AND (d.incident IS NULL OR NOT EXISTS (
                        SELECT 1 FROM deliveries older WHERE
                          older.channel_id=d.channel_id
                        AND older.incident=d.incident AND older.rowid<d.rowid
                        AND older.state IN ('pending','sending')))
                    ORDER BY d.next_attempt_at,d.rowid LIMIT 1""",
                    (channel, priority, at, at),
                ).fetchone()
                if row:
                    break
            if row is not None:
                connection.execute(
                    "INSERT OR REPLACE INTO channel_schedule VALUES (?,?,?)",
                    (
                        channel,
                        min(urgent + 1, 3) if priority == 0 else 0,
                        min(account + 1, 3)
                        if priority == 1
                        else 0
                        if priority == 2
                        else account,
                    ),
                )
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
            connection.execute("BEGIN IMMEDIATE")
            if (
                retry
                and claimed.get("incident")
                and connection.execute(
                    """
                SELECT 1 FROM deliveries d JOIN events e USING(event_id)
                WHERE d.incident=? AND d.rowid>(SELECT rowid FROM
                deliveries WHERE delivery_id=?)
                AND json_extract(e.payload_json,'$.payload.metadata.subtype')='recovery'
                """,
                    (claimed["incident"], claimed["delivery_id"]),
                ).fetchone()
            ):
                retry = False
                state = "failed"
                error = json.dumps(dict(code="incident_ended", result=result.state))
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
            connection.commit()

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
                "SELECT d.state,d.channel_id,e.expires_at,d.priority "
                "FROM deliveries d JOIN events e "
                "USING(event_id) WHERE delivery_id=?",
                (identity,),
            ).fetchone()
            if row is None or row["state"] not in {"failed", "unknown"}:
                raise ValueError("只允许手动重发失败或未知投递")
            if row["channel_id"].startswith("archive:"):
                raise ValueError("历史归档只读，不能重新发送")
            if row["priority"] is None:
                raise ValueError("旧回执未冻结收件范围，仅供核对")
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

    def cancel_deployment(self, identity: str, revision: int | None = None) -> None:
        """生命周期停止时取消普通待发提醒，保留成交、安全责任及在途请求。"""
        with closing(self.connect()) as db:
            db.execute(
                """
                UPDATE deliveries SET state='failed',last_error=?,updated_at=?
                WHERE state='pending' AND event_id IN (
                  SELECT event_id FROM (
                    SELECT event_id, category,
                      json_extract(payload_json,'$.alert_tier') tier,
                      json_extract(payload_json,'$.payload.metadata') meta
                    FROM events WHERE deployment_id=?
                  )
                  WHERE NOT COALESCE(json_extract(meta,'$.account_responsibility'),0)
                  AND NOT (category='health_alert' AND tier='L2'
                    AND json_extract(meta,'$.observation_service') IS NOT NULL
                    AND json_extract(meta,'$.observation_release') IS NOT NULL)
                  AND (? IS NULL OR
                    COALESCE(json_extract(meta,'$.control_revision'),0)<?)
                )""",
                (
                    json.dumps(dict(code="deployment_inactive")),
                    timestamp(),
                    identity,
                    revision,
                    revision,
                ),
            )

    def suppress_pending(
        self,
        reason: str,
        *,
        deployment_id: str | None = None,
        categories: list[str] | None = None,
    ) -> int:
        """明确关闭订阅时取消尚未开始的请求，保留在途与全部原始回执。"""
        if not reason.strip():
            raise ValueError("抑制通知必须提供原因")
        where = "state='pending'"
        params = []
        if deployment_id is not None:
            where += (
                " AND event_id IN (SELECT event_id FROM events WHERE deployment_id=?)"
            )
            params.append(deployment_id)
        if categories is not None:
            if not categories:
                return 0
            where += (
                " AND event_id IN (SELECT event_id FROM events WHERE category IN ("
                + ",".join("?" for _ in categories)
                + "))"
            )
            params.extend(categories)
        with closing(self.connect()) as db:
            return db.execute(
                "UPDATE deliveries SET state='failed',last_error=?,updated_at=? WHERE "
                + where,
                [json.dumps(dict(code=reason)), timestamp(), *params],
            ).rowcount

    def cancel_claimed(self, claimed: dict, reason: str) -> None:
        """物理请求开始前发现订阅已关闭，按当前租约保存取消事实。"""
        with closing(self.connect()) as db:
            changed = db.execute(
                "UPDATE deliveries SET "
                "state='failed',lease_until=NULL,attempt_count=attempt_count-1,"
                "last_error=?,updated_at=? "
                "WHERE delivery_id=? AND state='sending' AND lease_until=?",
                (
                    json.dumps(dict(code=reason, physical_send_started=False)),
                    timestamp(),
                    claimed["delivery_id"],
                    claimed["lease_until"],
                ),
            ).rowcount
            if changed != 1:
                raise ValueError("取消投递时租约已经变化")
