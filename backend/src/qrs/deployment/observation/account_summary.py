"""在既有观察代中投影目录所需的账户端点，统一财务公式与严格核验。

普通新快照增量维护期初和最新值；首次升级、来源或业务窗口改变、迟到事实时，
使用调用方提供的既有历史读者重建。目录查询读取同代结果，不扫描完整历史。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime
from typing import Any

from qrs.brokers.accounts.account_snapshots import (
    snapshot_available,
    unique_account_snapshots,
)
from qrs.deployment.definition.deployment_registry import Deployment

ACCOUNT_SUMMARY_SCHEMA = 1


def summarize_account(
    instance: Deployment, rows: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """核对同刻冲突、全部金额和明确期初，返回同一口径的摘要及两端事实。"""
    summary, endpoints, _ = _summarize_account(instance, rows)
    return summary, endpoints


def _summarize_account(instance: Deployment, rows: list[dict[str, Any]]):
    """一次完成排序、冲突和金额核验，并供完整绩效复用已核验快照。"""
    ordered = unique_account_snapshots(rows)
    baseline = None
    for row in ordered:
        account = row["account"]
        value = account.get("equity")
        if (
            account.get("currency") != instance.currency
            or value is None
            or not math.isfinite(value)
        ):
            raise ValueError("账户净值的币种或数值无效")
        if datetime.fromisoformat(row["at"]) == instance.baseline_at:
            baseline = row
    if baseline is None:
        raise ValueError("Deployment 指定的期初账户快照缺失")
    initial = float(baseline["account"]["equity"])
    if initial <= 0:
        raise ValueError("期初账户净值必须为有限正数")
    latest = ordered[-1]
    equity = latest["account"]["equity"]
    return (
        dict(
            schema_version=ACCOUNT_SUMMARY_SCHEMA,
            equity=equity,
            initial_equity=initial,
            change_percent=(equity / initial - 1) * 100,
            return_verified=instance.cash_flow_coverage == "verified_no_external_flows",
            as_of=latest["at"],
        ),
        [baseline, latest],
        ordered,
    )


def observe_account_summary(
    instance: Deployment,
    state: dict[str, Any],
    incoming: list[dict[str, Any]],
    scope: dict[str, Any],
    through: datetime,
    read_snapshots: Callable[[], list[dict[str, Any]]],
) -> dict[str, Any]:
    """单写者发布摘要，来源变化和迟到事实继续通过原历史选择器严格重建。"""
    scope = dict(schema=ACCOUNT_SUMMARY_SCHEMA, sources=scope)
    previous = state.get("account_summary")
    points = [row for row in incoming if row["kind"] == "snapshot"]
    rebuild = previous is None or previous.get("scope") != scope

    deferred = previous.get("deferred", []) if previous else []
    rebuild |= any(datetime.fromisoformat(at) <= through for at in deferred)
    if previous and points:
        latest = datetime.fromisoformat(previous["snapshots"][-1]["at"])
        rebuild |= any(
            datetime.fromisoformat(row["at"]) < latest
            and datetime.fromisoformat(row["at"]) != instance.baseline_at
            for row in points
        )
    if previous and not rebuild and not points:
        return previous["value"]
    rows = read_snapshots() if rebuild else [*previous["snapshots"], *points]
    deferred = {at for at in deferred if datetime.fromisoformat(at) > through}
    for row in rows:
        ready = max(
            datetime.fromisoformat(row["at"]),
            datetime.fromisoformat(row.get("observed_at") or row["at"]),
        )
        if ready > through:
            deferred.add(ready.isoformat())
    available = [
        row
        for row in rows
        if snapshot_available(row, through)
        and datetime.fromisoformat(row["at"]) >= instance.baseline_at
        and (
            instance.end_exclusive is None
            or datetime.fromisoformat(row["at"]) < instance.end_exclusive
        )
    ]
    summary, endpoints = summarize_account(instance, available)
    state["account_summary"] = dict(
        scope=scope, snapshots=endpoints, value=summary, deferred=sorted(deferred)
    )
    return summary
