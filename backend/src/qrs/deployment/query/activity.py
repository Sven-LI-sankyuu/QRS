"""从固定观察代查询策略决策、委托动作和已归并成交，不读取券商或运行策略。"""

from datetime import datetime

from qrs.deployment.observation.statement_sources import (
    performance_facts,
)
from qrs.strategy.query.activity import activity_response

from .review_index import indexed_fills, review_observation


def deployment_activity(query, deployment_id, revision=None, through=None, **filters):
    """同时限制发生与获知时刻；订单和决策可跨窗口关联但不加入期内计数。"""
    published = review_observation(query, deployment_id, revision)
    if filters.get("fills_only") and through is None:
        return indexed_fills(query, deployment_id, published, filters)
    instance = query.registry.bounded(deployment_id)
    cutoff = datetime.fromisoformat(published["generated_at"])
    if through is not None:
        if through.utcoffset() is None:
            raise ValueError("复盘截止时间必须包含时区")
        cutoff = min(cutoff, through)
    partitions, raw = query._select_history(deployment_id, "events", published)

    sources = [
        row
        for row in published.get("statement_sources", [])
        if datetime.fromisoformat(row["received_at"]) <= cutoff
    ]
    _, official = performance_facts(query.settings, instance, sources)

    def resolve():
        """只有已重新核对的原件成交、发布水位、分区及查询条件全部相同才能复用。"""
        return _activity_window(
            deployment_id, instance, published, cutoff, raw, official, filters
        )

    key = (
        "activity",
        deployment_id,
        instance.model_dump_json(),
        published["revision"],
        published.get("activity_scope"),
        bool(published.get("source_watermarks")),
        cutoff,
        tuple(official),
        partitions,
        tuple(row["row_key"] for row in raw),
        tuple(sorted(filters.items())),
    )
    return query._history.result(key, resolve).model_copy(deep=True)


def _activity_window(
    deployment_id, instance, published, cutoff, raw, official, filters
):
    """复用发布端的归属核验，按请求筛选常规活动。"""
    from qrs.deployment.observation.review_activity import activity_facts

    facts = activity_facts(
        deployment_id, instance, published, cutoff, raw, official, filters
    )
    return activity_response(
        deployment_id,
        published["revision"],
        published.get("activity_scope", "unknown"),
        **facts,
        **filters,
    )
