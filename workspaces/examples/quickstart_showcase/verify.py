"""从正式运行和查询结果核对成交、目标权重、实际持仓及因子图表。"""

from math import isclose

import pandas as pd


def backtests(registry, result):
    """按登记的运行逐笔匹配决策，检查资金和持仓，保留两类权重证据。"""
    receipts = {}
    for key in ("base", "half", "portfolio"):
        path = registry.get_run_path(result[key]["run"])
        trades = pd.read_parquet(path / "trades.parquet")
        decisions = pd.read_parquet(path / "decisions.parquet")
        weights = pd.read_parquet(path / "weights.parquet")
        positions = pd.read_parquet(path / "positions.parquet")
        equity = pd.read_parquet(path / "equity.parquet")
        data = result["data"]
        if (
            len(trades) < 2
            or not trades.decision_id.isin(decisions.decision_id).all()
            or not decisions.summary.str.len().gt(0).all()
            or not decisions.input_version.eq(
                data["feed_id"] + "@" + data["revision"]
            ).all()
            or not equity.cash.ge(0).all()
            or not (equity.cash + equity.market_value - equity.balance)
            .abs()
            .lt(0.01)
            .all()
        ):
            raise ValueError(f"{key} 缺少成交依据或账户不平")
        if key == "portfolio":
            symbols = {s + ".SMART" for s in data["symbols"]}
            if (
                set(weights.vt_symbol) != symbols
                or set(positions.vt_symbol) != symbols
                or weights.datetime.nunique() < 2
            ):
                raise ValueError("轮动目标与实际持仓范围不一致")
        else:
            lines = pd.read_parquet(path / "indicator_overlays.parquet")
            if set(lines.key) != {"entry", "exit"}:
                raise ValueError("通道轨道缺失")
        receipts[key] = dict(
            fills=len(trades),
            min_cash=float(equity.cash.min()),
            equity=float(equity.balance.iloc[-1]),
            drawdown_pct=float(equity.ddpercent.min()),
            targets=len(weights),
            positions=len(positions),
        )
    return receipts


def factors(query, run):
    """逐输出及预测期核对完整逐期统计、滚动窗口、分组和双边换手扣费。"""
    summary = query.run_factor_view(run, "summary")["summary"]
    checks = []
    for item in summary["results"]:
        if item["metric"] != "mean_rank_ic":
            continue
        keys = {k: item[k] for k in ("output_key", "stage", "label_key", "segment")}
        plots = query.run_factor_view(run, "plots", method="prediction", **keys)[
            "plots"
        ]
        series = pd.DataFrame(plots["series"])
        portfolio = plots["portfolio"]
        paths = portfolio["paths"]
        if (
            len(series) != item["sample_total"]
            or series.rank_ic.count() != item["sample_count"]
            or not isclose(series.rank_ic.mean(), item["value"], abs_tol=1e-12)
            or not series.rolling_20_rank_ic.notna().any()
            or len(plots["groups"]) != 5
            or not paths
            or portfolio["mean_turnover"] is None
            or not all(
                isclose(row[k], row["turnover"] * 0.0005)
                for k in ("commission", "slippage")
                for row in paths
            )
            or not any(row["gross"] != row["net"] for row in paths)
        ):
            raise ValueError(f"因子明细、费用或分组与摘要不符 {keys}")
        checks.append(
            dict(
                **keys,
                valid=item["sample_count"],
                missing=len(series) - item["sample_count"],
                mean_rank_ic=item["value"],
                turnover=portfolio["mean_turnover"],
                missing_dates=portfolio["missing_dates"],
            )
        )
    if {(r["output_key"], r["label_key"]) for r in checks} != {
        (o, f"forward_{n}")
        for o in ("momentum", "low_volatility", "multi_factor_score")
        for n in (1, 5, 20)
    }:
        raise ValueError("单项、合成分数或预测期不完整")
    return checks
