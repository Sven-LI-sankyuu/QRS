"""保存跨回测引擎的已核验结果视图，交易明细独立存储以供分页。"""

import json
from typing import Any, cast

import numpy as np
import pandas as pd

from qrs.analytics.performance import daily_turnover_ratios
from qrs.analytics.run_diagnostics import (
    analyze_account_diagnostics,
    analyze_run_diagnostics,
)
from qrs.io import write_json


def frame_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """把诊断表稳定转换为无 NumPy 标量和无 NaN 的 JSON 记录。"""
    if frame.empty:
        return []
    return cast(
        list[dict[str, Any]],
        json.loads(frame.to_json(orient="records", date_format="iso")),
    )


def portfolio_metadata(contract, *, sampled, weights, orders) -> dict[str, Any]:
    """声明原生冻结工件能够提供的能力。"""
    return {
        "engine_id": "vnpy",
        "name": "VN.py",
        "evidence_tier": "reconciled_daily_equity" if sampled else "unobserved",
        "capabilities": {
            "has_daily_equity": sampled,
            "has_daily_cost_breakdown": sampled,
            "has_portfolio_weights": weights,
            "has_intraday_orders": orders,
            "has_tick_drawdown": False,
            "curve_basis": "daily_equity",
            "rehydratable": True,
            "cost_attribution": "full",
            "available_metrics_only": False,
        },
        "configuration": [],
        "extra_metrics": [],
        "notes": [],
        "comparison": {
            "cost_model": {
                "cost": contract.cost.model_dump(mode="json")
                if contract.cost
                else None,
                "execution": contract.execution.model_dump(mode="json")
                if contract.execution
                else None,
            },
            "performance": contract.performance.model_dump(mode="json")
            if contract.performance
            else None,
            "evidence_tier": "reconciled_daily_equity" if sampled else "unobserved",
        },
        "comparison_warnings": [],
    }


def detail_view(result, run_path, run_id, view):
    """从撮合引擎的成交、敞口和成本事实生成统一诊断。"""
    base = {
        "schema_version": "1.0",
        "run_id": run_id,
        "view": view,
        "capabilities": result.summary["capabilities"],
    }
    if view == "trade-performance":
        outcomes = result.trade_outcomes
        trade_count = len(outcomes)
        distribution: list[dict[str, Any]] = []
        if trade_count >= 20:
            values = pd.to_numeric(outcomes["net_r"], errors="raise").to_numpy()
            lower = float(values.min())
            upper = float(values.max())
            if np.isclose(lower, upper):
                lower -= 0.5
                upper += 0.5
            counts, edges = np.histogram(values, bins=12, range=(lower, upper))
            distribution = [
                {
                    "lower": float(left),
                    "upper": float(right),
                    "count": int(count),
                }
                for left, right, count in zip(
                    edges[:-1], edges[1:], counts, strict=True
                )
            ]
        exit_reasons = pd.DataFrame()
        if not outcomes.empty:
            exit_reasons = outcomes.groupby(
                "exit_reason", as_index=False, sort=True
            ).agg(
                trade_count=("outcome_id", "size"),
                net_pnl=("net_pnl", "sum"),
                mean_net_r=("net_r", "mean"),
                win_rate=("net_pnl", lambda values: float((values > 0).mean())),
            )
        return {
            **base,
            "summary": result.summary["trade_edge"],
            "distribution_status": {
                "status": "generated" if distribution else "unavailable",
                "reason": None if distribution else "净 R 分布至少需要 20 笔完整交易",
            },
            "net_r_distribution": distribution,
            "rolling_status": {
                "status": "generated"
                if trade_count >= 40 and not result.rolling_edge.empty
                else "unavailable",
                "reason": None
                if trade_count >= 40 and not result.rolling_edge.empty
                else "滚动优势图至少需要 40 笔完整交易",
            },
            "rolling_edge": frame_records(result.rolling_edge)
            if trade_count >= 40
            else [],
            "exit_reasons": frame_records(exit_reasons),
            "symbol_contributions": frame_records(result.symbol_contributions),
        }
    if view == "risk":
        activity = result.risk_activity
        highest: list[dict[str, Any]] = []
        if not activity.empty:
            ranked = activity.assign(
                risk_rank=activity[
                    [
                        "gross_exposure_percent",
                        "largest_position_percent",
                        "turnover_ratio_percent",
                    ]
                ].max(axis=1)
            ).nlargest(10, "risk_rank")
            highest = frame_records(ranked.drop(columns="risk_rank"))
        sector_path = run_path / "sector_exposure.parquet"
        sectors = (
            pd.read_parquet(sector_path) if sector_path.is_file() else pd.DataFrame()
        )
        if not sectors.empty:
            rank_column = (
                "open_risk_fraction"
                if "open_risk_fraction" in sectors.columns
                else "market_value_fraction"
            )
            sectors = sectors.sort_values(rank_column, ascending=False).head(20)
        return {
            **base,
            "summary": result.summary["risk_activity"],
            "highest_risk_days": highest,
            "sector_status": {
                "status": "generated" if not sectors.empty else "unavailable",
                "reason": None if not sectors.empty else "Run 没有行业风险工件",
            },
            "sector_risk": frame_records(sectors),
            "execution_quality": {
                "status": "unavailable",
                "reason": "现有订单与成交工件尚无统一的决策至成交关联口径",
            },
            "liquidity_capacity": {
                "status": "unavailable",
                "reason": "Run 没有可与成交严格对齐的冻结市场成交额事实",
            },
        }
    return {
        **base,
        "summary": result.summary["trade_edge"],
        "items": frame_records(result.trade_outcomes),
        "total": len(result.trade_outcomes),
        "price_context": {
            "status": "unavailable",
            "reason": "Run 尚未保存可按交易身份定位的通用行情上下文",
        },
    }


def portfolio_account(run_id, metrics, equity):
    """在冻结账户权益上计算收益、回撤事件和月度统计。"""
    points, drawdowns, monthly, summary = analyze_account_diagnostics(metrics, equity)
    return {
        "schema_version": "1.0",
        "run_id": run_id,
        "view": "account",
        "capabilities": {"account": {"status": "generated", "reason": None}},
        "summary": summary,
        "points": frame_records(points),
        "drawdown_events": frame_records(drawdowns),
        "monthly_results": frame_records(monthly),
        "evaluation_periods": metrics.get("evaluation_periods", {}),
    }


def write_facts(
    directory,
    run_id,
    metadata,
    account,
    equity,
    details,
    *,
    catalog_benchmarks,
    activity=None,
):
    """汇总只读合同，同时记录可用视图；成交分页只从规范明细读取。"""
    trades = details.get("trades")
    if trades is not None:
        rows = trades.pop("items")
        pd.DataFrame(rows).to_parquet(directory / "closed-trades.parquet", index=False)
    write_json(
        directory / "backtest-facts.json",
        {
            "schema_version": "1",
            "run_id": run_id,
            "engine": metadata,
            "account": account,
            "equity": equity,
            "catalog_benchmarks": catalog_benchmarks,
            "activity": activity,
        },
    )
    if details:
        write_json(directory / "backtest-details.json", details)
    return [
        "backtest-facts.json",
        *(["backtest-details.json"] if details else []),
        *(["closed-trades.parquet"] if trades is not None else []),
    ]


def write_portfolio_facts(
    directory, record, metrics, result, compact, *, settings=None
):
    """撮合端提交规范账户与交易事实；紧凑归档的明细留待显式恢复。"""
    config = record.resolved_config
    from qrs.config import get_settings
    from qrs.data.research.input import frozen_feed_contract

    calendar, timezone = "XNYS", "America/New_York"
    if config.data.source_id == "data_feed":
        contract, _ = frozen_feed_contract(
            settings or get_settings(),
            f"{config.data.feed_id or config.data.dataset_id}@{config.data.revision}",
            require_research=False,
        )
        calendar, timezone = contract.calendar, contract.timezone
    frame = result.equity.copy()
    frame["turnover_ratio_percent"] = (
        daily_turnover_ratios(frame, float(metrics["capital"])) * 100
    )
    account = portfolio_account(record.run_id, metrics, frame)
    account["curve_basis"] = "daily_equity"
    details = {}
    if not compact:
        outcomes = result.extra_artifacts.get("trade_outcomes.parquet")
        if outcomes is None:
            outcomes = result.extra_artifacts.get("outcomes.parquet")
        analysis = analyze_run_diagnostics(
            metrics,
            result.equity,
            result.trades,
            result.positions,
            outcomes,
            commission_rate=config.cost.commission_rate,
            slippage=config.cost.slippage,
            contract_size=config.execution.contract_size,
        )
        details = {
            name: detail_view(analysis, directory, record.run_id, name)
            for name in ("trades", "trade-performance", "risk")
        }
    meta = portfolio_metadata(config, sampled=True, weights=True, orders=True)
    observations = result.extra_artifacts.get("intraday_equity.parquet")
    from qrs.strategy.query.market_review import has_intraday_observations

    meta["capabilities"]["has_intraday_equity"] = bool(
        not compact
        and observations is not None
        and has_intraday_observations(observations["at"], calendar, timezone)
    )
    return write_facts(
        directory,
        record.run_id,
        meta,
        account,
        frame_records(frame),
        details,
        catalog_benchmarks=True,
        activity={
            "schema_version": "1",
            "fills": "vnpy_execution",
            "calendar": calendar,
            "timezone": timezone,
            "scope": "single" if len(config.data.symbols) == 1 else "portfolio",
        },
    )
