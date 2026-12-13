"""只读投影规范回测包，日终主曲线独立于费用、换手与执行归因。"""

from pathlib import Path
from typing import Any

import pandas as pd

from qrs.analytics.run_diagnostics import account_drawdown_events
from qrs.io import read_json

COST_REASON = "规范包未提供完整逐日毛盈亏、佣金与滑点拆分。"


def capability_view(root: Path) -> dict[str, bool]:
    """按实际表和列声明能力，历史 v1.0 包采用相同只读投影。"""
    meta = read_json(root / "bundle_meta.json")
    daily = root / "daily_equity.parquet"
    costs = False
    if daily.is_file():
        frame = pd.read_parquet(daily)
        columns = {"total_pnl", "commission", "slippage", "net_pnl"}
        costs = columns <= set(frame) and frame[list(columns)].notna().all().all()
    return {
        "has_daily_equity": daily.is_file(),
        "has_daily_cost_breakdown": bool(costs),
        "has_portfolio_weights": (root / "weights.parquet").is_file()
        or (root / "daily_positions.parquet").is_file()
        or (
            meta["engine_id"] == "mt5"
            and any(item["role"] == "mt5_account" for item in meta["raw_files"])
        ),
        "has_intraday_orders": (root / "orders.parquet").is_file(),
        "has_tick_drawdown": meta["native_metrics"].get("tick_max_drawdown_percent")
        is not None,
    }


def account_view(root: Path, run_id: str) -> dict[str, Any]:
    """由已核验日终权益生成净收益与回撤，缺项保持空值并给出原因。"""
    meta = read_json(root / "bundle_meta.json")
    daily = pd.read_parquet(root / "daily_equity.parquet")
    capital = float(meta["initial_capital"])
    frame = daily.rename(columns={"session_date": "date", "equity": "balance"}).copy()
    frame["date"] = pd.to_datetime(frame["date"])
    frame["balance"] = pd.to_numeric(frame["balance"], errors="raise")
    peaks = frame["balance"].cummax().clip(lower=capital)
    frame["net_index"] = frame["balance"] / capital * 100
    frame["net_drawdown_percent"] = (frame["balance"] / peaks - 1) * 100
    frame["net_pnl"] = (
        frame["balance"].diff().fillna(frame["balance"].iloc[0] - capital)
    )
    capabilities = capability_view(root)
    for key in (
        "gross_index",
        "gross_drawdown_percent",
        "turnover_ratio_percent",
        "total_pnl",
        "transaction_cost",
    ):
        frame[key] = None
    if capabilities["has_daily_cost_breakdown"]:
        frame["total_pnl"] = pd.to_numeric(daily["total_pnl"], errors="raise")
        gross = capital + frame["total_pnl"].cumsum()
        frame["gross_index"] = gross / capital * 100
        frame["gross_drawdown_percent"] = (
            gross / gross.cummax().clip(lower=capital) - 1
        ) * 100
        frame["transaction_cost"] = daily["commission"].map(float) + daily[
            "slippage"
        ].map(float)
    monthly = []
    for month, rows in frame.groupby(frame["date"].dt.strftime("%Y-%m"), sort=True):
        monthly.append(
            {
                "month": month,
                "net_pnl": float(rows["net_pnl"].sum()),
                "gross_pnl": float(rows["total_pnl"].sum())
                if capabilities["has_daily_cost_breakdown"]
                else None,
                "transaction_cost": float(rows["transaction_cost"].sum())
                if capabilities["has_daily_cost_breakdown"]
                else None,
                "turnover": None,
                "trade_count": None,
            }
        )
    points = []
    for row in frame.to_dict(orient="records"):
        row["date"] = row["date"].date().isoformat()
        points.append(row)
    summary = {
        "capital": capital,
        "trading_days": len(frame),
        "start": points[0]["date"],
        "end": points[-1]["date"],
        "ending_balance": float(frame["balance"].iloc[-1]),
        "net_total_return_percent": float(frame["net_index"].iloc[-1] - 100),
        "max_drawdown_percent": float(frame["net_drawdown_percent"].min()),
    }
    result = {
        "schema_version": "1.1",
        "run_id": run_id,
        "view": "account",
        "curve_basis": "daily_equity",
        "evidence_tier": meta["evidence_tier"],
        "canonical_capabilities": capabilities,
        "capabilities": {"account": {"status": "generated", "reason": None}},
        "cost_breakdown_unavailable_reason": None
        if capabilities["has_daily_cost_breakdown"]
        else COST_REASON,
        "summary": summary,
        "points": points,
        "drawdown_events": account_drawdown_events(frame, capital).to_dict(
            orient="records"
        ),
        "monthly_results": monthly,
        "evaluation_periods": {},
    }
    if meta["engine_id"] == "mt5":
        from qrs.experiment.backtest.engines.mt5.to_bundle import observed_allocations

        raw = next(
            (item for item in meta["raw_files"] if item["role"] == "mt5_account"), None
        )
        if raw:
            result.update(
                observed_allocations((root / raw["path"]).read_bytes(), points)
            )
    return result


def trade_view(
    root: Path, run_id: str, view: str, offset: int, limit: int, *, paired_rows=None
) -> dict[str, Any]:
    """投影已验证成交与执行缺口，缺少风险路径时明确声明能力缺失。"""
    from qrs.analytics.trade_statistics import (
        _trade_performance,
        _trade_stats,
        unavailable,
    )

    frame = (
        pd.read_parquet(root / "trades.parquet") if paired_rows is None else paired_rows
    )
    trades = []
    for row in frame.to_dict(orient="records"):
        trades.append(
            {
                "outcome_id": row["trade_id"],
                "candidate_id": None,
                "vt_symbol": row["symbol"],
                "side": row["side"],
                "volume": float(row["quantity"]),
                "entry_at": row["entry_time"],
                "exit_at": row["exit_time"],
                "holding_hours": (
                    pd.Timestamp(row["exit_time"]) - pd.Timestamp(row["entry_time"])
                ).total_seconds()
                / 3600,
                "entry_price": float(row["entry_price"]),
                "exit_price": float(row["exit_price"]),
                "gross_pnl": float(row["gross_pnl"]),
                "net_pnl": float(row["net_pnl"]),
                "transaction_cost": float(row["gross_pnl"]) - float(row["net_pnl"]),
                "exit_reason": row["exit_reason"],
                "gross_r": None,
                "net_r": None,
            }
        )
    base = {"schema_version": "1.1", "run_id": run_id, "view": view, "capabilities": {}}
    missing = unavailable("规范包没有冻结逐日风险暴露及决策报价。")
    if view == "trade-performance":
        unit = "个闭合分片" if paired_rows is not None else "笔完整交易"
        return base | {
            "summary": _trade_stats(trades),
            **_trade_performance(trades, unit=unit),
        }
    if view == "trades":
        return base | {
            "summary": _trade_stats(trades),
            "items": trades[offset : offset + limit],
            "total": len(trades),
            "price_context": missing,
        }
    if view == "risk":
        return base | {
            "summary": None,
            "highest_risk_days": [],
            "sector_status": missing,
            "sector_risk": [],
            "execution_quality": missing,
            "liquidity_capacity": missing,
        }
    raise ValueError("未知规范诊断视图：" + view)


def bundle_metadata(root) -> dict[str, Any]:
    """冻结条件与实际能力同时公开供详情和对比消费。"""

    meta = read_json(root / "bundle_meta.json")
    capabilities = capability_view(root)
    return {
        "engine_id": meta["engine_id"],
        "name": meta["engine_id"],
        "evidence_tier": meta["evidence_tier"],
        "capabilities": capabilities
        | {
            "curve_basis": "daily_equity"
            if capabilities["has_daily_equity"]
            else "realized_balance",
            "rehydratable": False,
            "cost_attribution": "full"
            if capabilities["has_daily_cost_breakdown"]
            else "known_only",
            "available_metrics_only": True,
        },
        "configuration": [{"label": "原生任务", "value": meta["native_run_id"]}],
        "extra_metrics": [],
        "notes": [],
        "comparison": {
            "initial_capital": meta["initial_capital"],
            "currency": meta["currency"],
            "cost_model": meta["cost_model"],
            "performance": meta.get("performance"),
            "evidence_tier": meta["evidence_tier"],
        },
        "comparison_warnings": [],
    }


def write_bundle_facts(directory, root, run_id, verified):
    """将已完成原件核验的任意引擎标准包发布为公共结果合同。"""
    from qrs.experiment.artifacts.result_facts import write_facts

    meta = bundle_metadata(root)
    account = account_view(root, run_id) if verified.daily_equity is not None else None
    equity = (
        [
            {
                "date": p["date"],
                "balance": p["balance"],
                "ddpercent": p["net_drawdown_percent"],
                "turnover_ratio_percent": p["turnover_ratio_percent"],
            }
            for p in account["points"]
        ]
        if account
        else []
    )
    details = {
        view: trade_view(root, run_id, view, 0, len(verified.trades))
        for view in ("trades", "trade-performance", "risk")
    }
    return write_facts(
        directory, run_id, meta, account, equity, details, catalog_benchmarks=False
    )
