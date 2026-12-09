"""从标准回测工件计算供人类和 Agent 共同阅读的 Run 诊断表。

本模块只做确定性统计，不读取 Registry、网络或文件系统，也不负责绘图。调用方先
校验 Run 工件，再传入账户、成交、持仓和可选交易生命周期表；返回的每项图形数据
均保留为 DataFrame，便于 PNG、前端和逐值复核共享同一计算口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from qrs.analytics.performance import daily_turnover_ratios


@dataclass
class RunDiagnosticResult:
    """保存公共诊断摘要和各张图对应的精确数值表。"""

    summary: dict[str, Any]
    account_daily: pd.DataFrame
    drawdown_events: pd.DataFrame
    monthly_results: pd.DataFrame
    trade_outcomes: pd.DataFrame
    rolling_edge: pd.DataFrame
    symbol_contributions: pd.DataFrame
    risk_activity: pd.DataFrame
    activity_daily: pd.DataFrame


def _require_columns(frame: pd.DataFrame, required: set[str], name: str) -> None:
    """拒绝缺少必需字段的输入表。"""
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"{name} 缺少字段: {missing}")


def _finite(series: pd.Series, name: str) -> pd.Series:
    """严格转换数值列并拒绝非有限值。"""
    values = pd.to_numeric(series, errors="raise").astype(float)
    if not np.isfinite(values).all():
        raise ValueError(f"{name} 包含非有限值")
    return values


def _account_tables(
    metrics: dict[str, Any], equity: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """生成逐日账户、月度损益和账户摘要。"""
    required = {
        "date",
        "balance",
        "total_pnl",
        "net_pnl",
        "commission",
        "slippage",
        "turnover",
    }
    _require_columns(equity, required, "equity.parquet")
    if equity.empty:
        raise ValueError("equity.parquet 不能为空")
    capital = float(metrics["capital"])
    if not np.isfinite(capital) or capital <= 0:
        raise ValueError("metrics.capital 必须是正有限数")
    frame = equity.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    if frame["date"].duplicated().any():
        raise ValueError("equity.parquet 含重复日期")
    frame = frame.sort_values("date").reset_index(drop=True)
    for column in required - {"date"}:
        frame[column] = _finite(frame[column], f"equity.{column}")
    if (frame["balance"] <= 0).any():
        raise ValueError("账户权益必须始终为正")
    frame["transaction_cost"] = frame["commission"] + frame["slippage"]
    frame["gross_balance"] = capital + frame["total_pnl"].cumsum()
    if (frame["gross_balance"] <= 0).any():
        raise ValueError("扣费前账户权益必须始终为正")
    frame["net_index"] = frame["balance"] / capital * 100.0
    frame["gross_index"] = frame["gross_balance"] / capital * 100.0
    net_peaks = frame["balance"].cummax().clip(lower=capital)
    gross_peaks = frame["gross_balance"].cummax().clip(lower=capital)
    frame["net_drawdown_percent"] = (frame["balance"] / net_peaks - 1.0) * 100.0
    frame["gross_drawdown_percent"] = (
        frame["gross_balance"] / gross_peaks - 1.0
    ) * 100.0
    frame["cumulative_gross_pnl"] = frame["total_pnl"].cumsum()
    frame["cumulative_cost"] = frame["transaction_cost"].cumsum()
    frame["cumulative_net_pnl"] = frame["net_pnl"].cumsum()
    frame["turnover_ratio_percent"] = daily_turnover_ratios(frame, capital) * 100.0
    monthly = (
        frame.assign(month=frame["date"].dt.to_period("M").astype(str))
        .groupby("month", as_index=False, sort=True)
        .agg(
            gross_pnl=("total_pnl", "sum"),
            transaction_cost=("transaction_cost", "sum"),
            net_pnl=("net_pnl", "sum"),
            turnover=("turnover", "sum"),
            trade_count=("trade_count", "sum")
            if "trade_count" in frame.columns
            else ("turnover", "size"),
        )
    )
    worst_index = int(frame["net_drawdown_percent"].idxmin())
    worst_month = monthly.loc[monthly["net_pnl"].idxmin()]
    best_month = monthly.loc[monthly["net_pnl"].idxmax()]
    summary = {
        "start": frame["date"].iloc[0].date().isoformat(),
        "end": frame["date"].iloc[-1].date().isoformat(),
        "trading_days": len(frame),
        "capital": capital,
        "ending_balance": float(frame["balance"].iloc[-1]),
        "net_total_return_percent": float(
            (frame["balance"].iloc[-1] / capital - 1.0) * 100.0
        ),
        "gross_total_return_percent": float(
            (frame["gross_balance"].iloc[-1] / capital - 1.0) * 100.0
        ),
        "total_transaction_cost": float(frame["transaction_cost"].sum()),
        "cost_over_capital_percent": float(
            frame["transaction_cost"].sum() / capital * 100.0
        ),
        "max_drawdown_percent": float(frame["net_drawdown_percent"].min()),
        "max_drawdown_date": pd.Timestamp(str(frame.loc[worst_index, "date"]))
        .date()
        .isoformat(),
        "best_month": str(best_month["month"]),
        "best_month_net_pnl": float(best_month["net_pnl"]),
        "worst_month": str(worst_month["month"]),
        "worst_month_net_pnl": float(worst_month["net_pnl"]),
    }
    peak_index = int(frame.loc[:worst_index, "balance"].idxmax())
    peak_balance = max(float(frame.loc[peak_index, "balance"]), capital)
    trough_balance = float(frame.loc[worst_index, "balance"])
    drawdown_amount = peak_balance - trough_balance
    summary.update(
        {
            "max_drawdown_start": frame.loc[peak_index, "date"].date().isoformat(),
            "max_drawdown_peak_balance": peak_balance,
            "max_drawdown_trough_balance": trough_balance,
            "max_drawdown_amount": drawdown_amount,
            "profit_giveback_percent": (
                drawdown_amount / (peak_balance - capital) * 100.0
                if peak_balance > capital
                else None
            ),
        }
    )
    return frame, account_drawdown_events(frame, capital), monthly, summary


def account_drawdown_events(frame: pd.DataFrame, capital: float) -> pd.DataFrame:
    """从账户权益识别互不重叠的回撤事件，并保留未恢复状态。"""
    events: list[dict[str, Any]] = []
    peak_value = capital
    peak_date = pd.Timestamp(frame["date"].iloc[0])
    active: dict[str, Any] | None = None
    for row in frame[["date", "balance"]].itertuples(index=False):
        date = pd.Timestamp(row.date)
        balance = float(row.balance)
        if balance >= peak_value:
            if active is not None:
                active["recovery_date"] = date.date().isoformat()
                active["duration_days"] = (date - active["start_timestamp"]).days
                events.append(active)
                active = None
            peak_value = balance
            peak_date = date
            continue
        drawdown = (balance / peak_value - 1.0) * 100.0
        if active is None:
            active = {
                "start": peak_date.date().isoformat(),
                "start_timestamp": peak_date,
                "trough": date.date().isoformat(),
                "recovery_date": None,
                "depth_percent": drawdown,
                "duration_days": None,
            }
        elif drawdown < float(active["depth_percent"]):
            active["trough"] = date.date().isoformat()
            active["depth_percent"] = drawdown
    if active is not None:
        active["duration_days"] = (
            pd.Timestamp(frame["date"].iloc[-1]) - active["start_timestamp"]
        ).days
        events.append(active)
    for event in events:
        event.pop("start_timestamp")
    if not events:
        return pd.DataFrame(
            columns=[
                "start",
                "trough",
                "recovery_date",
                "depth_percent",
                "duration_days",
            ]
        )
    return (
        pd.DataFrame(events)
        .sort_values(["depth_percent", "start"], ascending=[True, True])
        .reset_index(drop=True)
    )


def analyze_account_diagnostics(
    metrics: dict[str, Any], equity: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """只从账户事实计算默认页面所需的路径、回撤事件和月度表。"""
    return _account_tables(metrics, equity)


def _trade_costs(
    trades: pd.DataFrame,
    commission_rate: float,
    slippage: float,
    contract_size: float,
) -> pd.DataFrame:
    """按交易生命周期汇总实际配置对应的佣金和滑点。"""
    required = {"candidate_id", "price", "volume", "reason"}
    _require_columns(trades, required, "trades.parquet")
    fills = trades.copy()
    fills["price"] = _finite(fills["price"], "trades.price")
    fills["volume"] = _finite(fills["volume"], "trades.volume")
    fills["fill_cost"] = (
        fills["price"].abs() * fills["volume"] * contract_size * commission_rate
        + fills["volume"] * contract_size * slippage
    )
    grouped = fills.groupby("candidate_id", as_index=False, sort=False).agg(
        transaction_cost=("fill_cost", "sum"),
        fill_count=("candidate_id", "size"),
    )
    entries = fills.loc[fills["reason"].eq("entry")].copy()
    if entries["candidate_id"].duplicated().any():
        raise ValueError("一个交易生命周期包含多次 entry 成交")
    if "initial_risk_per_share" in entries.columns:
        entries["initial_risk_amount"] = (
            _finite(entries["initial_risk_per_share"], "initial_risk_per_share")
            * entries["volume"]
            * contract_size
        )
    else:
        entries["initial_risk_amount"] = np.nan
    entry_values = entries[["candidate_id", "price", "initial_risk_amount"]].rename(
        columns={"price": "entry_price"}
    )
    exits = fills.loc[~fills["reason"].eq("entry")].copy()
    exits["weighted_exit"] = exits["price"] * exits["volume"]
    exit_values = exits.groupby("candidate_id", as_index=False, sort=False).agg(
        weighted_exit=("weighted_exit", "sum"),
        exit_volume=("volume", "sum"),
    )
    exit_values["exit_price"] = (
        exit_values["weighted_exit"] / exit_values["exit_volume"]
    )
    return grouped.merge(
        entry_values,
        on="candidate_id",
        how="left",
        validate="one_to_one",
    ).merge(
        exit_values[["candidate_id", "exit_price"]],
        on="candidate_id",
        how="left",
        validate="one_to_one",
    )


def _longest_loss_streak(values: pd.Series) -> int:
    """计算按退出顺序排列的最长连续净亏损笔数。"""
    longest = 0
    current = 0
    for value in values:
        if float(value) < 0:
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def _trade_tables(
    metrics: dict[str, Any],
    trades: pd.DataFrame,
    outcomes: pd.DataFrame | None,
    commission_rate: float,
    slippage: float,
    contract_size: float,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, Any] | None]:
    """规范交易生命周期并生成滚动优势与标的贡献表。"""
    empty = pd.DataFrame()
    if outcomes is None or outcomes.empty:
        return empty, empty, empty, None
    required = {"vt_symbol", "entry_at", "exit_at", "gross_pnl", "gross_r"}
    _require_columns(outcomes, required, "trade_outcomes.parquet")
    frame = outcomes.copy()
    if "outcome_id" not in frame.columns:
        if "candidate_id" not in frame.columns:
            raise ValueError("交易生命周期缺少 outcome_id 或 candidate_id")
        frame["outcome_id"] = frame["candidate_id"].astype(str)
    if "candidate_id" not in frame.columns:
        frame["candidate_id"] = frame["outcome_id"].astype(str)
    if frame["outcome_id"].duplicated().any():
        raise ValueError("交易生命周期 outcome_id 必须唯一")
    if "exit_reason" not in frame.columns:
        if "final_exit_reason" not in frame.columns:
            raise ValueError("交易生命周期缺少 exit_reason")
        frame["exit_reason"] = frame["final_exit_reason"].astype(str)
    frame["entry_at"] = pd.to_datetime(frame["entry_at"], utc=True, errors="raise")
    frame["exit_at"] = pd.to_datetime(frame["exit_at"], utc=True, errors="raise")
    if (frame["exit_at"] < frame["entry_at"]).any():
        raise ValueError("交易生命周期退出时刻早于入场时刻")
    for column in ("gross_pnl", "gross_r"):
        frame[column] = _finite(frame[column], f"outcomes.{column}")
    costs = _trade_costs(trades, commission_rate, slippage, contract_size).rename(
        columns={
            "transaction_cost": "transaction_cost_calculated",
            "initial_risk_amount": "initial_risk_amount_calculated",
            "entry_price": "entry_price_calculated",
            "exit_price": "exit_price_calculated",
        }
    )
    frame = frame.merge(
        costs,
        on="candidate_id",
        how="left",
        validate="one_to_one",
    )
    if frame["transaction_cost_calculated"].isna().any():
        missing = frame.loc[
            frame["transaction_cost_calculated"].isna(), "candidate_id"
        ].astype(str)
        raise ValueError(f"交易生命周期无法匹配成交成本: {missing.head(5).tolist()}")
    if "transaction_cost" in outcomes.columns:
        declared = _finite(frame["transaction_cost"], "outcomes.transaction_cost")
        calculated_cost = _finite(
            frame["transaction_cost_calculated"], "calculated_transaction_cost"
        )
        if not np.allclose(declared, calculated_cost, rtol=0, atol=1e-6):
            raise ValueError("交易生命周期成本与冻结成交配置不一致")
    frame["transaction_cost"] = frame["transaction_cost_calculated"]
    frame = frame.drop(columns=["transaction_cost_calculated"])
    for column in ("entry_price", "exit_price"):
        calculated_column = f"{column}_calculated"
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce").fillna(
                pd.to_numeric(frame[calculated_column], errors="coerce")
            )
        else:
            frame[column] = pd.to_numeric(frame[calculated_column], errors="coerce")
        frame = frame.drop(columns=[calculated_column])
    frame["net_pnl"] = frame["gross_pnl"] - frame["transaction_cost"]
    if "initial_risk_amount" in frame.columns:
        risk = pd.to_numeric(frame["initial_risk_amount"], errors="coerce")
        calculated_risk = pd.to_numeric(
            frame["initial_risk_amount_calculated"], errors="coerce"
        )
        risk = risk.fillna(calculated_risk)
    else:
        risk = pd.to_numeric(frame["initial_risk_amount_calculated"], errors="coerce")
    if risk.isna().any() or (risk <= 0).any() or not np.isfinite(risk).all():
        raise ValueError("交易生命周期缺少正的初始风险金额")
    frame["initial_risk_amount"] = risk.astype(float)
    frame = frame.drop(columns=["initial_risk_amount_calculated"], errors="ignore")
    frame["net_r"] = frame["net_pnl"] / frame["initial_risk_amount"]
    frame["transaction_cost_r"] = (
        frame["transaction_cost"] / frame["initial_risk_amount"]
    )
    frame["holding_hours"] = (
        frame["exit_at"] - frame["entry_at"]
    ).dt.total_seconds() / 3600.0
    frame = frame.sort_values(["exit_at", "outcome_id"]).reset_index(drop=True)
    window = 20
    rolling = frame[["exit_at", "outcome_id", "net_pnl", "net_r"]].copy()
    rolling["rolling_trade_count"] = (
        pd.Series(1.0, index=rolling.index).rolling(window, min_periods=window).sum()
    )
    rolling["rolling_win_rate"] = (
        frame["net_pnl"].gt(0).astype(float).rolling(window, min_periods=window).mean()
    )
    rolling["rolling_mean_net_r"] = (
        frame["net_r"].rolling(window, min_periods=window).mean()
    )
    rolling["rolling_net_pnl"] = (
        frame["net_pnl"].rolling(window, min_periods=window).sum()
    )
    rolling = rolling.dropna().reset_index(drop=True)
    contributions = (
        frame.groupby("vt_symbol", as_index=False, sort=True)
        .agg(
            trade_count=("outcome_id", "size"),
            gross_pnl=("gross_pnl", "sum"),
            transaction_cost=("transaction_cost", "sum"),
            net_pnl=("net_pnl", "sum"),
            mean_net_r=("net_r", "mean"),
            win_rate=("net_pnl", lambda values: float((values > 0).mean())),
        )
        .sort_values(["net_pnl", "vt_symbol"])
        .reset_index(drop=True)
    )
    positive = frame.loc[frame["net_pnl"] > 0, "net_pnl"]
    negative = frame.loc[frame["net_pnl"] < 0, "net_pnl"]
    profit_factor = (
        float(positive.sum() / abs(negative.sum())) if len(negative) else None
    )
    total_cost = float(metrics.get("total_transaction_cost", 0.0))
    summary = {
        "completed_trade_count": len(frame),
        "net_win_rate": float(frame["net_pnl"].gt(0).mean()),
        "mean_gross_r": float(frame["gross_r"].mean()),
        "mean_net_r": float(frame["net_r"].mean()),
        "median_net_r": float(frame["net_r"].median()),
        "median_initial_risk_amount": float(frame["initial_risk_amount"].median()),
        "median_transaction_cost_r": float(frame["transaction_cost_r"].median()),
        "p90_transaction_cost_r": float(frame["transaction_cost_r"].quantile(0.90)),
        "cost_at_least_half_r_fraction": float(
            frame["transaction_cost_r"].ge(0.5).mean()
        ),
        "profit_factor": profit_factor,
        "longest_net_loss_streak": _longest_loss_streak(frame["net_pnl"]),
        "gross_pnl": float(frame["gross_pnl"].sum()),
        "transaction_cost": float(frame["transaction_cost"].sum()),
        "net_pnl": float(frame["net_pnl"].sum()),
        "outcome_cost_coverage_percent": (
            float(frame["transaction_cost"].sum() / total_cost * 100.0)
            if total_cost > 0
            else None
        ),
        "exit_reasons": {
            str(key): int(value)
            for key, value in frame["exit_reason"].value_counts().sort_index().items()
        },
    }
    ranked = contributions.sort_values(
        ["net_pnl", "vt_symbol"], ascending=[False, True]
    ).reset_index(drop=True)
    if not ranked.empty:
        summary["contribution_concentration"] = {
            "top_symbol": str(ranked.iloc[0]["vt_symbol"]),
            "top_symbol_net_pnl": float(ranked.iloc[0]["net_pnl"]),
            "net_pnl_excluding_top_symbol": float(ranked.iloc[1:]["net_pnl"].sum()),
            "top_three_net_pnl": float(ranked.head(3)["net_pnl"].sum()),
            "net_pnl_excluding_top_three": float(ranked.iloc[3:]["net_pnl"].sum()),
        }
    return frame, rolling, contributions, summary


def _activity_table(
    metrics: dict[str, Any],
    account: pd.DataFrame,
    risk: pd.DataFrame,
    candidates: pd.DataFrame | None,
    signals: pd.DataFrame | None,
    outcomes: pd.DataFrame | None,
) -> tuple[pd.DataFrame, dict[str, Any] | None]:
    """生成每日策略活动漏斗和数据余量边界。"""
    if candidates is None or candidates.empty:
        return pd.DataFrame(), None
    _require_columns(candidates, {"signal_at", "candidate_id"}, "candidates.parquet")
    frame = account[["date"]].copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="raise").dt.normalize()

    candidate_rows = candidates.copy()
    candidate_rows["signal_at"] = pd.to_datetime(
        candidate_rows["signal_at"], utc=True, errors="raise"
    )
    candidate_rows["date"] = (
        candidate_rows["signal_at"].dt.tz_convert(None).dt.normalize()
    )
    candidate_counts = candidate_rows.groupby("date").size().rename("candidate_count")
    frame = frame.merge(candidate_counts, on="date", how="left")

    rejection_counts: dict[str, int] = {}
    if signals is not None and not signals.empty:
        _require_columns(
            signals,
            {"candidate_id", "datetime", "decision"},
            "signals.parquet",
        )
        signal_events = signals.copy()
        signal_events["datetime"] = pd.to_datetime(
            signal_events["datetime"], utc=True, errors="raise"
        )
        signal_events["event_order"] = np.arange(len(signal_events))
        signal_rows = (
            signal_events.sort_values(
                ["candidate_id", "datetime", "event_order"], kind="stable"
            )
            .groupby("candidate_id", as_index=False, sort=False)
            .tail(1)
            .copy()
        )
        signal_rows["date"] = signal_rows["datetime"].dt.tz_convert(None).dt.normalize()
        signal_rows["accepted"] = signal_rows["decision"].eq("accepted")
        daily_signals = signal_rows.groupby("date", as_index=False).agg(
            accepted_signal_count=("accepted", "sum"),
            signal_decision_count=("decision", "size"),
        )
        daily_signals["rejected_signal_count"] = (
            daily_signals["signal_decision_count"]
            - daily_signals["accepted_signal_count"]
        )
        frame = frame.merge(daily_signals, on="date", how="left")
        rejected = signal_rows.loc[~signal_rows["accepted"], "decision"]
        rejection_counts = {
            str(key): int(value)
            for key, value in rejected.value_counts().sort_index().items()
        }
        accepted_times = signal_rows.loc[signal_rows["accepted"], "datetime"]
        last_accepted = (
            accepted_times.max().isoformat() if not accepted_times.empty else None
        )
    else:
        last_accepted = None

    last_entry = None
    last_exit = None
    if outcomes is not None and not outcomes.empty:
        _require_columns(outcomes, {"entry_at", "exit_at"}, "trade_outcomes.parquet")
        outcome_rows = outcomes.copy()
        for column in ("entry_at", "exit_at"):
            outcome_rows[column] = pd.to_datetime(
                outcome_rows[column], utc=True, errors="raise"
            )
        for column, output in (("entry_at", "entry_count"), ("exit_at", "exit_count")):
            counts = (
                outcome_rows[column]
                .dt.tz_convert(None)
                .dt.normalize()
                .value_counts()
                .rename_axis("date")
                .rename(output)
            )
            frame = frame.merge(counts, on="date", how="left")
        last_entry = outcome_rows["entry_at"].max().isoformat()
        last_exit = outcome_rows["exit_at"].max().isoformat()

    if not risk.empty:
        frame = frame.merge(
            risk[["date", "active_positions"]],
            on="date",
            how="left",
            validate="one_to_one",
        )
    count_columns = [
        "candidate_count",
        "accepted_signal_count",
        "signal_decision_count",
        "rejected_signal_count",
        "entry_count",
        "exit_count",
        "active_positions",
    ]
    for column in count_columns:
        if column not in frame:
            frame[column] = 0
        frame[column] = frame[column].fillna(0).astype(int)

    runway_rejected = int(metrics.get("data_runway_rejected_candidate_count", 0))
    last_candidate = candidate_rows["signal_at"].max()
    coverage_status = metrics.get("candidate_coverage_status")
    if coverage_status is None:
        coverage_status = (
            "truncated_by_data_runway" if runway_rejected > 0 else "complete"
        )
    summary = {
        "coverage_status": str(coverage_status),
        "data_runway_rejected_candidate_count": runway_rejected,
        "first_candidate_at": metrics.get("first_candidate_at")
        or candidate_rows["signal_at"].min().isoformat(),
        "last_candidate_at": metrics.get("last_candidate_at")
        or last_candidate.isoformat(),
        "last_accepted_signal_at": last_accepted,
        "last_entry_at": metrics.get("last_entry_at") or last_entry,
        "last_exit_at": metrics.get("last_exit_at") or last_exit,
        "last_data_session": metrics.get("last_data_session"),
        "open_trade_count": int(metrics.get("open_trade_count", 0)),
        "rejection_reason_counts": rejection_counts,
    }
    return frame.sort_values("date").reset_index(drop=True), summary


def _risk_table(
    equity: pd.DataFrame, positions: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, Any] | None]:
    """从每日持仓计算实际毛净敞口、持仓数量和集中度。"""
    if positions.empty:
        return pd.DataFrame(), None
    required = {"date", "vt_symbol", "position", "market_value"}
    _require_columns(positions, required, "positions.parquet")
    frame = positions.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    frame["market_value"] = _finite(frame["market_value"], "positions.market_value")
    frame["position"] = _finite(frame["position"], "positions.position")
    frame["absolute_market_value"] = frame["market_value"].abs()
    frame["is_active"] = frame["position"].abs() > 1e-12
    grouped = frame.groupby("date", as_index=False, sort=True).agg(
        gross_market_value=("absolute_market_value", "sum"),
        net_market_value=("market_value", "sum"),
        active_positions=("is_active", "sum"),
        largest_position_value=("absolute_market_value", "max"),
    )
    account = equity[["date", "balance", "turnover_ratio_percent"]].copy()
    account["date"] = pd.to_datetime(account["date"], errors="raise")
    grouped = grouped.merge(account, on="date", how="right", validate="one_to_one")
    for column in (
        "gross_market_value",
        "net_market_value",
        "active_positions",
        "largest_position_value",
    ):
        grouped[column] = grouped[column].fillna(0.0)
    grouped["gross_exposure_percent"] = (
        grouped["gross_market_value"] / grouped["balance"] * 100.0
    )
    grouped["net_exposure_percent"] = (
        grouped["net_market_value"] / grouped["balance"] * 100.0
    )
    grouped["largest_position_percent"] = (
        grouped["largest_position_value"] / grouped["balance"] * 100.0
    )
    active_days = grouped.loc[grouped["active_positions"].gt(0)]
    summary = {
        "average_gross_exposure_percent": float(
            grouped["gross_exposure_percent"].mean()
        ),
        "median_gross_exposure_percent": float(
            grouped["gross_exposure_percent"].median()
        ),
        "average_active_day_gross_exposure_percent": (
            float(active_days["gross_exposure_percent"].mean())
            if not active_days.empty
            else 0.0
        ),
        "invested_day_fraction": float(grouped["active_positions"].gt(0).mean()),
        "maximum_gross_exposure_percent": float(
            grouped["gross_exposure_percent"].max()
        ),
        "maximum_active_positions": int(grouped["active_positions"].max()),
        "maximum_single_position_percent": float(
            grouped["largest_position_percent"].max()
        ),
        "average_daily_turnover_percent": float(
            grouped["turnover_ratio_percent"].mean()
        ),
    }
    return grouped, summary


def analyze_run_diagnostics(
    metrics: dict[str, Any],
    equity: pd.DataFrame,
    trades: pd.DataFrame,
    positions: pd.DataFrame,
    outcomes: pd.DataFrame | None,
    *,
    commission_rate: float,
    slippage: float,
    contract_size: float,
    candidates: pd.DataFrame | None = None,
    signals: pd.DataFrame | None = None,
) -> RunDiagnosticResult:
    """计算一份回测 Run 的公共账户、交易优势和风险诊断。"""
    for name, value in {
        "commission_rate": commission_rate,
        "slippage": slippage,
        "contract_size": contract_size,
    }.items():
        if (
            not np.isfinite(value)
            or value < 0
            or (name == "contract_size" and value <= 0)
        ):
            raise ValueError(f"{name} 配置无效")
    account, drawdowns, monthly, account_summary = _account_tables(metrics, equity)
    normalized, rolling, contributions, trade_summary = _trade_tables(
        metrics,
        trades,
        outcomes,
        commission_rate,
        slippage,
        contract_size,
    )
    risk, risk_summary = _risk_table(account, positions)
    activity, activity_summary = _activity_table(
        metrics,
        account,
        risk,
        candidates,
        signals,
        normalized if not normalized.empty else outcomes,
    )
    capabilities = {
        "account": {"status": "generated", "reason": None},
        "trade_edge": {
            "status": "generated" if trade_summary is not None else "unavailable",
            "reason": None
            if trade_summary is not None
            else "Run 没有标准交易生命周期工件",
        },
        "risk_activity": {
            "status": "generated" if risk_summary is not None else "unavailable",
            "reason": None if risk_summary is not None else "Run 没有每日持仓事实",
        },
        "strategy_activity": {
            "status": "generated" if activity_summary is not None else "unavailable",
            "reason": (
                None
                if activity_summary is not None
                else "Run 没有候选工件，无法判断无交易区间的原因"
            ),
        },
    }
    return RunDiagnosticResult(
        summary={
            "schema_version": "1.0",
            "capabilities": capabilities,
            "account": account_summary,
            "trade_edge": trade_summary,
            "risk_activity": risk_summary,
            "strategy_activity": activity_summary,
        },
        account_daily=account,
        drawdown_events=drawdowns,
        monthly_results=monthly,
        trade_outcomes=normalized,
        rolling_edge=rolling,
        symbol_contributions=contributions,
        risk_activity=risk,
        activity_daily=activity,
    )
