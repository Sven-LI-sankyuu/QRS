"""把持续账户事实适配为回测共用的诊断视图，缺少的成本和完整交易保持不可用。

回撤使用完整原始账户路径；仓位风险使用已核对的实际权重。函数只接收发布工件，
不访问券商或交易源数据库，不用零值代替缺少的费用、换手和单笔风险资料。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd

from qrs.analytics.run_diagnostics import account_drawdown_events
from qrs.brokers.accounts.futures_economics import position_risk_weight
from qrs.data.instruments.calendar import session_date


def unavailable(reason: str) -> dict[str, Any]:
    """保留事实不足的具体原因。"""
    return {"status": "unavailable", "reason": reason}


def instance_diagnostics(
    deployment_id: str,
    view: str,
    snapshots: list[dict[str, Any]],
    performance: dict[str, Any],
    timezone: str,
    run_id: str | None,
    calendar: str = "XNYS",
) -> dict[str, Any]:
    """适配共用的账户、风险、交易表现和逐笔复盘合同。"""
    base: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": run_id,
        "deployment_id": deployment_id,
        "view": view,
        "capabilities": {},
    }
    missing_daily = unavailable(
        "缺少完整收盘账本及已核实的资金进出，月度损益与扣费前路径尚不可计算。"
    )
    missing_trades = unavailable(
        "尚无可核对的完整开平仓、费用及入场风险记录，不能计算单笔净损益和净 R。"
    )
    if view == "account":
        equity = pd.DataFrame(
            [
                {
                    "date": pd.Timestamp(row["at"]).tz_convert(timezone),
                    "balance": performance["initial_equity"]
                    * (1 + row["return_percent"] / 100),
                }
                for row in performance["points"]
                if row["return_percent"] is not None
            ]
        )
        drawdowns = account_drawdown_events(equity, performance["initial_equity"])
        return {
            **base,
            "summary": {
                "observed_snapshot_count": len(snapshots),
                "return_verified": performance["return_verified"],
                "missing_sessions": performance["missing_sessions"],
            },
            "points": [],
            "drawdown_events": drawdowns.to_dict("records"),
            "monthly_results": [],
            "evaluation_periods": {},
            "capabilities": {
                "account_path": {"status": "generated", "reason": None},
                "monthly_results": missing_daily,
                "gross_path": missing_daily,
            },
        }
    if view == "trade-performance":
        return {
            **base,
            "summary": None,
            "distribution_status": missing_trades,
            "net_r_distribution": [],
            "rolling_status": missing_trades,
            "rolling_edge": [],
            "exit_reasons": [],
            "symbol_contributions": [],
            "capabilities": {"trade_edge": missing_trades},
        }
    if view == "trades":
        return {
            **base,
            "summary": None,
            "items": [],
            "total": 0,
            "price_context": missing_trades,
            "capabilities": {"trade_edge": missing_trades},
        }
    if view != "risk":
        raise ValueError("交易诊断视图无效")
    daily: dict[str, dict[str, Any]] = {}
    for row in snapshots:
        if datetime.fromisoformat(row["at"]) < datetime.fromisoformat(
            performance["period_start"]
        ):
            continue
        daily[session_date(row["at"], calendar, timezone)] = row
    activity = []
    for day, row in sorted(daily.items()):
        weights = [position_risk_weight(position) for position in row["positions"]]
        if not row["account"].get("positions_complete") or any(
            w is None for w in weights
        ):
            continue
        activity.append(
            {
                "date": day,
                "gross_exposure_percent": sum(abs(w) for w in weights),
                "net_exposure_percent": sum(weights),
                "active_positions": sum(w != 0 for w in weights),
                "largest_position_percent": max([abs(w) for w in weights], default=0),
                "turnover_ratio_percent": None,
            }
        )
    missing_risk = unavailable("实际账户持仓缺少可核对的逐只估值或期货名义敞口。")
    return {
        **base,
        "summary": {
            "maximum_gross_exposure_percent": max(
                r["gross_exposure_percent"] for r in activity
            ),
            "maximum_active_positions": max(r["active_positions"] for r in activity),
            "maximum_single_position_percent": max(
                r["largest_position_percent"] for r in activity
            ),
            "average_daily_turnover_percent": None,
        }
        if activity
        else None,
        "highest_risk_days": sorted(
            activity, key=lambda r: r["gross_exposure_percent"], reverse=True
        )[:20],
        "sector_status": unavailable("账户底仓尚无统一行业风险归属。"),
        "sector_risk": [],
        "execution_quality": unavailable(
            "缺少逐笔参考价格与完整成交配对，执行偏差尚不可计算。"
        ),
        "liquidity_capacity": unavailable(
            "缺少账户全部证券的同口径成交量与参与率记录。"
        ),
        "capabilities": {
            "risk_activity": {"status": "generated", "reason": None}
            if activity
            else missing_risk
        },
    }
