"""用同一品种的日终权益、成交统计与行情复核周月表现、市场状态和统计关系。

输入是已对账的无外部资金流账户及同源交易日行情。先在完整行情上生成滞后一日的
标签，再聚合策略窗口，并用保留时间顺序的协方差估计三个事先定义的关系。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd


def read_daily(path: Path) -> pd.DataFrame:
    """读取唯一、顺序正确的交易日，拒绝静默排序、时区换日和重复标签。"""
    table = pd.read_csv(path, dtype={"date": str})
    dates = pd.to_datetime(table.pop("date"), format="%Y-%m-%d", errors="raise")
    if (
        dates.isna().any()
        or dates.duplicated().any()
        or not dates.is_monotonic_increasing
    ):
        raise ValueError(f"{path} 日期缺失、重复或乱序")
    return table.set_index(pd.DatetimeIndex(dates, name="date"))


def market_states(market: pd.DataFrame) -> pd.DataFrame:
    """以昨日或更早的价格刻画慢趋势、局部走势与波动，回看不足保留未知。"""
    close = market.close
    change = close.diff(60)
    path = close.diff().abs().rolling(60).sum()
    efficiency = change.abs().div(path.where(path.ne(0))).mask(path.eq(0), 0.0)
    vol = np.log(close).diff().rolling(20).std(ddof=1)
    states = pd.DataFrame(index=market.index)
    slow = close.div(close.shift(252)).sub(1)
    states["slow_trend"] = np.select(
        [slow.gt(0), slow.lt(0), slow.eq(0)], ["up", "down", "flat"], default="unknown"
    )
    for key, series in [("local_trend", efficiency), ("volatility", vol)]:
        previous = series.shift().rolling(252)
        lower, upper = previous.quantile(1 / 3), previous.quantile(2 / 3)
        if key == "local_trend":
            states[key] = np.select(
                [
                    lower.isna(),
                    series.lt(lower),
                    series.gt(upper) & change.gt(0),
                    series.gt(upper) & change.lt(0),
                ],
                ["unknown", "range", "trend_up", "trend_down"],
                default="transition",
            )
        else:
            states[key] = np.select(
                [lower.isna(), series.lt(lower), series.gt(upper)],
                ["unknown", "low", "high"],
                default="middle",
            )
    return states.shift().fillna("unknown")


def daily_observations(
    account: pd.DataFrame,
    market: pd.DataFrame,
    capital: float,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """对齐合同内全部行情交易日，首日以入场前资金和当日开盘为基准。"""
    if not math.isfinite(capital) or capital <= 0 or start >= end:
        raise ValueError("期初资金或区间无效")
    for table, cols in [
        (account, ["equity", "closed", "wins"]),
        (market, ["open", "close"]),
    ]:
        if not np.isfinite(table[cols].to_numpy(dtype=float)).all():
            raise ValueError(f"{cols} 有非有限值")
    if (market[["open", "close"]] <= 0).any().any() or (account.equity <= 0).any():
        raise ValueError("本口径要求正权益和正价格；核查强平或负价格合同")
    if (
        (account[["closed", "wins"]] < 0) | (account[["closed", "wins"]] % 1 != 0)
    ).any().any() or (account.wins > account.closed).any():
        raise ValueError("净盈利闭仓数或总闭仓数无效")
    if "external_flow" in account and not account.external_flow.eq(0).all():
        raise ValueError("该账户有外部资金流或资金流未知，应先构造时间加权权益")
    dates = market.index[(market.index >= start) & (market.index < end)]
    if len(dates) == 0 or not dates.equals(account.index):
        raise ValueError("行情与账户的合同交易日不一致；检查停牌、节假日、强平和缺报")
    daily = account[["equity", "closed", "wins"]].copy()
    daily["market_close"] = market.loc[dates, "close"]
    daily["market_start"] = daily.market_close.shift()
    daily.iloc[0, daily.columns.get_loc("market_start")] = market.loc[dates[0], "open"]
    daily["equity_start"] = daily.equity.shift(fill_value=capital)
    daily["strategy_return"] = daily.equity.div(daily.equity_start).sub(1)
    daily["asset_return"] = daily.market_close.div(daily.market_start).sub(1)
    daily["pnl"] = daily.equity - daily.equity_start
    return daily.join(market_states(market).loc[dates])


def add_baseline(daily: pd.DataFrame, account: pd.DataFrame, capital: float) -> None:
    """对齐独立运行的基线账户，以其真实初始资金计算收益。"""
    if (
        not math.isfinite(capital)
        or capital <= 0
        or not daily.index.equals(account.index)
    ):
        raise ValueError("基线资金无效或交易日与主账户不同")
    if not np.isfinite(account.equity).all() or not account.equity.gt(0).all():
        raise ValueError("基线净值必须均为有限正数")
    if "external_flow" in account and not account.external_flow.eq(0).all():
        raise ValueError("基线账户存在外部资金流或资金流未知")
    daily["baseline_equity"] = account.equity
    daily["baseline_start"] = account.equity.shift(fill_value=capital)
    daily["baseline_return"] = account.equity.div(daily.baseline_start).sub(1)


def period_table(daily: pd.DataFrame, period: str) -> pd.DataFrame:
    """自然周/月保留首末观测及边界标记，区间内回撤包含上期末权益。"""
    rows = []
    for label, group in daily.groupby(daily.index.to_period(period)):
        initial, terminal = group.equity_start.iloc[0], group.equity.iloc[-1]
        curve = np.r_[initial, group.equity]
        row = {
            "period": str(label),
            "first_day": group.index[0].date(),
            "last_day": group.index[-1].date(),
            "touches_run_start": group.index[0] == daily.index[0],
            "touches_run_end": group.index[-1] == daily.index[-1],
            "sessions": len(group),
            "opening_equity": initial,
            "closing_equity": terminal,
            "net_pnl": terminal - initial,
            "strategy_return": terminal / initial - 1,
            "asset_return": group.market_close.iloc[-1] / group.market_start.iloc[0]
            - 1,
            "daily_drawdown": (curve / np.maximum.accumulate(curve) - 1).min(),
            "closed": int(group.closed.sum()),
            "wins": int(group.wins.sum()),
        }
        row["win_rate"] = row["wins"] / row["closed"] if row["closed"] else None
        if "baseline_equity" in group:
            row["baseline_return"] = (
                group.baseline_equity.iloc[-1] / group.baseline_start.iloc[0] - 1
            )
        for key in ["slow_trend", "local_trend", "volatility"]:
            row[f"{key}_sessions"] = json.dumps(
                group[key].value_counts().sort_index().to_dict()
            )
        rows.append(row)
    frame = pd.DataFrame(rows)
    for measure in [
        col
        for col in ("strategy_return", "asset_return", "baseline_return")
        if col in frame
    ]:
        if not np.isclose(
            np.prod(1 + frame[measure]), np.prod(1 + daily[measure]), rtol=1e-11
        ):
            raise ValueError(f"{period} {measure} 复利对账不符")
    if not np.isclose(frame.net_pnl.sum(), daily.pnl.sum(), atol=1e-7):
        raise ValueError(f"{period} 金额对账不符")
    return frame


def state_table(daily: pd.DataFrame) -> pd.DataFrame:
    """按当日开盘前已知状态汇总实际权益变化；交易计数按平仓日归属。"""
    rows = []
    for axis in ["slow_trend", "local_trend", "volatility"]:
        for label, g in daily.groupby(axis):
            episodes = int(
                (daily[axis].eq(label) & daily[axis].shift().ne(label)).sum()
            )
            rows.append(
                {
                    "axis": axis,
                    "label": label,
                    "sessions": len(g),
                    "episodes": episodes,
                    "active_weeks": g.index.to_period("W-SUN").nunique(),
                    "net_pnl": g.pnl.sum(),
                    "mean_daily_bp": g.strategy_return.mean() * 10000,
                    "mean_asset_bp": g.asset_return.mean() * 10000,
                    "closed": g.closed.sum(),
                    "wins": g.wins.sum(),
                    "win_rate": g.wins.sum() / g.closed.sum()
                    if g.closed.sum()
                    else None,
                }
            )
    return pd.DataFrame(rows)


def contrast(daily: pd.DataFrame, axis: str, yes: str, no: str) -> tuple:
    """用全时序的影响函数估计两状态平均日收益差，保留中间其他状态的时间间距。"""
    y = daily.strategy_return.to_numpy() * 10000
    masks = [daily[axis].eq(value).to_numpy() for value in (yes, no)]
    counts = [int(m.sum()) for m in masks]
    spells = [int(np.sum(m & ~np.r_[False, m[:-1]])) for m in masks]
    if min(counts) == 0:
        return None, None, f"state_absent counts={counts}", counts, spells
    means = [float(y[m].mean()) for m in masks]
    effect = means[0] - means[1]
    if min(counts) < 20 or min(spells) < 3:
        return effect, None, "insufficient_sessions_or_episodes", counts, spells
    scores = [m * (y - avg) / m.mean() for m, avg in zip(masks, means, strict=True)]
    return effect, scores[0] - scores[1], "", counts, spells


def hac_error(scores: np.ndarray, lag: int) -> float:
    """Bartlett 权重的异方差与自相关稳健标准误，观测单位为完整交易日。"""
    n = len(scores)
    s = scores - scores.mean()
    long_variance = np.dot(s, s) / n
    for k in range(1, lag + 1):
        long_variance += 2 * (1 - k / (lag + 1)) * np.dot(s[k:], s[:-k]) / n
    return math.sqrt(max(0.0, long_variance) / n)


def drawdown_episode(daily: pd.DataFrame) -> dict:
    """追溯最深日终回撤到最近一次峰值，并查找第一次收复该峰值的观测。"""
    values = np.r_[daily.equity_start.iloc[0], daily.equity]
    highs = np.maximum.accumulate(values)
    drawdowns = values / highs - 1
    trough = int(drawdowns.argmin())
    if drawdowns[trough] == 0:
        return {"max_drawdown": 0.0, "status": "no_daily_drawdown"}
    peak = int(np.flatnonzero(values[:trough] == highs[trough])[-1])
    recovered = np.flatnonzero(values[trough + 1 :] >= values[peak])
    recovery = int(trough + 1 + recovered[0]) if len(recovered) else None
    end = len(values) - 1 if recovery is None else recovery
    return {
        "max_drawdown": float(drawdowns[trough]),
        "peak_equity": float(values[peak]),
        "peak_session": str(daily.index[max(0, peak - 1)].date()),
        "peak_sample": "initial_capital" if peak == 0 else "session_close",
        "trough_equity": float(values[trough]),
        "trough_session": str(daily.index[trough - 1].date()),
        "pnl_peak_to_trough": float(values[trough] - values[peak]),
        "sessions_to_trough": trough - peak,
        "sessions_since_peak_to_recovery_or_end": end - peak,
        "recovery_session": None
        if recovery is None
        else str(daily.index[recovery - 1].date()),
        "status": "underwater_at_end" if recovery is None else "recovered",
    }


def relations(daily: pd.DataFrame) -> pd.DataFrame:
    """三个预设关系使用同一族 Holm 校正，5、20 日两种带宽检验稳定性。"""
    y = daily.strategy_return.to_numpy()
    x = daily.asset_return.to_numpy()
    centered = x - x.mean()
    variance = centered @ centered
    beta = float(centered @ (y - y.mean()) / variance) if variance > 0 else None
    score = (
        None
        if beta is None
        else centered * (y - y.mean() - beta * centered) / (variance / len(x))
    )
    tests = {
        "same_day_price_beta": (
            beta,
            score,
            "constant_price" if beta is None else "",
            [len(x)],
            [],
        ),
        "slow_up_minus_down_bp": contrast(daily, "slow_trend", "up", "down"),
        "high_minus_low_vol_bp": contrast(daily, "volatility", "high", "low"),
    }
    rows = []
    for lag in (5, 20):
        part = []
        for name, (effect, scores, reason, counts, episodes) in tests.items():
            se = None
            if not reason and (len(daily) < 80 or len(daily) < 4 * lag):
                reason = "insufficient_sessions"
            if not reason and scores is not None:
                se = hac_error(scores, lag)
                if se <= np.finfo(float).eps:
                    reason = "zero_estimated_sampling_error"
            use = not reason and se is not None
            part.append(
                {
                    "test": name,
                    "lag": lag,
                    "estimate": effect,
                    "standard_error": se,
                    "sessions": len(daily),
                    "group_counts": str(counts),
                    "group_episodes": str(episodes),
                    "reason": reason,
                    "lo95": effect - 1.95996398454 * se if use else None,
                    "hi95": effect + 1.95996398454 * se if use else None,
                    "p": math.erfc(abs(effect / se) / math.sqrt(2)) if use else None,
                }
            )
        ordering = sorted(
            range(len(part)), key=lambda i: 1 if part[i]["p"] is None else part[i]["p"]
        )
        running = 0.0
        for rank, idx in enumerate(ordering):
            p = part[idx]["p"]
            if p is None:
                part[idx]["p_holm"] = None
                continue
            running = max(running, min(1.0, p * (len(part) - rank)))
            part[idx]["p_holm"] = running
        rows.extend(part)
    result = pd.DataFrame(rows)
    for indices in result.groupby("test").groups.values():
        group = result.loc[indices]
        if group.p_holm.isna().any():
            label = "insufficient"
        elif group.p_holm.le(0.05).all():
            label = "association_at_5pct"
        elif group.p_holm.le(0.05).any():
            label = "bandwidth_sensitive"
        else:
            label = "not_significant"
        result.loc[indices, "assessment"] = label
    return result


def review_note(
    daily: pd.DataFrame, tables: dict[str, pd.DataFrame], receipt: dict
) -> str:
    """写出可独立阅读的阶段事实，并为需要订单与报价证据的原因保留开放问题。"""
    week = tables["weekly"].loc[tables["weekly"].strategy_return.idxmin()]
    month = tables["monthly"].loc[tables["monthly"].strategy_return.idxmin()]
    total = daily.equity.iloc[-1] / daily.equity_start.iloc[0] - 1
    asset = daily.market_close.iloc[-1] / daily.market_start.iloc[0] - 1
    return f"""# {receipt["instrument"]} 单策略复盘

运行 `{receipt["run_id"]}`，实际观察 {receipt["first_session"]} 至 {receipt["last_session"]}，共 {len(daily)} 个交易日。账户收益 {total:+.2%}，同源价格变化 {asset:+.2%}，最大日终回撤 {receipt["drawdown"]["max_drawdown"]:.2%}。已闭仓 {receipt["closed"]} 笔，其中 {receipt["wins"]} 笔扣费后盈利。

策略最弱周为 {week.period}，策略 {week.strategy_return:+.2%}，标的 {week.asset_return:+.2%}。最弱月为 {month.period}，策略 {month.strategy_return:+.2%}，标的 {month.asset_return:+.2%}。两段按结果选取，用于定位成交。

周月明细见 weekly.csv、monthly.csv。状态覆盖与不确定区间见 regimes.csv、relationships.csv。核查原始策略时，逐笔比较已执行与跳过的信号、止盈回吐与截断的大赢家、止损越界、仓位变化、费用及成交侧。以上日表仅提供账户和行情证据。

## 其他原因

尚待解释的观测包括最弱周内策略与标的的收益差 {week.strategy_return - week.asset_return:+.2%}；这个差额本身不能归因给某个机制。检查该周最大的持仓贡献和未执行信号，写明已有解释覆盖的部分、仍有疑问的事实、相反证据及能区分解释的下一项检验。若已检查且没有发现其他异常，记录检查范围。
"""  # noqa: E501


def main() -> None:
    """核对输入与输出恒等式后发布新目录，一并存储输入身份和运行口径。"""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("account", "market", "out"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("start", "end", "instrument", "run-id"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--capital", type=float, required=True)
    parser.add_argument(
        "--currency", default="account currency", help="累计损益单位，例如 USD"
    )
    parser.add_argument(
        "--baseline-account", type=Path, help="冻结对照策略的日账，含 date,equity"
    )
    parser.add_argument("--baseline-name", help="对照策略的名称")
    parser.add_argument(
        "--baseline-capital", type=float, help="对照策略期初资金，默认与主策略相同"
    )
    args = parser.parse_args()
    if args.out.exists():
        parser.error("输出目录已存在，请使用新目录")
    account, market = read_daily(args.account), read_daily(args.market)
    daily = daily_observations(
        account, market, args.capital, pd.Timestamp(args.start), pd.Timestamp(args.end)
    )
    if bool(args.baseline_account) != bool(args.baseline_name) or (
        args.baseline_capital is not None and not args.baseline_account
    ):
        parser.error("对照账户和名称须一起提供，指定对照资金时也需提供对照账户")
    baseline_capital = (
        args.capital if args.baseline_capital is None else args.baseline_capital
    )
    if args.baseline_account:
        add_baseline(daily, read_daily(args.baseline_account), baseline_capital)
    tables = {
        "daily": daily.reset_index(),
        "weekly": period_table(daily, "W-SUN"),
        "monthly": period_table(daily, "M"),
        "regimes": state_table(daily),
        "relationships": relations(daily),
    }
    hashes = {}
    files = [
        ("account", args.account),
        ("market", args.market),
        ("analyzer", Path(__file__)),
        ("renderer", Path(__file__).resolve().with_name("render_review.py")),
    ]
    if args.baseline_account:
        files.append(("baseline", args.baseline_account))
    for name, path in files:
        with path.open("rb") as f:
            hashes[name] = hashlib.file_digest(f, "sha256").hexdigest()
    receipt = {
        "instrument": args.instrument,
        "run_id": args.run_id,
        "start": args.start,
        "end_exclusive": args.end,
        "capital": args.capital,
        "currency": args.currency,
        "baseline_name": args.baseline_name,
        "baseline_capital": baseline_capital if args.baseline_account else None,
        "last_equity": float(daily.equity.iloc[-1]),
        "sessions": len(daily),
        "closed": int(daily.closed.sum()),
        "wins": int(daily.wins.sum()),
        "first_session": str(daily.index[0].date()),
        "last_session": str(daily.index[-1].date()),
        "sha256": hashes,
        "confidence_intervals": "pointwise_asymptotic",
        "holm_family": "three_tests_per_run_per_bandwidth",
        "scope": "descriptive_historical",
    }
    receipt["drawdown"] = drawdown_episode(daily)
    correlation = (
        daily.strategy_return.corr(daily.asset_return)
        if daily.strategy_return.nunique() > 1 and daily.asset_return.nunique() > 1
        else None
    )
    receipt["daily_return_correlation"] = correlation
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as tmp:
        stage = Path(tmp) / "verified"
        stage.mkdir()
        for name, frame in tables.items():
            frame.to_csv(stage / f"{name}.csv", index=False)
        from render_review import render_review

        render_review(stage, tables, receipt)
        (stage / "review.md").write_text(review_note(daily, tables, receipt))
        (stage / "receipt.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
        )
        stage.rename(args.out)
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()
