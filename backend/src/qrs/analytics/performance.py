"""从 VN.py 事实表生成公共绩效、基准与年度收益合同。

所有派生指标只读取 VN.py 生成的逐日账户和成交事实，计算公式与年化天数写入结果，
从而让 CLI、API 和前端共享相同含义。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from qrs.experiment.definition.contracts import EvaluationConfig


@dataclass(frozen=True)
class PerformanceResult:
    """保存扩展指标与可选基准时序。"""

    metrics: dict[str, Any]
    benchmark: pd.DataFrame


def anchor_equity_curve(equity: pd.DataFrame, capital: float) -> pd.DataFrame:
    """以初始资金为首个峰值，重建逐日收益和回撤字段。

    VN.py 的逐日统计从第一条日账本开始计算收益和历史峰值，因此首个交易日
    发生的损益不会进入收益率与回撤。平台在公共绩效入口用已冻结的初始资金
    补上这个边界，并保留账本中的成交额和损益事实。
    """
    required = {"date", "balance"}
    missing = sorted(required - set(equity.columns))
    if missing:
        raise ValueError(f"账户曲线缺少字段: {missing}")
    if equity.empty:
        raise ValueError("账户曲线不能为空")
    if not np.isfinite(capital) or capital <= 0:
        raise ValueError("账户曲线要求正初始资金")
    result = equity.copy()
    dates = pd.to_datetime(result["date"], errors="raise")
    if not dates.is_monotonic_increasing or dates.duplicated().any():
        raise RuntimeError("账户曲线日期必须严格递增且不重复")
    balances = pd.to_numeric(result["balance"], errors="raise")
    if not np.isfinite(balances).all() or (balances <= 0).any():
        raise RuntimeError("账户曲线包含非有限值或非正余额")
    previous = balances.shift(1)
    previous.iloc[0] = capital
    result["return"] = np.log(balances / previous)
    peaks = balances.cummax().clip(lower=capital)
    result["highlevel"] = peaks
    result["drawdown"] = balances - peaks
    result["ddpercent"] = result["drawdown"] / peaks * 100.0
    return result


def _annual_returns(equity: pd.DataFrame) -> dict[str, float]:
    """按自然年复合逐日账户收益。"""
    frame = equity[["date", "return"]].copy()
    frame["year"] = pd.to_datetime(frame["date"]).dt.year
    years = sorted(frame["year"].astype(int).unique().tolist())
    return {
        str(year): float(
            np.expm1(frame.loc[frame["year"] == year, "return"].astype(float).sum())
        )
        for year in years
    }


@dataclass
class _OpenLot:
    """保存先进先出配对的剩余批次，正数量表示多头，负数量表示空头。"""

    volume: float
    price: float
    moment: pd.Timestamp


def _trade_roundtrips(trades: pd.DataFrame) -> tuple[float | None, float | None]:
    """按先进先出匹配多空闭合批次，计算未扣费用胜率和持有天数。"""
    lots: dict[str, list[_OpenLot]] = {}
    profits: list[float] = []
    holding_days: list[float] = []
    ordered = trades.sort_values(["datetime", "trade_id"])
    for row in ordered.to_dict(orient="records"):
        symbol = str(row["vt_symbol"])
        direction = str(row["direction"])
        volume = float(row["volume"])
        moment = pd.Timestamp(row["datetime"])
        if direction.casefold() == "long" or direction == "多":
            sign = 1.0
        elif direction.casefold() == "short" or direction == "空":
            sign = -1.0
        else:
            raise ValueError(f"未知成交方向: {direction}")
        queue = lots.setdefault(symbol, [])
        remaining = volume
        while remaining > 1e-12 and queue and queue[0].volume * sign < 0:
            lot = queue[0]
            lot_sign = 1.0 if lot.volume > 0 else -1.0
            matched = min(remaining, abs(lot.volume))
            profits.append((float(row["price"]) - lot.price) * matched * lot_sign)
            holding_days.append((moment - lot.moment).total_seconds() / 86400)
            remaining -= matched
            lot.volume -= matched * lot_sign
            if abs(lot.volume) <= 1e-12:
                queue.pop(0)
        if remaining > 1e-12:
            queue.append(_OpenLot(sign * remaining, float(row["price"]), moment))
    win_rate = float(np.mean(np.asarray(profits) > 0)) if profits else None
    average_days = float(np.mean(holding_days)) if holding_days else None
    return win_rate, average_days


def _benchmark_series(
    equity: pd.DataFrame, benchmark_frame: pd.DataFrame | None, capital: float
) -> tuple[pd.DataFrame, dict[str, float | str | None]]:
    """把基准标准 Bar 对齐到 VN.py 账户日期并计算相对表现。"""
    if benchmark_frame is None:
        return pd.DataFrame(), {
            "benchmark_symbol": None,
            "benchmark_total_return_percent": None,
            "excess_total_return_percent": None,
        }
    prices = benchmark_frame[["date", "source_symbol", "close"]].copy()
    prices["date"] = pd.to_datetime(prices["date"]).dt.date
    aligned = equity[["date", "balance"]].merge(
        prices, on="date", how="left", validate="one_to_one"
    )
    if aligned["close"].isna().any():
        missing = aligned.loc[aligned["close"].isna(), "date"].astype(str).tolist()
        raise RuntimeError(f"基准缺少账户交易日: {missing[:10]}")
    first = float(aligned["close"].iloc[0])
    aligned["benchmark_return"] = aligned["close"] / first - 1.0
    aligned["strategy_return"] = aligned["balance"] / capital - 1.0
    aligned["excess_return"] = aligned["strategy_return"] - aligned["benchmark_return"]
    benchmark_total = float(aligned["benchmark_return"].iloc[-1] * 100)
    strategy_total = float(aligned["strategy_return"].iloc[-1] * 100)
    return aligned, {
        "benchmark_symbol": str(aligned["source_symbol"].iloc[0]),
        "benchmark_total_return_percent": benchmark_total,
        "excess_total_return_percent": strategy_total - benchmark_total,
    }


def _period_metrics(
    equity: pd.DataFrame,
    evaluation: EvaluationConfig | None,
    annual_risk_free_rate: float,
    annualization_days: int,
) -> dict[str, dict[str, float | int | str]]:
    """按冻结边界计算训练、验证和最终观察期的账户指标。"""
    if evaluation is None:
        return {}
    frame = equity[["date", "balance", "return"]].copy()
    frame["date"] = pd.to_datetime(frame["date"])
    boundaries = [
        (
            "training",
            frame["date"].min().date(),
            evaluation.training_end_exclusive,
        ),
        (
            "validation",
            evaluation.training_end_exclusive,
            evaluation.validation_end_exclusive,
        ),
        (
            "final_observation",
            evaluation.validation_end_exclusive,
            frame["date"].max().date() + pd.Timedelta(days=1),
        ),
    ]
    output: dict[str, dict[str, float | int | str]] = {}
    for name, start, end in boundaries:
        selected = frame.loc[
            (frame["date"].dt.date >= start) & (frame["date"].dt.date < end)
        ].copy()
        if selected.empty:
            raise RuntimeError(f"样本分段 {name} 没有账户数据")
        returns = selected["return"].astype(float)
        curve = np.exp(returns.cumsum())
        drawdown = curve / curve.cummax().clip(lower=1.0) - 1.0
        volatility = (
            float(returns.std(ddof=1) * np.sqrt(annualization_days))
            if len(returns) > 1
            else 0.0
        )
        sharpe = annualized_sharpe_ratio(
            returns, annual_risk_free_rate, annualization_days
        )
        output[name] = {
            "start": str(start),
            "end_exclusive": str(end),
            "trading_days": len(selected),
            "total_return_percent": float((curve.iloc[-1] - 1.0) * 100),
            "annualized_volatility_percent": volatility * 100,
            "sharpe_ratio": sharpe,
            "max_drawdown_percent": float(drawdown.min() * 100),
        }
    return output


def annualized_sharpe_ratio(
    returns: pd.Series,
    annual_risk_free_rate: float,
    annualization_days: int,
) -> float:
    """用年化无风险收益率和日对数收益计算标准年化夏普比率。"""
    if annualization_days <= 0:
        raise ValueError("夏普比率年化天数必须为正数")
    if annual_risk_free_rate <= -1:
        raise ValueError("年化无风险收益率必须大于 -1")
    if len(returns) <= 1:
        return 0.0
    deviation = float(returns.std(ddof=1))
    if deviation <= 0:
        return 0.0
    daily_risk_free = float(np.log1p(annual_risk_free_rate) / annualization_days)
    return float(
        (returns.mean() - daily_risk_free) / deviation * np.sqrt(annualization_days)
    )


def annualized_return_percent(returns: pd.Series, annualization_days: int) -> float:
    """用逐日对数收益计算几何年化收益率百分比。"""
    if annualization_days <= 0:
        raise ValueError("收益率年化天数必须为正数")
    if returns.empty:
        raise ValueError("收益率年化要求非空收益序列")
    return float(np.expm1(returns.mean() * annualization_days) * 100.0)


def daily_turnover_ratios(equity: pd.DataFrame, capital: float) -> pd.Series:
    """从 VN.py 每日成交额和前一日权益计算双边换手比例，首日用初始本金。"""
    required = {"turnover", "balance"}
    missing = sorted(required - set(equity.columns))
    if missing:
        raise ValueError(f"换手率输入缺少字段: {missing}")
    if not np.isfinite(capital) or capital <= 0 or equity.empty:
        raise ValueError("换手率要求正初始资金和非空账户时序")
    balances = pd.to_numeric(equity["balance"], errors="raise")
    denominators = balances.shift(1)
    denominators.iloc[0] = capital
    if not np.isfinite(balances).all() or (denominators <= 0).any():
        raise RuntimeError("换手率包含非有限账户权益或非正分母")
    turnover = pd.to_numeric(equity["turnover"], errors="raise")
    if not np.isfinite(turnover).all() or (turnover < 0).any():
        raise RuntimeError("VN.py 每日成交额包含非有限值或负值")
    return turnover / denominators


def turnover_metrics(
    equity: pd.DataFrame, capital: float, annualization_days: int = 240
) -> dict[str, float | str]:
    """汇总同一逐日双边换手比例，供绩效表和可视化共享计算口径。"""
    daily_ratios = daily_turnover_ratios(equity, capital)
    average_daily = float(daily_ratios.mean() * 100.0)
    return {
        "cumulative_turnover_ratio_percent": float(daily_ratios.sum() * 100.0),
        "average_daily_turnover_ratio_percent": average_daily,
        "annualized_turnover_ratio_percent": average_daily * annualization_days,
        "turnover_ratio_convention": "gross_traded_notional_over_previous_equity",
    }


def analyze_performance(
    metrics: dict[str, Any],
    equity: pd.DataFrame,
    trades: pd.DataFrame,
    benchmark_frame: pd.DataFrame | None,
    evaluation: EvaluationConfig | None = None,
    annualization_days: int = 240,
    annual_risk_free_rate: float = 0.02,
) -> PerformanceResult:
    """生成公共扩展指标并保留原始 VN.py 指标。"""
    capital = float(metrics["capital"])
    anchored = anchor_equity_curve(equity, capital)
    for column in ("return", "highlevel", "drawdown", "ddpercent"):
        equity[column] = anchored[column]
    returns = pd.to_numeric(equity["return"], errors="raise")
    downside = returns.loc[returns < 0]
    downside_deviation = float(downside.std(ddof=0)) if not downside.empty else 0.0
    sortino = (
        float(returns.mean() / downside_deviation * np.sqrt(annualization_days))
        if downside_deviation > 0
        else None
    )
    vnpy_annual_return = float(metrics["annual_return"])
    annual_return_percent = annualized_return_percent(returns, annualization_days)
    max_drawdown = float(equity["drawdown"].min())
    max_ddpercent = float(equity["ddpercent"].min())
    max_drawdown_percent = abs(max_ddpercent)
    calmar = (
        annual_return_percent / max_drawdown_percent
        if max_drawdown_percent > 0
        else None
    )
    win_rate, average_holding_days = _trade_roundtrips(trades)
    benchmark, benchmark_metrics = _benchmark_series(equity, benchmark_frame, capital)
    commission = float(metrics["total_commission"])
    slippage = float(metrics["total_slippage"])
    vnpy_sharpe = float(metrics["sharpe_ratio"])
    sharpe = annualized_sharpe_ratio(returns, annual_risk_free_rate, annualization_days)
    return_std = float(returns.std(ddof=1) * 100.0) if len(returns) > 1 else 0.0
    return_drawdown_ratio = (
        -float(metrics.get("total_net_pnl", equity["balance"].iloc[-1] - capital))
        / max_drawdown
        if max_drawdown < 0
        else 0.0
    )
    return PerformanceResult(
        metrics={
            **metrics,
            "end_balance": float(equity["balance"].iloc[-1]),
            "total_return": float((equity["balance"].iloc[-1] / capital - 1.0) * 100.0),
            "max_drawdown": max_drawdown,
            "max_ddpercent": max_ddpercent,
            "daily_return": float(returns.mean() * 100.0),
            "return_std": return_std,
            "return_drawdown_ratio": return_drawdown_ratio,
            "annual_return": annual_return_percent,
            "vnpy_annual_return": vnpy_annual_return,
            "vnpy_annualization_days": 240,
            "vnpy_risk_free_rate_percent": annual_risk_free_rate * 100.0,
            "annualization_days": annualization_days,
            "periods_per_year": annualization_days,
            "annual_return_convention": "geometric_from_daily_log_returns",
            "sharpe_ratio": sharpe,
            "vnpy_sharpe_ratio": vnpy_sharpe,
            "annual_risk_free_rate": annual_risk_free_rate,
            "sharpe_ratio_convention": (
                "annualized_daily_log_excess_return_over_sample_volatility"
            ),
            "sortino_ratio": sortino,
            "calmar_ratio": calmar,
            "closed_trade_win_rate": win_rate,
            "average_holding_days": average_holding_days,
            "positive_day_rate": float((returns > 0).mean()),
            "total_transaction_cost": commission + slippage,
            "transaction_cost_ratio_percent": (commission + slippage) / capital * 100.0,
            **turnover_metrics(equity, capital, annualization_days),
            "annual_returns": _annual_returns(equity),
            "evaluation_periods": _period_metrics(
                equity,
                evaluation,
                annual_risk_free_rate,
                annualization_days,
            ),
            **benchmark_metrics,
        },
        benchmark=benchmark,
    )
