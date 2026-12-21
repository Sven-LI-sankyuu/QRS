"""把已完成回测 Run 导出为 Agent 可直接阅读的诊断证据包。

导出器通过 Registry 定位 Run，逐项校验原始 manifest，再调用公共诊断统计生成
Parquet、JSON 和 PNG。基准和行情上下文只读取平台已经审计并冻结到具体 revision
的数据；导出目录采用同级暂存目录原子提交，不修改 Run 或 Experiment 工件。
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import matplotlib
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from qrs.analytics import RunDiagnosticResult, analyze_run_diagnostics
from qrs.config import Settings
from qrs.data.assets.contracts import CrossFrequencyDatasetRef
from qrs.data.research.mixed import load_mixed_dataset
from qrs.experiment.artifacts.lifecycle import require_artifacts
from qrs.experiment.definition.index import Registry
from qrs.experiment.query.experiment_query import ExperimentQuery
from qrs.io import (
    detect_code_revision,
    read_json,
    read_yaml,
    sha256_file,
    write_json,
)
from qrs.strategy.definition.registry import get_strategy

matplotlib.use("Agg")


_COLORS = {
    "strategy": "#175cd3",
    "gross": "#12b76a",
    "cost": "#667085",
    "loss": "#d92d20",
    "profit": "#039855",
    "accent": "#7f56d9",
}


def _validate_run_artifacts(run_path: Path, run_id: str) -> dict[str, Any]:
    """校验成功 Run 的身份、热态状态和 manifest 中全部内容摘要。"""
    state_path = run_path / "artifact_state.json"
    if state_path.exists():
        require_artifacts(
            run_path, ["positions.parquet", "weights.parquet", "orders.parquet"]
        )
        state = read_json(state_path).get("state", "unknown")
        if state != "hot":
            raise RuntimeError(f"Run 结果处于 {state} 状态，请先恢复热态工件")
    record = read_yaml(run_path / "run.yaml")
    if record.get("run_id") != run_id:
        raise ValueError("Run 目录与 run.yaml 身份不一致")
    if record.get("status") != "completed":
        raise ValueError("诊断导出只接受 completed Run")
    config = record.get("resolved_config")
    if not isinstance(config, dict) or config.get("mode") != "backtest":
        raise ValueError("诊断导出只接受策略回测 Run")
    manifest = read_json(run_path / "manifest.json")
    if manifest.get("run_id") != run_id or manifest.get("mode") != "backtest":
        raise ValueError("Run manifest 身份或模式不一致")
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Run manifest 缺少文件清单")
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            raise ValueError("Run manifest 文件项无效")
        relative = Path(str(entry["path"]))
        if relative.name != str(relative) or relative.is_absolute():
            raise ValueError(f"Run manifest 包含越界路径: {relative}")
        path = run_path / relative
        if not path.is_file():
            raise FileNotFoundError(f"Run 工件不存在: {relative}")
        if sha256_file(path) != entry.get("sha256"):
            raise ValueError(f"Run 工件哈希不一致: {relative}")
    return {
        "record": record,
        "manifest": manifest,
        "manifest_sha256": sha256_file(run_path / "manifest.json"),
    }


def _read_outcomes(
    run_path: Path, names: set[str]
) -> tuple[pd.DataFrame | None, str | None]:
    """读取标准交易生命周期，并兼容已有 Run 的历史文件名。"""
    for name in ("trade_outcomes.parquet", "outcomes.parquet"):
        if name in names:
            return pd.read_parquet(run_path / name), name
    return None, None


def _benchmark_table(
    query: ExperimentQuery,
    run_id: str,
    strategy_id: str,
    account_start: str,
    account_end: str,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """选择与策略市场一致的本地已审计基准并形成长表。"""
    definition, _, _ = get_strategy(strategy_id)
    markets = set(definition.compatibility.markets)
    selected = [
        item
        for item in query.run_benchmarks(run_id)
        if item["available"] and item["market"] in markets
    ]
    rows: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    for item in selected:
        dates = [str(point["date"])[:10] for point in item["points"]]
        first = min(dates)
        last = max(dates)
        reference = {
            key: item[key]
            for key in (
                "benchmark_id",
                "name",
                "upstream_symbol",
                "market",
                "source_id",
                "dataset_id",
                "revision",
            )
        }
        reference.update(
            {
                "start": first,
                "end": last,
                "coverage_status": (
                    "full"
                    if first <= account_start and last >= account_end
                    else "partial"
                ),
            }
        )
        references.append(reference)
        for point in item["points"]:
            rows.append(
                {
                    "benchmark_id": item["benchmark_id"],
                    "name": item["name"],
                    "upstream_symbol": item["upstream_symbol"],
                    "market": item["market"],
                    "source_id": item["source_id"],
                    "dataset_id": item["dataset_id"],
                    "revision": item["revision"],
                    **point,
                }
            )
    table = pd.DataFrame(rows)
    if not table.empty:
        table["date"] = pd.to_datetime(table["date"], errors="raise")
    return table, references


def _benchmark_summary(
    table: pd.DataFrame, account_start: str, account_end: str
) -> dict[str, dict[str, Any]]:
    """从导出所用完整基准序列计算终值和最大回撤。"""
    output: dict[str, dict[str, Any]] = {}
    if table.empty:
        return output
    for benchmark_id, group in table.groupby("benchmark_id", sort=False):
        ordered = group.sort_values("date")
        start = pd.Timestamp(ordered["date"].iloc[0]).date().isoformat()
        end = pd.Timestamp(ordered["date"].iloc[-1]).date().isoformat()
        output[str(benchmark_id)] = {
            "name": str(ordered["name"].iloc[0]),
            "upstream_symbol": str(ordered["upstream_symbol"].iloc[0]),
            "revision": str(ordered["revision"].iloc[0]),
            "start": start,
            "end": end,
            "coverage_status": (
                "full" if start <= account_start and end >= account_end else "partial"
            ),
            "total_return_percent": float(
                ordered["cumulative_return_percent"].iloc[-1]
            ),
            "max_drawdown_percent": float(ordered["drawdown_percent"].min()),
            "point_count": len(ordered),
        }
    return output


def _load_price_context(
    settings: Settings, record: dict[str, Any], *, needs_prices: bool
) -> tuple[pd.DataFrame, dict[str, Any] | None]:
    """读取当前已支持跨频合同中的冻结日线，供代表交易图使用。"""
    config = record["resolved_config"]
    data = config["data"]
    if data.get("frequency") != "mixed":
        return pd.DataFrame(), None
    reference = CrossFrequencyDatasetRef.model_validate(data)
    columns = (
        {"daily_history": ["source_symbol", "session_date", "close"]}
        if needs_prices
        else {}
    )
    bundle = load_mixed_dataset(settings, reference, columns=columns)
    daily = bundle.tables.get("daily_history", pd.DataFrame())
    if needs_prices:
        daily["date"] = pd.to_datetime(daily["session_date"], errors="raise")
    return daily, {
        "source_id": reference.source_id,
        "dataset_id": reference.dataset_id,
        "revision": reference.revision,
        "manifest_sha256": bundle.quality_report["manifest_sha256"],
    }


def _representative_trades(outcomes: pd.DataFrame) -> pd.DataFrame:
    """按账户损益与净 R 固定选出两种极端案例，避免人工挑图。"""
    if outcomes.empty:
        return pd.DataFrame()
    required = {"outcome_id", "net_pnl", "net_r"}
    missing = sorted(required - set(outcomes.columns))
    if missing:
        raise ValueError(f"代表交易缺少字段: {missing}")
    selections = [
        (
            "worst_pnl",
            outcomes.sort_values(
                ["net_pnl", "outcome_id"], ascending=[True, True]
            ).head(2),
        ),
        (
            "best_pnl",
            outcomes.sort_values(
                ["net_pnl", "outcome_id"], ascending=[False, True]
            ).head(2),
        ),
        (
            "worst_r",
            outcomes.sort_values(["net_r", "outcome_id"], ascending=[True, True]).head(
                1
            ),
        ),
        (
            "best_r",
            outcomes.sort_values(["net_r", "outcome_id"], ascending=[False, True]).head(
                1
            ),
        ),
    ]
    rows: list[pd.Series] = []
    used: set[str] = set()
    for role, selected in selections:
        for _, raw_row in selected.iterrows():
            row = raw_row.copy()
            identity = str(row["outcome_id"])
            if identity in used:
                continue
            used.add(identity)
            row["selection_role"] = role
            rows.append(row)
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows).reset_index(drop=True)


def _apply_chart_style() -> None:
    """设置稳定且适合高分辨率诊断图的 Matplotlib 样式。"""
    plt.rcParams.update(
        {
            "figure.facecolor": "#ffffff",
            "axes.facecolor": "#ffffff",
            "axes.edgecolor": "#98a2b3",
            "axes.grid": True,
            "grid.alpha": 0.18,
            "font.size": 9,
            "axes.titlesize": 11,
            "legend.frameon": False,
            "savefig.facecolor": "#ffffff",
        }
    )


def _save_figure(figure: Any, path: Path) -> None:
    """用固定元数据保存 PNG 并关闭 Figure。"""
    figure.savefig(
        path,
        dpi=180,
        bbox_inches="tight",
        metadata={"Software": "QRS"},
    )
    plt.close(figure)


def _format_date_axis(axis: Any, pattern: str) -> None:
    """通过动态边界使用 Matplotlib 缺少完整类型标注的日期格式器。"""
    locator: Any = mdates.AutoDateLocator
    formatter: Any = mdates.DateFormatter
    axis.xaxis.set_major_locator(locator())
    axis.xaxis.set_major_formatter(formatter(pattern))


def _data_runway_boundary(result: RunDiagnosticResult) -> pd.Timestamp | None:
    """返回数据余量截断时最后一条候选的无时区交易日。"""
    activity = result.summary.get("strategy_activity")
    if not isinstance(activity, dict):
        return None
    if activity.get("coverage_status") != "truncated_by_data_runway":
        return None
    raw = activity.get("last_candidate_at")
    if not isinstance(raw, str):
        return None
    value = pd.Timestamp(raw)
    if value.tzinfo is not None:
        value = value.tz_convert(None)
    return value.normalize()


def _shade_data_runway(
    axis: Any,
    result: RunDiagnosticResult,
    *,
    label: bool = False,
) -> None:
    """把候选停止后仍存在的账户区间标成数据余量不足区。"""
    boundary = _data_runway_boundary(result)
    if boundary is None or result.account_daily.empty:
        return
    end = pd.Timestamp(result.account_daily["date"].max()).normalize()
    start = boundary + pd.Timedelta(days=1)
    if start > end:
        return
    axis.axvspan(
        start,
        end,
        color="#98a2b3",
        alpha=0.15,
        label="No new candidates: data runway" if label else None,
    )
    axis.axvline(boundary, color="#667085", linewidth=0.9, linestyle=":")


def _plot_account(
    result: RunDiagnosticResult, benchmarks: pd.DataFrame, path: Path, run_id: str
) -> None:
    """绘制账户路径、回撤、月度分解和累计成本。"""
    account = result.account_daily
    monthly = result.monthly_results
    figure, axes = plt.subplots(4, 1, figsize=(16, 15), constrained_layout=True)
    axes[0].plot(
        account["date"],
        account["net_index"],
        color=_COLORS["strategy"],
        linewidth=2.2,
        label="Strategy net",
    )
    axes[0].plot(
        account["date"],
        account["gross_index"],
        color=_COLORS["gross"],
        linewidth=1.4,
        linestyle="--",
        label="Strategy before costs",
    )
    benchmark_colors = ["#344054", "#7f56d9", "#f79009", "#039855"]
    groups = (
        benchmarks.groupby("benchmark_id", sort=False) if not benchmarks.empty else ()
    )
    for color, (_, group) in zip(benchmark_colors, groups, strict=False):
        axes[0].plot(
            group["date"],
            100.0 + group["cumulative_return_percent"],
            color=color,
            linewidth=1.3,
            label=str(group["upstream_symbol"].iloc[0]),
        )
    _shade_data_runway(axes[0], result, label=True)
    axes[0].axhline(100.0, color="#98a2b3", linewidth=0.8)
    axes[0].set_title(f"Account path and available audited benchmarks | {run_id}")
    axes[0].set_ylabel("Index, capital = 100")
    axes[0].legend(ncol=5, loc="best")

    axes[1].fill_between(
        account["date"],
        account["net_drawdown_percent"],
        0,
        color=_COLORS["loss"],
        alpha=0.23,
        label="Strategy net",
    )
    axes[1].plot(
        account["date"],
        account["gross_drawdown_percent"],
        color=_COLORS["gross"],
        linewidth=1.3,
        label="Before costs",
    )
    _shade_data_runway(axes[1], result)
    axes[1].set_title("Drawdown")
    axes[1].set_ylabel("Percent")
    axes[1].legend(loc="lower left")

    x = np.arange(len(monthly))
    axes[2].bar(
        x,
        monthly["gross_pnl"] / 1000.0,
        color=_COLORS["gross"],
        alpha=0.78,
        label="Gross PnL",
    )
    axes[2].bar(
        x,
        -monthly["transaction_cost"] / 1000.0,
        bottom=monthly["gross_pnl"] / 1000.0,
        color=_COLORS["cost"],
        label="Costs",
    )
    axes[2].plot(
        x,
        monthly["net_pnl"] / 1000.0,
        color=_COLORS["strategy"],
        marker="o",
        linewidth=1.8,
        label="Net PnL",
    )
    axes[2].axhline(0, color="#101828", linewidth=0.8)
    axes[2].set_xticks(x, monthly["month"], rotation=25)
    axes[2].set_ylabel("USD thousands")
    axes[2].set_title("Monthly PnL decomposition")
    axes[2].legend(ncol=3, loc="best")

    axes[3].plot(
        account["date"],
        account["cumulative_gross_pnl"] / 1000.0,
        color=_COLORS["gross"],
        linewidth=1.7,
        label="Cumulative gross PnL",
    )
    axes[3].plot(
        account["date"],
        account["cumulative_cost"] / 1000.0,
        color=_COLORS["cost"],
        linewidth=1.5,
        label="Cumulative costs",
    )
    axes[3].plot(
        account["date"],
        account["cumulative_net_pnl"] / 1000.0,
        color=_COLORS["strategy"],
        linewidth=2.1,
        label="Cumulative net PnL",
    )
    _shade_data_runway(axes[3], result)
    axes[3].axhline(0, color="#101828", linewidth=0.8)
    axes[3].set_title("Gross edge, costs and marked-to-market net result")
    axes[3].set_ylabel("USD thousands")
    axes[3].legend(loc="best")
    _format_date_axis(axes[3], "%Y-%m")
    _save_figure(figure, path)


def _plot_trade_edge(
    result: RunDiagnosticResult,
    path: Path,
    target_r: float | None,
) -> None:
    """绘制 R 分布、退出原因、滚动优势和标的贡献。"""
    outcomes = result.trade_outcomes
    rolling = result.rolling_edge
    contributions = result.symbol_contributions
    figure, axes = plt.subplots(2, 2, figsize=(16, 10), constrained_layout=True)
    bins = min(30, max(8, int(np.sqrt(len(outcomes)) * 2)))
    net_r = pd.to_numeric(outcomes["net_r"], errors="raise").to_numpy(dtype=float)
    lower = min(-1.5, float(np.quantile(net_r, 0.01)))
    upper = max(5.0, float(np.quantile(net_r, 0.99)))
    plotted_r = np.clip(net_r, lower, upper)
    axes[0, 0].hist(plotted_r, bins=bins, color=_COLORS["strategy"], alpha=0.78)
    below = int((net_r < lower).sum())
    above = int((net_r > upper).sum())
    if below or above:
        axes[0, 0].text(
            0.98,
            0.95,
            f"Clipped outside [{lower:.2f}, {upper:.2f}]R: {below} low, {above} high",
            transform=axes[0, 0].transAxes,
            ha="right",
            va="top",
            fontsize=9,
        )
    reference_lines = [
        (-1.0, _COLORS["loss"], "-1R"),
        (0.0, "#101828", "0R"),
    ]
    if target_r is not None:
        reference_lines.append((target_r, _COLORS["profit"], f"+{target_r:g}R target"))
    for value, color, label in reference_lines:
        axes[0, 0].axvline(value, color=color, linewidth=1.3, label=label)
    axes[0, 0].set_title("Net outcome distribution in initial-risk units")
    axes[0, 0].set_xlabel("Net R after costs")
    axes[0, 0].set_ylabel("Completed trades")
    axes[0, 0].legend()

    reasons = outcomes.groupby("exit_reason", sort=True).agg(
        trades=("outcome_id", "size"), net_pnl=("net_pnl", "sum")
    )
    reason_colors = np.where(
        reasons["net_pnl"] >= 0, _COLORS["profit"], _COLORS["loss"]
    )
    axes[0, 1].bar(reasons.index.astype(str), reasons["trades"], color=reason_colors)
    axes[0, 1].set_title("Exit reasons; color shows aggregate net sign")
    axes[0, 1].set_ylabel("Completed trades")
    axes[0, 1].tick_params(axis="x", rotation=20)
    for index, value in enumerate(reasons["trades"]):
        axes[0, 1].text(index, float(value), str(int(value)), ha="center", va="bottom")

    axes[1, 0].plot(
        rolling["exit_at"],
        rolling["rolling_mean_net_r"],
        color=_COLORS["strategy"],
        linewidth=1.8,
        label="Rolling mean net R",
    )
    axes[1, 0].axhline(0, color="#101828", linewidth=0.8)
    twin = axes[1, 0].twinx()
    twin.plot(
        rolling["exit_at"],
        rolling["rolling_win_rate"] * 100.0,
        color=_COLORS["accent"],
        linewidth=1.3,
        alpha=0.8,
        label="Rolling win rate",
    )
    axes[1, 0].set_title("Rolling 20-trade edge")
    axes[1, 0].set_ylabel("Mean net R")
    twin.set_ylabel("Win rate, percent")
    axes[1, 0].legend(loc="upper left")
    twin.legend(loc="upper right")

    selected = pd.concat(
        [contributions.head(10), contributions.tail(10)], ignore_index=True
    ).drop_duplicates("vt_symbol")
    selected = selected.sort_values("net_pnl")
    y = np.arange(len(selected))
    colors = np.where(selected["net_pnl"] >= 0, _COLORS["profit"], _COLORS["loss"])
    axes[1, 1].barh(y, selected["net_pnl"] / 1000.0, color=colors)
    axes[1, 1].set_yticks(y, selected["vt_symbol"].str.removesuffix(".SMART"))
    axes[1, 1].axvline(0, color="#101828", linewidth=0.8)
    axes[1, 1].set_title("Ten worst and ten best symbol contributions")
    axes[1, 1].set_xlabel("Net PnL, USD thousands")
    _save_figure(figure, path)


def _plot_risk_activity(result: RunDiagnosticResult, path: Path) -> None:
    """绘制实际敞口、持仓集中、换手和交易成本密度。"""
    risk = result.risk_activity
    account = result.account_daily
    figure, axes = plt.subplots(4, 1, figsize=(16, 13), constrained_layout=True)
    axes[0].plot(
        risk["date"],
        risk["gross_exposure_percent"],
        color=_COLORS["strategy"],
        linewidth=1.7,
        label="Gross exposure",
    )
    axes[0].plot(
        risk["date"],
        risk["net_exposure_percent"],
        color=_COLORS["accent"],
        linewidth=1.2,
        label="Net exposure",
    )
    axes[0].set_title("Actual account exposure")
    axes[0].set_ylabel("Percent of equity")
    axes[0].legend()

    axes[1].plot(
        risk["date"],
        risk["active_positions"],
        color=_COLORS["strategy"],
        linewidth=1.5,
        label="Active positions",
    )
    twin = axes[1].twinx()
    twin.plot(
        risk["date"],
        risk["largest_position_percent"],
        color=_COLORS["loss"],
        linewidth=1.2,
        label="Largest position",
    )
    axes[1].set_title("Position count and largest-name concentration")
    axes[1].set_ylabel("Positions")
    twin.set_ylabel("Percent of equity")
    axes[1].legend(loc="upper left")
    twin.legend(loc="upper right")

    axes[2].bar(
        account["date"],
        account["turnover_ratio_percent"],
        color=_COLORS["accent"],
        alpha=0.65,
    )
    axes[2].set_title("Daily gross traded notional over previous equity")
    axes[2].set_ylabel("Turnover, percent")

    axes[3].bar(
        account["date"],
        account["transaction_cost"],
        color=_COLORS["cost"],
        alpha=0.7,
        label="Transaction cost",
    )
    if "trade_count" in account.columns:
        twin = axes[3].twinx()
        twin.plot(
            account["date"],
            account["trade_count"],
            color=_COLORS["strategy"],
            linewidth=1.1,
            label="Fills",
        )
        twin.set_ylabel("Fills")
        twin.legend(loc="upper right")
    axes[3].set_title("Daily implementation burden")
    axes[3].set_ylabel("Cost, USD")
    axes[3].legend(loc="upper left")
    _format_date_axis(axes[3], "%Y-%m")
    _save_figure(figure, path)


def _plot_strategy_activity(result: RunDiagnosticResult, path: Path) -> None:
    """绘制候选到成交的每日漏斗，并显式标出数据余量边界。"""
    activity = result.activity_daily
    figure, axes = plt.subplots(2, 1, figsize=(16, 8), constrained_layout=True)
    axes[0].bar(
        activity["date"],
        activity["candidate_count"],
        color=_COLORS["accent"],
        alpha=0.42,
        label="Candidates",
    )
    axes[0].plot(
        activity["date"],
        activity["accepted_signal_count"],
        color=_COLORS["profit"],
        linewidth=1.5,
        label="Accepted signals",
    )
    axes[0].plot(
        activity["date"],
        activity["rejected_signal_count"],
        color=_COLORS["loss"],
        linewidth=1.2,
        alpha=0.85,
        label="Rejected decisions",
    )
    _shade_data_runway(axes[0], result, label=True)
    axes[0].set_title("Daily strategy decision funnel")
    axes[0].set_ylabel("Count")
    axes[0].legend(loc="upper right")

    axes[1].plot(
        activity["date"],
        activity["active_positions"],
        color=_COLORS["strategy"],
        linewidth=1.7,
        label="Active positions",
    )
    axes[1].bar(
        activity["date"],
        activity["entry_count"],
        color=_COLORS["profit"],
        alpha=0.55,
        label="Entries",
    )
    axes[1].bar(
        activity["date"],
        -activity["exit_count"],
        color=_COLORS["loss"],
        alpha=0.45,
        label="Exits",
    )
    _shade_data_runway(axes[1], result)
    axes[1].axhline(0, color="#101828", linewidth=0.8)
    axes[1].set_title("Entries, exits and open positions")
    axes[1].set_ylabel("Count; exits shown below zero")
    axes[1].legend(loc="upper right")
    _format_date_axis(axes[1], "%Y-%m")
    _save_figure(figure, path)


def _plot_sector_exposure(sector: pd.DataFrame, path: Path) -> None:
    """绘制每日行业市值敞口和止损风险，检查表面分散后的共同风险。"""
    frame = sector.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    if frame.duplicated(["date", "risk_sector"]).any():
        raise ValueError("行业敞口存在重复交易日与行业，无法绘制可靠的每日仓位")
    market = frame.pivot_table(
        index="date",
        columns="risk_sector",
        values="market_value_fraction",
        aggfunc="sum",
        fill_value=0,
    ).sort_index()
    risk = frame.pivot_table(
        index="date",
        columns="risk_sector",
        values="open_risk_fraction",
        aggfunc="sum",
        fill_value=0,
    ).sort_index()
    figure, axes = plt.subplots(2, 1, figsize=(16, 9), constrained_layout=True)
    axes[0].stackplot(
        market.index,
        *[market[column] * 100 for column in market.columns],
        labels=[str(column) for column in market.columns],
        alpha=0.78,
    )
    axes[0].set_title("Market value by risk sector")
    axes[0].set_ylabel("Percent of equity")
    axes[0].legend(ncol=4, loc="upper left")
    for column in risk.columns:
        axes[1].plot(
            risk.index,
            risk[column] * 100,
            linewidth=1.2,
            label=str(column),
        )
    axes[1].set_title("Planned stop risk by risk sector")
    axes[1].set_ylabel("Percent of equity")
    axes[1].legend(ncol=4, loc="upper left")
    _format_date_axis(axes[1], "%Y-%m")
    _save_figure(figure, path)


def _example_fills(trade: pd.Series, fills: pd.DataFrame) -> pd.DataFrame:
    """从原始成交提取一个完整生命周期，拒绝缺失或与摘要不一致的价格、时间及股数。"""
    required = {"candidate_id", "vt_symbol", "datetime", "price", "volume", "reason"}
    missing = required - set(fills.columns)
    if missing:
        raise ValueError(f"代表交易成交记录缺少字段: {sorted(missing)}")
    rows = fills.loc[fills["candidate_id"].eq(trade["candidate_id"])].copy()
    if rows.empty or not rows["vt_symbol"].eq(trade["vt_symbol"]).all():
        raise ValueError(f"代表交易无法匹配同一证券的成交: {trade['outcome_id']}")
    rows["datetime"] = pd.to_datetime(rows["datetime"], utc=True, errors="raise")
    for field in ("price", "volume"):
        rows[field] = pd.to_numeric(rows[field], errors="raise")
        if not np.isfinite(rows[field]).all() or not rows[field].gt(0).all():
            raise ValueError(f"代表交易成交{field}必须为有限正数")
    if rows["datetime"].isna().any() or rows["reason"].isna().any():
        raise ValueError("代表交易成交时间或原因缺失")
    rows = rows.sort_values("datetime", kind="stable")
    entries = rows.loc[rows["reason"].eq("entry")]
    exits = rows.loc[~rows["reason"].eq("entry")]
    if len(entries) != 1 or exits.empty:
        raise ValueError("代表交易必须有一笔入场及至少一笔退出成交")
    entry = entries.iloc[0]
    if (
        entry["datetime"] != pd.Timestamp(trade["entry_at"])
        or exits["datetime"].max() != pd.Timestamp(trade["exit_at"])
        or exits["datetime"].min() < entry["datetime"]
        or not np.isclose(
            entry["price"], float(trade["entry_price"]), rtol=0, atol=1e-8
        )
        or not np.isclose(entry["volume"], exits["volume"].sum(), rtol=0, atol=1e-8)
    ):
        raise ValueError(f"代表交易成交与闭合生命周期不一致: {trade['outcome_id']}")
    if "entry_volume" in trade and not np.isclose(
        entry["volume"], float(trade["entry_volume"]), rtol=0, atol=1e-8
    ):
        raise ValueError(f"代表交易入场股数与生命周期不一致: {trade['outcome_id']}")
    return rows


def _plot_trade_examples(
    selected: pd.DataFrame, daily: pd.DataFrame, path: Path, *, fills: pd.DataFrame
) -> None:
    """绘制确定性代表交易的真实逐次成交，分批平均价仅保留在统计表中。"""
    rows = min(3, max(1, int(np.ceil(len(selected) / 2))))
    figure, axes = plt.subplots(rows, 2, figsize=(17, rows * 4.2), squeeze=False)
    flat = list(axes.flat)
    for axis, (_, trade) in zip(flat, selected.iterrows(), strict=False):
        actual = _example_fills(trade, fills)
        entries = actual.loc[actual["reason"].eq("entry")]
        exits = actual.loc[~actual["reason"].eq("entry")]
        entry_volume = float(entries.iloc[0]["volume"])
        symbol = str(trade["vt_symbol"]).removesuffix(".SMART")
        prices = daily.loc[daily["source_symbol"].eq(symbol)].sort_values("date").copy()
        entry_date = pd.Timestamp(trade["entry_at"]).tz_convert(None).normalize()
        exit_date = pd.Timestamp(trade["exit_at"]).tz_convert(None).normalize()
        before = int(prices["date"].searchsorted(entry_date))
        after = int(prices["date"].searchsorted(exit_date, side="right"))
        prices = prices.iloc[max(0, before - 20) : min(len(prices), after + 10)]
        if prices.empty:
            raise ValueError(f"代表交易缺少冻结价格上下文: {trade['outcome_id']}")
        axis.plot(prices["date"], prices["close"], color="#101828", linewidth=1.7)
        axis.scatter(
            [entry_date],
            [float(trade["entry_price"])],
            marker="^",
            color=_COLORS["profit"],
            s=65,
            label="Entry",
            zorder=4,
        )
        axis.scatter(
            exits["datetime"].dt.tz_convert(None).dt.normalize(),
            exits["price"],
            marker="v",
            color=_COLORS["loss"],
            s=18 + 55 * exits["volume"] / entry_volume,
            label="Actual exit fills",
            zorder=4,
        )
        fill_lines = ["#   Date    Price       Shares (% entry)"]
        for position, fill in enumerate(exits.itertuples(index=False)):
            fraction = float(fill.volume) / entry_volume * 100
            shares = f"{float(fill.volume):g}sh"
            fill_lines.append(
                f"{position + 1:<2} {fill.datetime:%m-%d} {float(fill.price):>8.3f} "
                f"{shares:>8} ({fraction:.2f}%)"
            )
            axis.annotate(
                f"#{position + 1}",
                (
                    pd.Timestamp(fill.datetime).tz_convert(None).normalize(),
                    float(fill.price),
                ),
                xytext=(3, 12 if position % 2 == 0 else -23),
                textcoords="offset points",
                fontsize=7,
                color=_COLORS["loss"],
                arrowprops={"arrowstyle": "-", "color": _COLORS["loss"], "lw": 0.5},
            )
        axis.text(
            0.99,
            0.02,
            "\n".join(fill_lines),
            transform=axis.transAxes,
            ha="right",
            va="bottom",
            fontsize=7,
            fontfamily="monospace",
            bbox={"facecolor": "white", "alpha": 0.85, "edgecolor": "#dddddd"},
        )
        axis.set_title(
            f"{trade['selection_role']} | {symbol} | net ${trade['net_pnl']:,.0f} | "
            f"{trade['net_r']:.2f}R | {trade['exit_reason']}"
        )
        _format_date_axis(axis, "%m-%d")
        axis.tick_params(axis="x", rotation=25)
    for axis in flat[len(selected) :]:
        axis.set_visible(False)
    if selected.shape[0]:
        flat[0].legend(loc="best")
    figure.suptitle(
        "Trade examples | actual fills | numbered exit details: price, shares, % entry",
        fontsize=13,
    )
    figure.tight_layout()
    _save_figure(figure, path)


def _write_table(path: Path, frame: pd.DataFrame) -> None:
    """写出可逐值复核的压缩 Parquet 表。"""
    frame.to_parquet(path, index=False, compression="zstd")


def _write_index(
    path: Path,
    run_id: str,
    summary: dict[str, Any],
    figures: list[dict[str, str]],
) -> None:
    """生成供 Agent 按固定顺序阅读证据包的简短入口。"""
    account = summary["diagnostics"]["account"]
    activity = summary["diagnostics"].get("strategy_activity")
    risk = summary["diagnostics"].get("risk_activity")
    open_trades = summary["diagnostics"].get("open_trades")
    lines = [
        f"# Run 诊断：{run_id}",
        "",
        "本目录是已完成 Run 的派生观察，精确数字以 `summary.json` 和 `tables/` 为准。",
        "PNG 用于识别阶段、形状和异常，不能代替原 Run 工件。",
        "",
        "## 快速事实",
        "",
        f"- 区间：{account['start']} 至 {account['end']}",
        f"- 净累计收益率：{account['net_total_return_percent']:.4f}%",
        f"- 扣费前累计收益率：{account['gross_total_return_percent']:.4f}%",
        f"- 最大回撤：{account['max_drawdown_percent']:.4f}%",
        f"- 总交易成本：{account['total_transaction_cost']:.2f}",
    ]
    if isinstance(risk, dict):
        lines.append(f"- 平均毛敞口：{risk['average_gross_exposure_percent']:.4f}%")
    if isinstance(open_trades, dict):
        lines.extend(
            [
                f"- 样本末端未平交易：{open_trades['count']}",
                f"- 未平交易期末净损益：{open_trades['marked_net_pnl']:.2f}",
            ]
        )
    if isinstance(activity, dict):
        lines.extend(
            [
                f"- 候选覆盖状态：{activity['coverage_status']}",
                f"- 最后一条候选：{activity['last_candidate_at']}",
                "- 数据余量拒绝候选数："
                f"{activity['data_runway_rejected_candidate_count']}",
            ]
        )
    lines.extend(["", "## 推荐阅读顺序", ""])
    lines.extend(
        f"{index}. [{item['title']}]({item['path']})"
        for index, item in enumerate(figures, start=1)
    )
    lines.extend(
        [
            "",
            "阅读图片后，对异常月份、交易和标的使用对应 Parquet 表继续下钻。",
            "基准、来源 revision、能力缺失和全部文件摘要见 `manifest.json`。",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _export_files(directory: Path) -> list[dict[str, Any]]:
    """为已生成文件建立稳定清单，manifest 自身不参与自哈希。"""
    files: list[dict[str, Any]] = []
    for path in sorted(item for item in directory.rglob("*") if item.is_file()):
        if path.name == "manifest.json":
            continue
        relative = path.relative_to(directory).as_posix()
        rows: int | None = None
        if path.suffix == ".parquet":
            rows = len(pd.read_parquet(path))
        files.append(
            {
                "path": relative,
                "bytes": path.stat().st_size,
                "rows": rows,
                "sha256": sha256_file(path),
            }
        )
    return files


def export_run_diagnostics(
    settings: Settings,
    registry: Registry,
    run_id: str,
    output_directory: Path,
) -> dict[str, Any]:
    """校验一个回测 Run，并原子生成完整诊断证据包。"""
    output = output_directory.expanduser().resolve()
    if output.exists():
        raise FileExistsError(f"输出目录已经存在，拒绝覆盖: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = output.parent / f".{output.name}.tmp"
    if staging.exists():
        raise FileExistsError(f"诊断暂存目录已经存在: {staging}")
    run_path = registry.get_run_path(run_id)
    source = _validate_run_artifacts(run_path, run_id)
    record = source["record"]
    manifest = source["manifest"]
    names = {str(item["path"]) for item in manifest["files"]}
    required = {"metrics.json", "equity.parquet", "trades.parquet", "positions.parquet"}
    missing = sorted(required - names)
    if missing:
        raise ValueError(f"Run 缺少诊断必需工件: {missing}")
    metrics = read_json(run_path / "metrics.json")
    config = record["resolved_config"]
    cost = config.get("cost")
    execution = config.get("execution")
    if not isinstance(cost, dict) or not isinstance(execution, dict):
        raise ValueError("回测 Run 缺少冻结成本或执行配置")
    outcomes, outcome_artifact = _read_outcomes(run_path, names)
    candidates = (
        pd.read_parquet(run_path / "candidates.parquet")
        if "candidates.parquet" in names
        else None
    )
    signals = (
        pd.read_parquet(run_path / "signals.parquet")
        if "signals.parquet" in names
        else None
    )
    sector_exposure = (
        pd.read_parquet(run_path / "sector_exposure.parquet")
        if "sector_exposure.parquet" in names
        else pd.DataFrame()
    )
    open_outcomes = (
        pd.read_parquet(run_path / "open_trade_outcomes.parquet")
        if "open_trade_outcomes.parquet" in names
        else pd.DataFrame()
    )
    trades = pd.read_parquet(run_path / "trades.parquet")
    result = analyze_run_diagnostics(
        metrics,
        pd.read_parquet(run_path / "equity.parquet"),
        trades,
        pd.read_parquet(run_path / "positions.parquet"),
        outcomes,
        commission_rate=float(cost["commission_rate"]),
        slippage=float(cost["slippage"]),
        contract_size=float(execution["contract_size"]),
        candidates=candidates,
        signals=signals,
    )
    result.summary["open_trades"] = {
        "count": len(open_outcomes),
        "marked_net_pnl": (
            float(open_outcomes["net_pnl_to_date"].sum())
            if not open_outcomes.empty
            else 0.0
        ),
        "status": "open_at_data_end" if not open_outcomes.empty else "none",
    }
    result.summary["capabilities"]["open_trade_marks"] = {
        "status": (
            "generated" if "open_trade_outcomes.parquet" in names else "unavailable"
        ),
        "reason": (
            None
            if "open_trade_outcomes.parquet" in names
            else "该历史 Run 没有样本末端未平交易工件"
        ),
    }
    query = ExperimentQuery(settings, registry)
    benchmarks, benchmark_references = _benchmark_table(
        query,
        run_id,
        str(record["strategy_id"]),
        str(result.summary["account"]["start"]),
        str(result.summary["account"]["end"]),
    )
    selected = _representative_trades(result.trade_outcomes)
    daily_prices, price_reference = _load_price_context(
        settings, record, needs_prices=not selected.empty
    )
    if not selected.empty and not daily_prices.empty:
        selected["actual_fills"] = [
            _example_fills(trade, trades)[
                ["datetime", "price", "volume", "reason"]
            ].to_dict("records")
            for _, trade in selected.iterrows()
        ]
    result.summary["capabilities"]["market_context"] = {
        "status": "generated"
        if not selected.empty and not daily_prices.empty
        else "unavailable",
        "reason": None
        if not selected.empty and not daily_prices.empty
        else "当前 Run 没有受支持的冻结行情上下文或交易生命周期",
    }
    result.summary["benchmarks"] = _benchmark_summary(
        benchmarks,
        str(result.summary["account"]["start"]),
        str(result.summary["account"]["end"]),
    )
    benchmark_statuses = {str(item["coverage_status"]) for item in benchmark_references}
    result.summary["capabilities"]["benchmark_context"] = {
        "status": (
            "unavailable"
            if not benchmark_references
            else "partial"
            if "partial" in benchmark_statuses
            else "generated"
        ),
        "reason": (
            "平台基准库没有与策略市场一致的已审计序列"
            if not benchmark_references
            else "至少一个基准 revision 没有覆盖完整账户区间"
            if "partial" in benchmark_statuses
            else None
        ),
    }
    result.summary["source"] = {
        "run_id": run_id,
        "experiment_id": record["experiment_id"],
        "strategy_id": record["strategy_id"],
        "code_revision": config["code_revision"],
        "run_manifest_sha256": source["manifest_sha256"],
        "trade_outcome_artifact": outcome_artifact,
    }
    strategy_parameters = config.get("strategy_parameters", {})
    strategy_execution = (
        strategy_parameters.get("execution", {})
        if isinstance(strategy_parameters, dict)
        else {}
    )
    profit_management = strategy_execution.get("profit_management")
    target_r = (
        float(strategy_execution["partial_target_r"])
        if profit_management
        in {"fixed_r_full_exit", "fixed_3r_full_exit", "partial_3r_ema9"}
        and strategy_execution.get("partial_target_r") is not None
        else None
    )
    result.summary["strategy_context"] = {
        "profit_management": profit_management,
        "target_r": target_r,
    }
    if sector_exposure.empty:
        result.summary["capabilities"]["sector_concentration"] = {
            "status": "unavailable",
            "reason": "Run 没有逐日行业敞口工件",
        }
    else:
        required_sector = {
            "date",
            "risk_sector",
            "position_count",
            "market_value_fraction",
            "open_risk_fraction",
        }
        missing_sector = required_sector - set(sector_exposure.columns)
        if missing_sector:
            raise ValueError(f"行业敞口工件缺少字段: {sorted(missing_sector)}")
        result.summary["capabilities"]["sector_concentration"] = {
            "status": "generated",
            "reason": None,
        }
        result.summary["sector_concentration"] = {
            "maximum_sector_market_value_percent": float(
                sector_exposure["market_value_fraction"].max() * 100
            ),
            "maximum_sector_open_risk_percent": float(
                sector_exposure["open_risk_fraction"].max() * 100
            ),
            "sector_count": int(sector_exposure["risk_sector"].nunique()),
        }
    staging.mkdir()
    try:
        figures_directory = staging / "figures"
        tables_directory = staging / "tables"
        figures_directory.mkdir()
        tables_directory.mkdir()
        _apply_chart_style()
        figures: list[dict[str, str]] = []
        account_path = figures_directory / "01_account_path.png"
        _plot_account(result, benchmarks, account_path, run_id)
        figures.append(
            {
                "id": "account_path",
                "title": "账户路径、回撤、月度损益与成本",
                "path": "figures/01_account_path.png",
            }
        )
        if not result.trade_outcomes.empty:
            trade_path = figures_directory / "02_trade_edge.png"
            _plot_trade_edge(result, trade_path, target_r)
            figures.append(
                {
                    "id": "trade_edge",
                    "title": "交易 R、退出原因与滚动优势",
                    "path": "figures/02_trade_edge.png",
                }
            )
        if not result.risk_activity.empty:
            risk_path = figures_directory / "03_risk_activity.png"
            _plot_risk_activity(result, risk_path)
            figures.append(
                {
                    "id": "risk_activity",
                    "title": "敞口、集中度、换手与执行负担",
                    "path": "figures/03_risk_activity.png",
                }
            )
        if not selected.empty and not daily_prices.empty:
            examples_path = figures_directory / "04_trade_examples.png"
            _plot_trade_examples(selected, daily_prices, examples_path, fills=trades)
            figures.append(
                {
                    "id": "trade_examples",
                    "title": "固定规则选出的代表交易",
                    "path": "figures/04_trade_examples.png",
                }
            )
        if not sector_exposure.empty:
            sector_path = figures_directory / "05_sector_exposure.png"
            _plot_sector_exposure(sector_exposure, sector_path)
            figures.append(
                {
                    "id": "sector_exposure",
                    "title": "行业市值、止损风险与集中度",
                    "path": "figures/05_sector_exposure.png",
                }
            )
        if not result.activity_daily.empty:
            activity_path = figures_directory / "06_strategy_activity.png"
            _plot_strategy_activity(result, activity_path)
            figures.append(
                {
                    "id": "strategy_activity",
                    "title": "候选、决策、成交与数据余量边界",
                    "path": "figures/06_strategy_activity.png",
                }
            )
        tables = {
            "account_daily.parquet": result.account_daily,
            "monthly_results.parquet": result.monthly_results,
            "trade_outcomes.parquet": result.trade_outcomes,
            "rolling_edge.parquet": result.rolling_edge,
            "symbol_contributions.parquet": result.symbol_contributions,
            "risk_activity.parquet": result.risk_activity,
            "activity_daily.parquet": result.activity_daily,
            "benchmarks.parquet": benchmarks,
            "representative_trades.parquet": selected,
            "sector_exposure.parquet": sector_exposure,
            "open_trade_outcomes.parquet": open_outcomes,
        }
        for name, frame in tables.items():
            if not frame.empty:
                _write_table(tables_directory / name, frame)
        summary = {
            "schema_version": "1.0",
            "diagnostics": result.summary,
            "figures": figures,
        }
        write_json(staging / "summary.json", summary)
        _write_index(staging / "index.md", run_id, summary, figures)
        export_manifest = {
            "schema_version": "run-diagnostics-1.0",
            "run_id": run_id,
            "generated_at": datetime.now(UTC).isoformat(),
            "generator_code_revision": detect_code_revision(
                settings.backend_root, workspace=settings.workspace_root is not None
            ),
            "source": result.summary["source"],
            "benchmark_references": benchmark_references,
            "price_context_reference": price_reference,
            "capabilities": result.summary["capabilities"],
            "files": _export_files(staging),
        }
        write_json(staging / "manifest.json", export_manifest)
        staging.rename(output)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {
        "run_id": run_id,
        "output": str(output),
        "summary": str(output / "summary.json"),
        "manifest": str(output / "manifest.json"),
        "figures": [str(output / item["path"]) for item in figures],
        "capabilities": result.summary["capabilities"],
    }
