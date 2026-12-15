"""提供信息系数的稳健推断与等权分组标签的费用敏感性诊断。

费用曲线使用互不重叠持有期、总敞口一的多空标签收益和双边目标换手，
初始建仓与末期平仓均计费；这些统计标签不承担成交、账户与借券模拟。
"""

from __future__ import annotations

from math import erfc, sqrt

import numpy as np
import pandas as pd


def newey_west_tstat(
    series: pd.Series, max_lag: int | None = None
) -> tuple[float | None, float | None]:
    """使用Bartlett核估计均值HAC标准误，双侧p值采用渐近正态分布。

    默认滞后1；评价入口传入max(horizon-1,1)。缺失日保留原始距离，
    协方差仅累加真实存在的成对观测，禁止压缩日期后制造相邻关系。
    """
    lag = 1 if max_lag is None else max_lag
    if type(lag) is not int or lag < 0:
        raise ValueError("max_lag 必须为非负整数")
    x = pd.to_numeric(series, errors="raise").to_numpy(dtype=float)
    if np.isinf(x).any():
        raise ValueError("Newey-West 输入含无穷值")
    count = int(np.isfinite(x).sum())
    if count < 3:
        return None, None
    mean = float(np.nanmean(x))
    centered = x - mean
    meat = float(np.nansum(centered * centered))
    for offset in range(1, min(lag, len(x) - 1) + 1):
        meat += (
            2
            * (1 - offset / (lag + 1))
            * float(np.nansum(centered[offset:] * centered[:-offset]))
        )
    variance = meat / count**2
    if variance <= 0 or not np.isfinite(variance):
        return None, None
    tstat = mean / sqrt(variance)
    return float(tstat), float(erfc(abs(tstat) / sqrt(2)))


def information_ratio(series: pd.Series) -> float | None:
    """输出未年化均值除以样本标准差，无定义时保留空。"""
    valid = series.dropna()
    scale = valid.std(ddof=1)
    return float(valid.mean() / scale) if len(valid) > 1 and scale > 0 else None


def quantile_portfolio(
    scores: pd.DataFrame, returns: pd.DataFrame, quantiles: int
) -> pd.DataFrame:
    """先按信号确定组别，再检查持仓标签完整性，保留无标签期的组别。"""
    if not scores.index.equals(returns.index) or not scores.columns.equals(
        returns.columns
    ):
        raise ValueError("组合信号与标签网格必须完全一致")
    rows = []
    for day, signal in scores.iterrows():
        valid = signal.dropna()
        row = {
            "date": day,
            "long_members": {},
            "short_members": {},
            "long_return": np.nan,
            "short_return": np.nan,
            "long_short_return": np.nan,
        }
        if len(valid) >= quantiles and valid.nunique() >= quantiles:
            groups = pd.qcut(valid, quantiles, labels=False)
            long_names, short_names = (
                groups.index[groups.eq(quantiles - 1)],
                groups.index[groups.eq(0)],
            )
            row["long_members"] = {name: 1 / len(long_names) for name in long_names}
            row["short_members"] = {name: 1 / len(short_names) for name in short_names}
            long_labels, short_labels = (
                returns.loc[day, long_names],
                returns.loc[day, short_names],
            )
            if long_labels.notna().all():
                row["long_return"] = float(long_labels.mean())
            if short_labels.notna().all():
                row["short_return"] = -float(short_labels.mean())
            row["long_short_return"] = 0.5 * (row["long_return"] + row["short_return"])
        rows.append(row)
    return pd.DataFrame(rows)


def cost_diagnostics(
    portfolio: pd.DataFrame,
    horizon: int,
    cost_grid: tuple[float, ...],
    *,
    periods_per_year: float = 252,
) -> dict:
    """固定日历每h日采样，按双边目标换手扣费并输出可复核加法累计曲线。"""
    selected = portfolio.iloc[::horizon].copy()

    def unavailable(reason: str) -> dict:
        """保留完整字段和缺失日期，避免用部分标签伪装完整费用曲线。"""
        missing = selected.loc[selected.long_short_return.isna(), "date"]
        return {
            "status": reason,
            "cost_period_count": 0,
            "long_turnover": None,
            "short_turnover": None,
            "long_short_turnover": None,
            "total_turnover": None,
            "cost_scenarios": [],
            "breakeven_cost_bps": None,
            "breakeven_status": reason,
            "incomplete_label_dates": [str(day) for day in missing],
        }

    usable = (
        selected.long_members.map(bool)
        & selected.short_members.map(bool)
        & selected.long_short_return.notna()
    )
    indexes = selected.index[usable]
    if len(indexes) == 0:
        return unavailable("no_complete_portfolio_labels")
    first, last = indexes[0], indexes[-1]
    selected = selected.loc[first:last]
    if not usable.loc[first:last].all():
        return unavailable("incomplete_portfolio_labels")
    previous_long, previous_short = {}, {}
    long_turnover, short_turnover = [], []
    for row in selected.itertuples():
        long_turnover.append(
            sum(
                abs(row.long_members.get(key, 0) - previous_long.get(key, 0))
                for key in row.long_members.keys() | previous_long.keys()
            )
        )
        short_turnover.append(
            sum(
                abs(row.short_members.get(key, 0) - previous_short.get(key, 0))
                for key in row.short_members.keys() | previous_short.keys()
            )
        )
        previous_long, previous_short = row.long_members, row.short_members
    long_turnover[-1] += 1.0
    short_turnover[-1] += 1.0
    turnover = (np.array(long_turnover) + np.array(short_turnover)) / 2
    gross = selected.long_short_return.to_numpy(dtype=float)
    total_turnover = float(turnover.sum())
    breakeven = (
        float(gross.sum() / total_turnover * 10000)
        if total_turnover > 0 and gross.sum() >= 0
        else None
    )
    scenarios = []
    for bps in cost_grid:
        net = pd.Series(gross - turnover * bps / 10000)
        ir = information_ratio(net)
        scenarios.append(
            {
                "cost_bps": bps,
                "annualized_net_return": float(net.mean() * periods_per_year / horizon),
                "net_sharpe": ir * sqrt(periods_per_year / horizon)
                if ir is not None
                else None,
                "total_net_return": float(net.sum()),
                "curve": [
                    {
                        "date": str(day),
                        "net_return": float(value),
                        "cumulative_net_return": float(cumulative),
                        "turnover": float(traded),
                    }
                    for day, value, cumulative, traded in zip(
                        selected.date, net, net.cumsum(), turnover, strict=True
                    )
                ],
            }
        )
    return {
        "status": "defined",
        "cost_period_count": len(selected),
        "long_turnover": float(np.mean(long_turnover)),
        "short_turnover": float(np.mean(short_turnover)),
        "long_short_turnover": float(turnover.mean()),
        "total_turnover": total_turnover,
        "breakeven_cost_bps": breakeven,
        "breakeven_status": "defined"
        if breakeven is not None
        else "nonpositive_gross_return",
        "cost_scenarios": scenarios,
        "convention": (
            "nonoverlapping_horizon; gross_exposure=1; target_L1_turnover; "
            "initial_and_terminal_cost; arithmetic_sum; "
            f"annualization={periods_per_year:g}/horizon"
        ),
    }


def group_paths(periods, groups, declaration, label):
    """固定网格采样，各组独立再投资，按目标双边换手扣费，内部缺口后停止复利。"""
    stride = label["horizon"] + int(
        label.get("entry_price") == "next_open" and label.get("exit_price") == "close"
    )
    count = declaration["quantiles"]
    keys = list(range(1, count + 1))
    dates = periods.date.iloc[::stride]
    selected = groups.loc[groups.date.isin(dates)]
    returns = selected.pivot(
        index="date", columns="quantile", values="mean_return"
    ).reindex(index=dates, columns=keys)
    turns = selected.pivot(
        index="date", columns="quantile", values="turnover"
    ).reindex_like(returns)
    complete = returns.notna().all(axis=1)
    missing = [str(d) for d, valid in complete.items() if not valid]
    result = dict(
        paths=[],
        missing_dates=missing,
        stride=stride,
        mean_turnover=None,
        commission_bps=declaration.get("commission_bps"),
        slippage_bps=declaration.get("slippage_bps"),
    )
    if not complete.any():
        return result
    start, end = complete[complete].index[[0, -1]]
    gaps = complete.loc[start:end]
    if not gaps.all():
        # 仅对首段可完整核算的窗口再投资，缺口之前的持仓在最后可知退出价平仓。
        end = gaps.index[int(np.flatnonzero(~gaps)[0]) - 1]
    returns = returns.loc[start:end]
    turns = turns.loc[start:end].astype(float)
    turns.iloc[0] = 1
    turns.iloc[-1] += 1
    returns["spread"] = (returns[count] - returns[1]) / 2
    turns["spread"] = (turns[count] + turns[1]) / 2
    if (
        turns["spread"].notna().all()
        and result["commission_bps"] is not None
        and result["slippage_bps"] is not None
    ):
        result["mean_turnover"] = float(turns["spread"].mean())
    else:
        turns.loc[:, :] = np.nan
    commission = turns * (declaration.get("commission_bps") or 0) / 10000
    slippage = turns * (declaration.get("slippage_bps") or 0) / 10000
    gross = (1 + returns).cumprod(skipna=False)
    net = (1 + returns - commission - slippage).cumprod(skipna=False)
    fields = ("gross", "net", "turnover", "commission", "slippage")
    for key in gross:
        columns = [
            table[key].to_numpy() for table in (gross, net, turns, commission, slippage)
        ]
        for date, *values in zip(gross.index, *columns, strict=True):
            row = dict(date=str(date), group=str(key))
            for name, value in zip(fields, values, strict=True):
                row[name] = float(value) if pd.notna(value) else None
            result["paths"].append(row)
    return result


def calendar_performance(periods, groups, direction, states=None):
    """按自然年和季度汇总完整逐期结果，方向由分析声明指定。"""
    data = periods.copy()
    data["spread"] = np.nan
    if not groups.empty:
        wide = groups.pivot(index="date", columns="quantile", values="mean_return")
        data["spread"] = data.date.map(wide.iloc[:, -1] - wide.iloc[:, 0])
    dates = pd.to_datetime(data.date, utc=True)
    result = []
    categories = [
        dates.dt.strftime("%Y"),
        dates.dt.strftime("%Y") + "Q" + dates.dt.quarter.astype(str),
    ]
    if states:
        categories.append(
            data.date.map({k: "状态 · " + v["name"] for k, v in states.items()}).fillna(
                "状态 · 未提供"
            )
        )
    for keys in categories:
        for key, rows in data.groupby(keys):
            valid = rows.rank_ic.dropna().astype(float)
            result.append(
                dict(
                    period=key,
                    count=len(valid),
                    total=len(rows),
                    rank_ic=float(valid.mean()) if len(valid) else None,
                    ic=float(rows.ic.mean()) if rows.ic.notna().any() else None,
                    win_rate=float(
                        (valid * (1 if direction == "positive" else -1) > 0).mean()
                    )
                    if len(valid)
                    else None,
                    spread=float(rows.spread.mean())
                    if rows.spread.notna().any()
                    else None,
                    partial=bool(
                        key.isdigit()
                        and (
                            str(rows.date.min())[5:7] != "01"
                            or str(rows.date.max())[5:7] != "12"
                        )
                    ),
                )
            )
    return result
