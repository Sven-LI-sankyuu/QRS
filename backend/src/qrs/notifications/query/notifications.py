"""按SQLite索引分页读取通知事件与投递，历史归档使用同一只读投影。"""

import json
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from qrs.config import Settings
from qrs.deployment.query.trading_status import read_status_file
from qrs.notifications.reports import TradingReport
from qrs.notifications.store import NotificationStore


class NotificationQuery:
    """查询只读取已提交事实，不创建数据库、发送消息或修改确认状态。"""

    def __init__(self, settings: Settings) -> None:
        """保存工作区路径，允许空工作区明确返回无事件。"""
        self.settings = settings
        self.path = settings.storage_root / "notifications.db"

    def page(
        self,
        cursor: int = 0,
        limit: int = 50,
        deployment_id: str | None = None,
        *,
        source: str = "all",
        health_only: bool = False,
    ) -> dict[str, Any]:
        """聚合和分页均在数据库完成，不读取历史投递目录。"""
        if (
            cursor < 0
            or not 1 <= limit <= 200
            or source not in {"all", "current", "archive"}
        ):
            raise ValueError("通知分页或来源参数无效")
        counts, rows = {}, []
        if self.path.exists():
            clauses, args = ["1=1"], []
            if deployment_id is not None:
                clauses.append(
                    "(e.deployment_id=? OR (e.deployment_id IS NULL "
                    "AND ? IN (SELECT value FROM "
                    "json_each(e.payload_json,"
                    "'$.payload.metadata.affected_deployment_ids'))))"
                )
                args.extend([deployment_id, deployment_id])
            if source != "all":
                clauses.append(
                    "d.channel_id "
                    + ("LIKE" if source == "archive" else "NOT LIKE")
                    + " 'archive:%'"
                )
            query = (
                " FROM deliveries d JOIN events e USING(event_id) WHERE "
                + " AND ".join(clauses)
            )
            with closing(
                NotificationStore(self.path, initialize=False).connect(readonly=True)
            ) as connection:
                counts = dict(
                    connection.execute(
                        "SELECT d.state,COUNT(*)" + query + " GROUP BY d.state", args
                    ).fetchall()
                )
                if not health_only:
                    selected = connection.execute(
                        "SELECT d.*,e.deployment_id,e.environment,e.category,"
                        "e.severity,e.title,e.created_at,"
                        "json_extract(e.payload_json,'$.payload.summary') AS summary,"
                        "json_extract(e.payload_json,"
                        "'$.payload.metadata.source_report_id') AS source_report_id,"
                        "json_extract(e.payload_json,'$.details_url') AS details_url"
                        + query
                        + " ORDER BY d.updated_at DESC,d.delivery_id LIMIT ? OFFSET ?",
                        [*args, limit, cursor],
                    ).fetchall()
                    for row in selected:
                        value = dict(row)
                        value.update(
                            deployment_id=value["deployment_id"],
                            report_id=value.pop("source_report_id")
                            or value["event_id"],
                            legacy=value["channel_id"].startswith("archive:"),
                        )
                        value["last_error"] = (
                            json.loads(value["last_error"])
                            if value["last_error"]
                            else None
                        )
                        value["error_type"] = (value["last_error"] or {}).get(
                            "message"
                        ) or (value["last_error"] or {}).get("code")
                        rows.append(value)
        total = sum(counts.values())
        service = read_status_file(
            self.settings.runtime_root / "services/notification-worker.json"
        )
        if service:
            service = {key: service[key] for key in ("state", "updated_at")}
            age = (
                datetime.now(UTC) - datetime.fromisoformat(service["updated_at"])
            ).total_seconds()
            if not 0 <= age < 45:
                service["state"] = "stale"
        probe = (
            read_status_file(
                self.settings.storage_root / "health_probes" / f"{deployment_id}.json"
            )
            if deployment_id
            else read_status_file(
                self.settings.storage_root / "health_probes/service.json"
            )
        )
        return {
            "total": total,
            "counts": counts,
            "rows": rows,
            "next_cursor": cursor + len(rows)
            if not health_only and cursor + len(rows) < total
            else None,
            "service": service,
            "health_probe": {key: probe[key] for key in ("state", "updated_at")}
            if probe
            else None,
        }

    def reports(self, deployment_id: str) -> list[dict[str, Any]]:
        """恢复当前报告合同供既有网页共用，原始历史正文由归档读取器负责。"""
        if not self.path.exists():
            return []
        with closing(
            NotificationStore(self.path, initialize=False).connect(readonly=True)
        ) as connection:
            selected = connection.execute(
                "SELECT title,payload_json FROM events WHERE deployment_id=? "
                "ORDER BY created_at DESC",
                (deployment_id,),
            ).fetchall()
        reports = {}
        for row in selected:
            body = json.loads(row["payload_json"])
            payload = body["payload"]
            metadata = payload["metadata"]
            if metadata.get("archived") or "report" not in metadata:
                continue
            pie = next(
                (chart for chart in payload["charts"] if chart["kind"] == "pie"), None
            )
            report = TradingReport.model_validate(
                {
                    **metadata["report"],
                    "title": row["title"],
                    "summary": payload["summary"],
                    "metrics": payload["metrics"],
                    "tables": payload["tables"],
                    "line_charts": [
                        {key: value for key, value in chart.items() if key != "kind"}
                        for chart in payload["charts"]
                        if chart["kind"] == "line"
                    ],
                    "chart": pie["values"] if pie else [],
                    "details_url": body.get("details_url"),
                    **({"chart_title": pie["title"]} if pie else {}),
                }
            )
            reports[report.report_id] = report.model_dump(mode="json")
        return list(reports.values())
