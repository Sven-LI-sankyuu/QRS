"""按责任范围列出确定漏投的原件，在发件箱内追加精确复核结论，永不修改回执。"""

import hashlib
import json
from contextlib import closing
from datetime import UTC, datetime

from qrs.notifications.store import NotificationStore


def digest(value):
    """固定结构化证据摘要，不使用展示文案。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _groups(db, deployment_id=None):
    """先裁剪可见范围。已核对的集合冻结，新增原件只进入新的待复核批次。"""
    prior = {}
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_reviews'"
    ).fetchone():
        for key, body in db.execute("SELECT occurrence,body FROM delivery_reviews"):
            value = json.loads(body)
            for ref in value["records"]:
                prior[ref["fingerprint"]] = (key, value)
    groups = {}
    for row in db.execute(
        """
        SELECT d.*,r.reason,r.recorded_at,e.created_at,e.expires_at,e.payload_json,
            e.category,e.deployment_id,e.environment
        FROM deliveries d JOIN events e USING(event_id)
        JOIN routing_decisions r USING(event_id)
        WHERE d.state='failed' AND json_extract(d.last_error,'$.code')='expired'
          AND r.reason='routed' AND e.expires_at<=d.updated_at
          AND d.ack_at IS NULL AND d.external_message_id IS NULL
          AND (? IS NULL OR e.deployment_id=?) ORDER BY d.delivery_id
        """,
        (deployment_id, deployment_id),
    ):
        payload = json.loads(row["payload_json"])
        meta = payload["payload"]["metadata"]
        condition = [item.get("code") for item in meta.get("issues", [])]
        issue = digest(
            [
                row[k]
                for k in (
                    "environment",
                    "deployment_id",
                    "channel_id",
                    "target_digest",
                    "category",
                )
            ]
            + [payload.get("alert_tier"), condition, meta.get("pipeline_id")]
        )
        record = {
            k: row[k]
            for k in (
                "delivery_id",
                "event_id",
                "channel_id",
                "target_digest",
                "created_at",
                "expires_at",
                "updated_at",
                "attempt_count",
                "reason",
                "recorded_at",
            )
        }
        record.update(
            fingerprint=digest(dict(row)),
            incident=meta.get("incident_id"),
            subtype=meta.get("subtype"),
        )
        key, review = prior.get(record["fingerprint"], (None, None))
        group = groups.setdefault(
            (issue, key),
            dict(
                issue_id=issue,
                deployment_id=row["deployment_id"],
                records=[],
                review=review,
            ),
        )
        group["records"].append(record)
    for (issue, key), group in groups.items():
        group["occurrence"] = digest([issue, group["records"]])
        if key and key != group["occurrence"]:
            raise ValueError("复核原件不完整")
    return list(groups.values())


def misses(settings, deployment_id=None):
    """只读一致快照，完整返回本次复核依据。"""
    path = settings.storage_root / "notifications.db"
    if not path.exists():
        return []
    with closing(
        NotificationStore(path, initialize=False).connect(readonly=True)
    ) as db:
        db.execute("BEGIN")
        return _groups(db, deployment_id)


def review_misses(
    settings, occurrence, *, operator, impact, evidence, limitations, prevention
):
    """在一个短事务内重新核对发生批次，拒绝过期、残缺或冲突的复核。"""
    report = dict(
        operator=operator,
        impact=impact,
        evidence=evidence,
        limitations=limitations,
        prevention=prevention,
        conclusion="未送达，不再补发",
    )
    if not all(v.strip() for v in report.values()):
        raise ValueError("复核说明不得为空")
    with closing(
        NotificationStore(
            settings.storage_root / "notifications.db", initialize=False
        ).connect()
    ) as db:
        db.execute("BEGIN IMMEDIATE")
        group = next((g for g in _groups(db) if g["occurrence"] == occurrence), None)
        if not group or any(r["attempt_count"] for r in group["records"]):
            raise ValueError("原件范围变化或存在发送尝试，必须重新核实")
        if saved := group["review"]:
            if any(saved[k] != v for k, v in report.items()):
                raise ValueError("不得改写已登记结论")
            return saved
        report.update(
            records=group["records"],
            issue_id=group["issue_id"],
            reviewed_at=datetime.now(UTC).isoformat(),
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS delivery_reviews(occurrence "
            "TEXT PRIMARY KEY,body TEXT NOT NULL)"
        )
        db.execute(
            "INSERT INTO delivery_reviews VALUES (?,?)",
            (occurrence, json.dumps(report, ensure_ascii=False)),
        )
        db.commit()
        return report
