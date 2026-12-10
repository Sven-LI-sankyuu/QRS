"""显式转换旧报告的展示字段，在旁表建立只读投影，原事件和回执保持原文。"""

import hashlib
import json
from contextlib import closing

from qrs.notifications.store import NotificationStore

from .account_report import AccountReport


def normalize_report(raw: dict, deployment_id=None) -> AccountReport:
    """仅迁移工具识别旧归属字段，歧义直接失败，运行查询只接受现行合同。"""
    value = dict(raw)
    old = value.pop("trading_id", None)
    current = value.get("deployment_id")
    if old and current and old != current:
        raise ValueError("旧报告存在不同的部署归属")
    value["deployment_id"] = current or old or deployment_id
    if deployment_id and value["deployment_id"] != deployment_id:
        raise ValueError("报告归属与已保存事件不符")
    return AccountReport.model_validate(value)


def index_frozen_content(settings) -> dict:
    """从冻结事件建立现行展示投影，重复运行核对摘要，不产生任何新投递。"""
    store = NotificationStore(settings.storage_root / "notifications.db")
    count = 0
    with closing(store.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "CREATE TABLE IF NOT EXISTS content_projections ("
            "event_id TEXT PRIMARY KEY REFERENCES events(event_id), "
            "payload_json TEXT NOT NULL, source_sha256 TEXT NOT NULL)"
        )
        for identity, owner, title, source in db.execute(
            "SELECT event_id,deployment_id,title,payload_json FROM events"
        ).fetchall():
            body = json.loads(source)
            payload = body["payload"]
            metadata = payload["metadata"]
            raw = metadata.get("report")
            if not raw:
                continue
            pie = next(
                (row for row in payload.get("charts", []) if row["kind"] == "pie"), None
            )
            report = normalize_report(
                {
                    **raw,
                    "title": title,
                    "summary": payload["summary"],
                    "metrics": payload["metrics"],
                    "tables": payload["tables"],
                    "line_charts": [
                        {key: value for key, value in chart.items() if key != "kind"}
                        for chart in payload.get("charts", [])
                        if chart["kind"] == "line"
                    ],
                    "chart": pie["values"] if pie else [],
                    "details_url": body.get("details_url"),
                    **({"chart_title": pie["title"]} if pie else {}),
                },
                owner,
            )
            excluded = {
                "title",
                "summary",
                "metrics",
                "tables",
                "chart",
                "chart_title",
                "line_charts",
                "details_url",
            }
            metadata["report"] = report.model_dump(mode="json", exclude=excluded)
            encoded = json.dumps(
                body, ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            digest = hashlib.sha256(source.encode()).hexdigest()
            previous = db.execute(
                "SELECT payload_json,source_sha256 FROM content_projections "
                "WHERE event_id=?",
                (identity,),
            ).fetchone()
            if previous and tuple(previous) != (encoded, digest):
                raise ValueError("历史报告展示投影或来源摘要发生冲突")
            db.execute(
                "INSERT OR IGNORE INTO content_projections VALUES (?,?,?)",
                (identity, encoded, digest),
            )
            count += 1
        db.commit()
    return dict(indexed_reports=count, original_events_modified=0, deliveries_created=0)
