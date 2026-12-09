"""以调度账本、维护任务和实际发布范围生成维护摘要。"""

from typing import Any

from qrs.config import Settings
from qrs.data.assets.index import DataIndex

from .data_operations import DataOperationsQuery, service_summary


def maintenance_summaries(
    settings: Settings, *, sessions: dict | None = None
) -> list[dict[str, Any]]:
    """关联当前任务的目标、最近发布日期与调度心跳。"""
    view = DataOperationsQuery(settings, DataIndex(settings)).pipelines(
        sessions=sessions
    )
    return [
        {
            "task_id": item["pipeline_id"],
            "dataset_id": item["dataset_key"].split(":", 1)[1],
            "target_date": item["expected_session"],
            "last_published_date": item["data_end_date"],
            "target_published": item["freshness"] == "fresh",
            "maintained_target_date": item["expected_session"],
            "service": service_summary(item, view["scheduler"]),
        }
        for item in view["pipelines"]
    ]
