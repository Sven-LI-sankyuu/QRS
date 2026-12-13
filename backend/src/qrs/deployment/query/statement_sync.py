"""只读展示账户日报的实际更新进度，过期或失败状态进入统一部署健康。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from qrs.brokers.adapters.ibkr.ibkr_statements import target_date
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment
from qrs.deployment.observation.statement_sync import sync_path
from qrs.io import read_json


def sync_status(
    settings: Settings, instance: Deployment, now: datetime
) -> dict[str, Any]:
    """读取小型进度与调度心跳，按应有日期区分真实滞后和正常等待。"""
    path = sync_path(settings, instance)
    if not path.exists():
        return dict(extension=None, issues=[], warnings=[])
    state = read_json(path)
    disabled = state.get("enabled") is False
    root = settings.storage_root / "trading_statements"
    heartbeat = (
        read_json(root / "maintenance.json")
        if (root / "maintenance.json").exists()
        else None
    )
    fresh = bool(
        heartbeat
        and heartbeat.get("state") in {"waiting", "fetching"}
        and 0
        <= (now - datetime.fromisoformat(heartbeat["updated_at"])).total_seconds()
        < 120
    )
    labels = {
        "running": "抓取中",
        "up_to_date": "已同步",
        "succeeded": "已同步",
        "waiting_observer": "等待发布",
        "retry_wait": "等待重试",
        "blocked": "更新失败",
        "disabled": "已关闭",
        "ready": "等待更新",
    }
    through = state.get("report_through")
    lagging = through is None or through < target_date(now).isoformat()
    issues, warnings = [], []
    failed = state.get("status") in {"blocked", "retry_wait"}
    if not disabled and (failed or not fresh or lagging):
        message = (
            "账户报表自动更新调度心跳缺失或过期"
            if not fresh
            else state.get("error")
            or f"账户报表截至 {through or '未知'}，应覆盖 {target_date(now)}"
        )
        if state.get("status") == "blocked" or lagging and (failed or not fresh):
            issues.append(
                dict(
                    source="account_statement",
                    code="statement_sync_failed",
                    message=message,
                    observed_at=state.get("last_attempt_at") or state["updated_at"],
                )
            )
        else:
            warnings.append(message)
    extension = dict(
        key="account_statement_sync",
        title="账户报表",
        fields=[
            dict(key="report_through", label="报表截至", value=through),
            dict(
                key="status",
                status="disabled"
                if disabled
                else state.get("status")
                if fresh
                else "not_running",
                label="更新状态",
                value="已关闭"
                if disabled
                else labels.get(state.get("status"), state.get("status"))
                if fresh
                else "自动更新未运行",
            ),
            dict(
                key="last_download_at",
                label="最近抓取",
                value=state.get("last_download_at"),
            ),
            dict(
                key="last_success_at",
                label="最近发布",
                value=state.get("last_success_at"),
            ),
            dict(
                key="next_attempt_at",
                label="下次更新",
                value=None if disabled else state.get("next_attempt_at"),
            ),
        ],
    )
    return dict(extension=extension, issues=issues, warnings=warnings)
