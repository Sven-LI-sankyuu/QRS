"""定义网页、市场看盘与通知渠道共用的报告和图表内容。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from itertools import pairwise
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from qrs.notifications.contracts import NotificationEvent, NotificationPayload


class ReportLinePoint(BaseModel):
    """保存一个真实估值时点；缺失数值使曲线断开。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    at: str
    value: float | None

    @field_validator("at")
    @classmethod
    def aware_time(cls, value: str) -> str:
        """要求有效时区，避免图表把当地时间误当 UTC。"""
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("折线图时点必须包含时区")
        return parsed.astimezone(UTC).isoformat()


class ReportPriceLevel(BaseModel):
    """保存决定当时的委托或保护价格，不代表成交事实。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    label: str
    value: float
    kind: Literal["entry", "limit", "stop"]


class ReportLineChart(BaseModel):
    """定义与发送渠道无关的单序列时间图。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    title: str
    unit: str
    description: str
    source_count: int = Field(ge=0)
    points: list[ReportLinePoint] = Field(max_length=100)
    baseline: float | None = None
    decimals: int = Field(default=2, ge=0, le=8)
    timezone: str = "UTC"
    reference_lines: list[ReportPriceLevel] = Field(default_factory=list, max_length=3)


class TradingReport(BaseModel):
    """保存网页与消息共用的已确定报告内容。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["1.0"] = "1.0"
    deployment_id: str | None = None
    report_id: str
    kind: str
    session_date: str
    as_of: str
    run_id: str | None
    account_key: str | None
    title: str
    summary: str
    completeness: Literal["complete", "incomplete"]
    metrics: list[dict[str, Any]] = Field(default_factory=list)
    tables: list[dict[str, Any]] = Field(default_factory=list)
    chart: list[dict[str, Any]] = Field(default_factory=list)
    chart_title: str = "同币种证券市值构成"
    line_charts: list[ReportLineChart] = Field(default_factory=list, max_length=4)
    source_sequence: int
    source_digest: str | None
    details_url: str | None = None
    source_refs: list[dict[str, Any]] = Field(default_factory=list)


def sample_points(
    points: list[ReportLinePoint], maximum: int = 100
) -> list[ReportLinePoint]:
    """保留首尾、全局及完整桶极值，并保留选中点之间的真实缺口。"""
    if maximum < 12:
        raise ValueError("曲线采样上限不能小于十二点")
    if len(points) <= maximum:
        return points
    valid = {
        i: point.value for i, point in enumerate(points) if point.value is not None
    }
    indexes = {0, len(points) - 1}
    if valid:
        indexes.update(
            (
                min(valid, key=lambda i: valid[i] or 0.0),
                max(valid, key=lambda i: valid[i] or 0.0),
            )
        )
    buckets = max(1, (maximum // 2 - 4) // 2)
    for bucket in range(buckets):
        start = 1 + (len(points) - 2) * bucket // buckets
        end = 1 + (len(points) - 2) * (bucket + 1) // buckets
        present = {i: valid[i] for i in range(start, end) if i in valid}
        missing = [i for i in range(start, end) if i not in valid]
        if missing:
            indexes.update((missing[0], missing[-1]))
        elif present:
            indexes.update(
                (
                    min(present, key=lambda i: present[i] or 0.0),
                    max(present, key=lambda i: present[i] or 0.0),
                )
            )
    ordered = sorted(indexes)
    for left, right in pairwise(ordered):
        if left in valid and right in valid:
            gap = next((i for i in range(left + 1, right) if i not in valid), None)
            if gap is not None:
                indexes.add(gap)
    return [points[i] for i in sorted(indexes)]


def refresh_report_identity(report: TradingReport) -> TradingReport:
    """将图表和最终报告内容纳入稳定身份，保留原事件身份。"""
    identity = {
        "base_id": report.report_id,
        "report": report.model_dump(mode="json", exclude={"report_id"}),
    }
    report.report_id = hashlib.sha256(
        json.dumps(
            identity, ensure_ascii=False, sort_keys=True, allow_nan=False
        ).encode()
    ).hexdigest()[:32]
    return report


def report_event(
    report: TradingReport,
    *,
    key: str,
    category: str,
    environment: str = "platform",
    metadata: dict[str, Any] | None = None,
    created_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> NotificationEvent:
    """把报告的数字、表格和时间图逐项转为中立载荷，身份由上游事实决定。"""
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
    details = {
        "report": report.model_dump(mode="json", exclude=excluded),
        "source_report_id": report.report_id,
        "subtype": report.kind,
        **(metadata or {}),
    }
    charts = [
        {"kind": "line", **row.model_dump(mode="json")} for row in report.line_charts
    ]
    if report.chart:
        charts.append(
            {"kind": "pie", "title": report.chart_title, "values": report.chart}
        )
    return NotificationEvent(
        event_id=hashlib.sha256(key.encode()).hexdigest(),
        deployment_id=report.deployment_id,
        environment=environment,
        category=category,
        severity="warning" if report.completeness == "incomplete" else "info",
        title=report.title,
        dedupe_key=key,
        created_at=created_at or datetime.fromisoformat(report.as_of),
        expires_at=expires_at,
        details_url=report.details_url,
        payload=NotificationPayload(
            summary=report.summary,
            metrics=report.metrics,
            tables=report.tables,
            charts=charts,
            metadata=details,
        ),
    )
