"""按SQLite索引分页读取通知事件与投递，历史归档使用同一只读投影。"""

import json
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from qrs.config import Settings
from qrs.io import read_json
from qrs.notifications.store import NotificationStore

from .status import check_heartbeat, pipeline_status


def _probe_status(
    settings: Settings, deployment_id: str | None, pipeline: dict[str, Any]
) -> dict[str, str] | None:
    """复用同次查询的全局巡检，部署巡检与报告生产者各有独立心跳。"""
    if not deployment_id and pipeline.get("source") is not None:
        probe = pipeline["source"]["checks"].get("service")
    else:
        name = deployment_id or "service"
        path = settings.storage_root / "health_probes" / f"{name}.json"
        if not path.is_file():
            return None
        probe = read_json(path)
        check_heartbeat(probe, datetime.now(UTC))
    if probe and probe.get("state") == "unreadable":
        pipeline["configuration_error"] = pipeline.get("configuration_error") or (
            "巡检状态不可读：" + probe["error_type"]
        )
        return None
    if not probe or probe.get("state") == "missing":
        return None
    if not all(isinstance(probe.get(k), str) for k in ("state", "updated_at")):
        raise ValueError("巡检状态或时间缺失")
    return {key: probe[key] for key in ("state", "updated_at")}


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
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """聚合和分页均在数据库完成，不读取历史投递目录。"""
        if (
            cursor < 0
            or not 1 <= limit <= 200
            or source not in {"all", "current", "archive"}
        ):
            raise ValueError("通知分页或来源参数无效")
        counts, rows = {}, []
        pipeline = pipeline_status(self.settings, deployment_id, overrides)
        if self.path.exists() and not (
            health_only and (pipeline.get("sender") or {}).get("outbox_error")
        ):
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
                        code = (value["last_error"] or {}).get("code")
                        value["outcome"] = (
                            "cancelled"
                            if code
                            in {
                                "observation_stopped",
                                "route_revoked",
                                "subscription_disabled",
                                "deployment_inactive",
                                "ordinary_suspended",
                                "deployment_notifications_disabled",
                                "workspace_notifications_disabled",
                            }
                            else "expired"
                            if code == "expired"
                            else value["state"]
                        )
                        rows.append(value)
        total = sum(counts.values())
        sender = pipeline.get("sender")
        service = (
            {key: sender[key] for key in ("state", "updated_at")} if sender else None
        )
        try:
            probe = _probe_status(self.settings, deployment_id, pipeline)
        except (OSError, TypeError, ValueError) as error:
            probe = None
            if pipeline["enabled"]:
                pipeline["status"] = "degraded"
            if not pipeline.get("configuration_error"):
                pipeline["configuration_error"] = (
                    "巡检状态不可读：" + type(error).__name__
                )
        return {
            "pipeline": pipeline,
            "total": total,
            "counts": counts,
            "rows": rows,
            "next_cursor": cursor + len(rows)
            if not health_only and cursor + len(rows) < total
            else None,
            "service": service,
            "health_probe": probe,
        }

    def reports(self, deployment_id: str) -> list[dict[str, Any]]:
        """恢复当前报告合同供既有网页共用，原始历史正文由归档读取器负责。"""
        if not self.path.exists():
            return []
        with closing(
            NotificationStore(self.path, initialize=False).connect(readonly=True)
        ) as connection:
            selected = connection.execute(
                "SELECT e.title,COALESCE(p.payload_json,e.payload_json) "
                "AS payload_json "
                "FROM events e LEFT JOIN content_projections p USING(event_id) "
                "WHERE e.deployment_id=? ORDER BY e.created_at DESC",
                (deployment_id,),
            ).fetchall()
        reports = {}
        for row in selected:
            body = json.loads(row["payload_json"])
            payload = body["payload"]
            metadata = payload["metadata"]
            if "report" not in metadata:
                continue
            pie = next(
                (chart for chart in payload["charts"] if chart["kind"] == "pie"), None
            )
            report = {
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
            reports[report["report_id"]] = report
        return list(reports.values())
