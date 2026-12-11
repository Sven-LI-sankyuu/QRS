"""统一账户快照的时间可用性、同刻冲突和日频选择，供查询与摘要发布共用。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from qrs.data.instruments.calendar import session_dates


def snapshot_available(row: dict[str, Any], through: datetime) -> bool:
    """同时约束快照业务时刻和观察时刻，排除截止后才收到的历史事实。"""
    return (
        datetime.fromisoformat(row["at"]) <= through
        and datetime.fromisoformat(row.get("observed_at") or row["at"]) <= through
    )


def unique_account_snapshots(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一时刻保留估值更完整的快照，拒绝事实名义冲突。"""

    def identity(point: dict[str, Any]) -> tuple[Any, ...]:
        """仅比较同一时刻必须一致的经济事实。"""
        return (
            point["account"].get("equity"),
            point["account"].get("currency"),
            sorted(
                (
                    str(p.get("con_id") or p.get("position_id") or p["instrument_id"]),
                    p["quantity"],
                    p.get("sec_type", "STK"),
                    p.get("contract_month") if p.get("sec_type") == "FUT" else None,
                    float(p["multiplier"])
                    if p.get("sec_type") == "FUT" and p.get("multiplier") is not None
                    else None,
                )
                for p in point["positions"]
            ),
        )

    selected: dict[str, dict[str, Any]] = {}
    for row in rows:
        old = selected.get(row["at"])
        if old:
            if identity(row) != identity(old):
                raise ValueError("相同时刻账户快照的净值或持仓发生冲突")
            if sum(p.get("weight_percent") is not None for p in row["positions"]) < sum(
                p.get("weight_percent") is not None for p in old["positions"]
            ):
                continue
        selected[row["at"]] = row
    return sorted(selected.values(), key=lambda row: datetime.fromisoformat(row["at"]))


def daily_account_snapshots(
    rows: list[dict[str, Any]], calendar: str, timezone: str
) -> dict[str, dict[str, Any]]:
    """日频历史采用已知的该日日报整份事实，未有日报时采用当天最新快照。"""
    latest, reported = {}, {}
    days = session_dates([row["at"] for row in rows], calendar, timezone)
    for day, row in zip(days, rows, strict=True):
        latest[day] = row
        account = row["account"]
        if (
            account.get("observation_source") == "statement"
            and account.get("report_date") == day
            and account.get("positions_complete") is True
        ):
            reported[day] = row
    return latest | reported
