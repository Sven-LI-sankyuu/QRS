"""将已对账的单品种复盘结果排成离线三线表和论文风格图。

读取公共命令的五张表和运行凭据，保持同源价格和可执行基线的身份。
图表使用无窗口的 Matplotlib 画布，可在独立技能目录中使用。
"""

from __future__ import annotations

import re
from html import escape
from pathlib import Path
from textwrap import shorten

import numpy as np
import pandas as pd
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import (
    AutoDateLocator,
    ConciseDateFormatter,
    DateFormatter,
    date2num,
)
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.text import Text
from matplotlib.ticker import FixedLocator, FuncFormatter, MaxNLocator, PercentFormatter

STRATEGY = "#174966"
PRICE = "#a35a27"
BASELINE = "#43664b"
GRID = "#dce4e8"
INK = "#223641"

TESTS = {
    "same_day_price_beta": ("同日价格回归系数", "Same-day price beta", "Ratio"),
    "slow_up_minus_down_bp": (
        "慢趋势上行减下行",
        "Slow up minus down",
        "bp per session",
    ),
    "high_minus_low_vol_bp": (
        "高波动减低波动",
        "High minus low volatility",
        "bp per session",
    ),
}
AXES = {
    "slow_trend": ("慢趋势", "Slow trend"),
    "local_trend": ("局部走势", "Local trend"),
    "volatility": ("波动", "Volatility"),
}
STATES = {
    "up": ("上行", "Up"),
    "down": ("下行", "Down"),
    "flat": ("持平", "Flat"),
    "range": ("震荡", "Range"),
    "transition": ("过渡", "Transition"),
    "trend_up": ("上行趋势", "Up trend"),
    "trend_down": ("下行趋势", "Down trend"),
    "high": ("高", "High"),
    "middle": ("中", "Middle"),
    "low": ("低", "Low"),
    "unknown": ("未知", "Unknown"),
}
ASSESSMENTS = {
    "association_at_5pct": "两档均达到 5%",
    "bandwidth_sensitive": "对带宽敏感",
    "not_significant": "未检出",
    "insufficient": "证据不足",
}
REASONS = {
    "state_absent": "缺少对照状态",
    "insufficient_sessions_or_episodes": "状态日数或连续段不足",
    "insufficient_sessions": "交易日不足",
    "constant_price": "对照价格无变化",
    "zero_estimated_sampling_error": "估计抽样误差为零",
}

STYLE = """
:root { color-scheme: light; --ink: #223641; --line: #70838d; }
body { margin: 2.5rem auto 4rem; padding: 0 1.5rem; max-width: 76rem;
       color: var(--ink); background: #fff;
       font: 16px/1.58 Georgia, "Noto Serif CJK SC", "Songti SC", SimSun, serif; }
h1 { font-size: 2.1rem; margin: 0 0 .3rem; line-height: 1.2; overflow-wrap: anywhere; }
h2 { margin: 2.1rem 0 .45rem; font-size: 1.28rem; }
p { margin: .4rem 0; }
.meta, .note { color: #465c68; font-size: .91rem; overflow-wrap: anywhere; }
.scroller { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; border-top: 2px solid var(--ink);
        border-bottom: 2px solid var(--ink); font-variant-numeric: tabular-nums; }
thead { border-bottom: 1px solid var(--line); }
th, td { padding: .4rem .55rem; text-align: right; white-space: nowrap; }
th:first-child, td:first-child { text-align: left; }
tbody td { vertical-align: top; }
@media print { body { margin: 0; padding: 0; }
  tr { break-inside: avoid; } .scroller { overflow: visible; }
  th, td { padding: .25rem .3rem; font-size: 9pt; } }
"""


def cell(value, kind: str = "") -> str:
    """以展示精度输出数值，缺值另用长横线表示。"""
    if pd.isna(value):
        return "—"
    if kind == "return":
        return f"{value:+.2%}"
    if kind == "rate":
        return f"{value:.1%}"
    if kind == "money":
        return f"{value:,.2f}"
    if kind == "effect":
        return f"{value:+.4g}"
    if kind == "p":
        return f"{value:.3g}"
    return str(value)


def html_table(rows: pd.DataFrame, title: str, note: str = "") -> str:
    """输出转义后的语义表格，分隔线由页面内嵌样式定义。"""
    markup = rows.to_html(index=False, border=0, escape=True, na_rep="—")
    detail = f'<p class="note">{escape(note)}</p>' if note else ""
    return f'<h2>{escape(title)}</h2><div class="scroller">{markup}</div>{detail}'


def period_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """保留实际自然周月边界、收益、回撤、盈亏及闭仓样本。"""
    result = pd.DataFrame(
        {
            "自然期": frame.period,
            "实际起日": frame.first_day,
            "实际止日": frame.last_day,
            "观察日": frame.sessions,
            "策略": frame.strategy_return.map(lambda v: cell(v, "return")),
            "标的报价": frame.asset_return.map(lambda v: cell(v, "return")),
        }
    )
    if "baseline_return" in frame:
        result["账户基线"] = frame.baseline_return.map(lambda v: cell(v, "return"))
    result["净盈亏"] = frame.net_pnl.map(lambda v: cell(v, "money"))
    result["日终回撤"] = frame.daily_drawdown.map(lambda v: cell(v, "return"))
    result["盈利／闭仓"] = [
        f"{w}/{n}" for w, n in zip(frame.wins, frame.closed, strict=True)
    ]
    result["胜率"] = frame.win_rate.map(lambda v: cell(v, "rate"))
    result["窗口边界"] = [
        "／".join(label for value, label in [(start, "首"), (end, "尾")] if value)
        or "—"
        for start, end in zip(
            frame.touches_run_start, frame.touches_run_end, strict=True
        )
    ]
    return result


def tables_html(daily: pd.DataFrame, tables: dict, receipt: dict, currency: str) -> str:
    """编排概览、周月明细、市场状态和预设关系的三线表。"""
    final_equity = daily.equity.iloc[-1]
    capital = receipt["capital"]
    overview = {
        "观察窗": f"{receipt['first_session']} 至 {receipt['last_session']}",
        "观察日": receipt["sessions"],
        "期初权益": cell(capital, "money"),
        "期末权益": cell(final_equity, "money"),
        "净盈亏": cell(final_equity - capital, "money"),
        "策略收益": cell(final_equity / capital - 1, "return"),
        "标的报价变化": cell(
            daily.market_close.iloc[-1] / daily.market_start.iloc[0] - 1, "return"
        ),
        "最大日终回撤": cell(receipt["drawdown"]["max_drawdown"], "return"),
        "盈利／闭仓": f"{receipt['wins']}/{receipt['closed']}",
        "净胜率": cell(
            receipt["wins"] / receipt["closed"] if receipt["closed"] else None, "rate"
        ),
    }
    if "baseline_equity" in daily:
        overview["账户基线收益"] = cell(
            daily.baseline_equity.iloc[-1] / receipt["baseline_capital"] - 1, "return"
        )
    sections = [
        html_table(
            pd.DataFrame([overview]),
            "窗口表现",
            "金额单位为 "
            + currency
            + "。同源标的报价仅作价格参照，无可投资产品的收益含义。",
        )
    ]
    period_note = "列示实际观察边界，首尾周月可能仅有部分覆盖。回撤以区间期初及区间内日终权益计算。"
    sections.extend(
        html_table(period_rows(tables[key]), title, period_note)
        for key, title in [("weekly", "自然周"), ("monthly", "自然月")]
    )
    regimes = tables["regimes"]
    state = pd.DataFrame(
        {
            "市场状态": [
                f"{AXES[a][0]}／{STATES[s][0]}"
                for a, s in zip(regimes.axis, regimes.label, strict=True)
            ],
            "观察日": regimes.sessions,
            "连续段": regimes.episodes,
            "净盈亏": regimes.net_pnl.map(lambda v: cell(v, "money")),
            "策略日均（基点）": regimes.mean_daily_bp.map(lambda v: cell(v, "effect")),
            "报价日均（基点）": regimes.mean_asset_bp.map(lambda v: cell(v, "effect")),
            "盈利／闭仓": [
                f"{w}/{n}" for w, n in zip(regimes.wins, regimes.closed, strict=True)
            ],
            "胜率": regimes.win_rate.map(lambda v: cell(v, "rate")),
        }
    )
    sections.append(
        html_table(
            state, "市场状态", "状态以观察日前已知行情定义。闭仓和净胜率按平仓日归属。"
        )
    )
    rel = tables["relationships"]
    relationships = pd.DataFrame(
        {
            "关系": rel.test.map(lambda key: TESTS[key][0]),
            "带宽（日）": rel.lag,
            "观察日": rel.sessions,
            "组日数": rel.group_counts,
            "组段数": rel.group_episodes,
            "估计": rel.estimate.map(lambda v: cell(v, "effect")),
            "95% 区间": [
                f"[{cell(lo, 'effect')}, {cell(hi, 'effect')}]"
                if pd.notna(lo) and pd.notna(hi)
                else "—"
                for lo, hi in zip(rel.lo95, rel.hi95, strict=True)
            ],
            "校正 p 值": rel.p_holm.map(lambda v: cell(v, "p")),
            "综合判定": rel.assessment.map(lambda v: ASSESSMENTS.get(v, v)),
            "限制": rel.reason.map(
                lambda v: REASONS.get(
                    str(v).split(" ", 1)[0], "—" if pd.isna(v) or not v else str(v)
                )
            ),
        }
    )
    sections.append(
        html_table(
            relationships,
            "关系估计与不确定性",
            "同日回归系数以比率表示，状态均值差以基点／日表示。95% 为逐项近似区间。"
            "校正 p 值在同带宽内对预设关系作 Holm 校正。长横线表示缺失或不适用。",
        )
    )
    instrument = escape(str(receipt["instrument"]))
    run_id = escape(str(receipt["run_id"]))
    start, end = (escape(str(receipt[k])) for k in ("start", "end_exclusive"))
    baseline = receipt.get("baseline_name")
    baseline_note = (
        f'<p class="meta">执行基线 {escape(str(baseline))}</p>'
        if baseline is not None
        else ""
    )
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{instrument} · 单策略复盘</title><style>{STYLE}</style>
<body><main>
<h1>{instrument} 单策略复盘</h1>
<p class="meta">运行 {run_id} · 请求窗 {start} 至 {end}（不含结束日）</p>
{baseline_note}
{"".join(sections)}
<h2>其他原因</h2><p><a href="review.md">查看复盘与尚待验证的解释</a></p>
</main></body></html>
"""


def figure(
    rows: int,
    cols: int,
    size: tuple,
    title: str,
    receipt: dict,
    *,
    sharex: bool = False,
    height_ratios: tuple | None = None,
):
    """为数据、图例与运行身份分配独立区域，避免共享排版时文字重叠。"""
    fig = Figure(figsize=size, layout="constrained", facecolor="white")
    FigureCanvasAgg(fig)
    grid = fig.add_gridspec(
        rows + 1, cols, height_ratios=[*(height_ratios or (1,) * rows), 0.16]
    )
    axes = np.empty((rows, cols), dtype=object)
    for row, col in np.ndindex(axes.shape):
        parent = axes[0, col] if sharex and row else None
        ax = axes[row, col] = fig.add_subplot(grid[row, col], sharex=parent)
        ax.set_axisbelow(True)
        ax.grid(axis="y", color=GRID, linewidth=0.6)
        ax.tick_params(
            colors=INK, labelsize=9, length=3, labelbottom=not sharex or row == rows - 1
        )
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color("#9babb3")
    legend = fig.add_subplot(grid[-1, :])
    legend.set_axis_off()
    fig.suptitle(title, fontsize=17, fontweight="bold", color=INK)
    instrument = chart_label(
        receipt["instrument"], "Instrument identity in tables.html", 92
    )
    observation = f"{receipt['first_session']} to {receipt['last_session']}"
    n = receipt["sessions"]
    count = "1 session" if n == 1 else f"{n} sessions"
    fig.supxlabel(f"{instrument}  |  {observation}  |  {count}", fontsize=9, color=INK)
    return fig, axes, legend


def chart_label(value, fallback: str, width: int) -> str:
    """使用输入中的可用字母标识品种，完整原名写在表格和 PNG 元数据。"""
    label = re.sub(r"[^ -~]+", " ", str(value or "")).strip(" /|-")
    if not re.search(r"[A-Za-z0-9]", label):
        return fallback
    return shorten(label, width=width, placeholder="...") or label[:width]


def save(fig: Figure, path: Path, receipt: dict) -> None:
    """固定本地英文字体，以固定画布输出白底 PNG 并释放图形。"""
    for label in fig.findobj(match=Text):
        label.set_fontfamily("DejaVu Sans")
        label.set_parse_math(False)
    fig.savefig(
        path,
        dpi=165,
        facecolor="white",
        metadata={
            "Title": str(receipt["instrument"]),
            "Description": f"{receipt['run_id']} | {receipt['first_session']} to {receipt['last_session']}",
        },
    )
    fig.clear()


def dates_axis(ax, dates: pd.DatetimeIndex) -> None:
    """为真实日期布置稀疏刻度，并给单日运行留出开盘和收盘空间。"""
    if len(dates) == 1:
        anchor = date2num(dates[0])
        ax.xaxis.set_major_locator(FixedLocator([anchor]))
        ax.xaxis.set_major_formatter(DateFormatter("%d %b %Y"))
        ax.set_xlim(anchor - 0.75, anchor + 0.75)
    else:
        ticks = AutoDateLocator(minticks=3, maxticks=7)
        ax.xaxis.set_major_locator(ticks)
        ax.xaxis.set_major_formatter(ConciseDateFormatter(ticks))
        ax.margins(x=0.02)


def equity_figure(
    path: Path, daily: pd.DataFrame, receipt: dict, currency: str
) -> None:
    """画策略净值、同源价格指数、累计盈亏和日终回撤，显式纳入期初。"""
    fig, axes, legend = figure(
        3,
        1,
        (9.8, 7.4),
        "Account and price reference",
        receipt,
        sharex=True,
        height_ratios=(1.5, 1, 1),
    )
    top, middle, bottom = axes[:, 0]
    dates = pd.DatetimeIndex(daily.index)
    x = dates.insert(0, dates[0])
    capital = receipt["capital"]
    equity = np.r_[capital, daily.equity]
    quoted = np.r_[daily.market_start.iloc[0], daily.market_close]
    top.axhline(100, color=GRID, linewidth=0.8)
    top.plot(
        x, 100 * equity / capital, color=STRATEGY, lw=1.55, label="Strategy equity"
    )
    top.plot(
        x,
        100 * quoted / quoted[0],
        color=PRICE,
        lw=1.25,
        linestyle="--",
        label="Price reference (non-investable)",
    )
    if "baseline_equity" in daily:
        baseline = receipt["baseline_capital"]
        top.plot(
            x,
            100 * np.r_[baseline, daily.baseline_equity] / baseline,
            color=BASELINE,
            lw=1.2,
            linestyle="-.",
            label=chart_label(receipt.get("baseline_name"), "Account baseline", 42),
        )
    top.plot(
        x[0],
        100,
        "o",
        color=INK,
        markerfacecolor="none",
        markersize=6.0,
        zorder=6,
        label="Opening values",
    )
    top.set_ylabel("Index (start = 100)")
    legend.legend(
        *top.get_legend_handles_labels(),
        loc="center",
        ncols=4,
        frameon=False,
        fontsize=8.5,
    )
    pnl = equity - capital
    middle.axhline(0, color="#9babb3", lw=0.8)
    middle.plot(x, pnl, color=STRATEGY, lw=1.35)
    axis_currency = (
        currency
        if re.fullmatch(r"[A-Za-z0-9 ._-]{1,24}", currency)
        else "account currency"
    )
    middle.set_ylabel(f"Cumulative P&L\n({axis_currency})")
    middle.yaxis.set_major_locator(MaxNLocator(nbins=4))
    middle.yaxis.set_major_formatter(
        FuncFormatter(
            lambda value, _: f"{value:,.6g}" if abs(value) < 1 else f"{value:,.0f}"
        )
    )
    drawdown = equity / np.maximum.accumulate(equity) - 1
    bottom.axhline(0, color="#9babb3", lw=0.8)
    bottom.plot(x, drawdown, color=STRATEGY, lw=1.15)
    bottom.fill_between(x, 0, drawdown, color=STRATEGY, alpha=0.17)
    bottom.set_ylabel("Drawdown")
    bottom.yaxis.set_major_formatter(PercentFormatter(1, decimals=None))
    bottom.yaxis.set_major_locator(MaxNLocator(nbins=4))
    bottom.set_xlabel("Observation date · account marks use session closes")
    for ax, y in zip(
        (top, middle, bottom), (100 * equity / capital, pnl, drawdown), strict=True
    ):
        ax.plot(x[-1], y[-1], "o", color=STRATEGY, markersize=3.8, zorder=5)
    if not np.any(pnl):
        middle.set_ylim(-1, 1)
    if not np.any(drawdown):
        bottom.set_ylim(-0.005, 0.0003)
    dates_axis(bottom, dates)
    save(fig, path, receipt)


def periods_figure(path: Path, tables: dict, receipt: dict) -> None:
    """按周月实际终点显示策略与对照的收益及片段内回撤。"""
    fig, axes, legend = figure(
        2, 2, (11.3, 6.7), "Performance by observation period", receipt, sharex=True
    )
    handles = []
    for col, (key, title) in enumerate([("weekly", "Week"), ("monthly", "Month")]):
        data = tables[key]
        x = pd.DatetimeIndex(pd.to_datetime(data.last_day))
        top, bottom = axes[:, col]
        top.set_title(title, fontsize=12, loc="left", color=INK)
        top.axhline(0, color="#9babb3", lw=0.8)
        lines = [
            ("strategy_return", "Strategy", STRATEGY, "-", "o"),
            ("asset_return", "Price reference (non-investable)", PRICE, "--", "D"),
        ]
        if "baseline_return" in data:
            name = chart_label(receipt.get("baseline_name"), "Account baseline", 42)
            lines.append(("baseline_return", name, BASELINE, "-.", "s"))
        handles = [
            top.plot(
                x,
                data[column],
                color=color,
                ls=dashes,
                lw=0.85 if len(data) > 60 else 1.2,
                marker=None if len(data) > 60 else marker,
                markerfacecolor=color if marker == "o" else "none",
                ms=2.7 if marker == "o" else 4.0,
                label=name,
            )[0]
            for column, name, color, dashes, marker in lines
        ]
        top.set_ylabel("Period return")
        bar_width = 4.4 if key == "weekly" else 18
        bottom.bar(
            x,
            data.daily_drawdown,
            width=0.5 if len(data) == 1 else bar_width,
            color=STRATEGY,
            alpha=0.82,
        )
        if len(data) <= 60:
            bottom.plot(x, data.daily_drawdown, "o", color=STRATEGY, markersize=2.6)
        bottom.axhline(0, color="#9babb3", lw=0.8)
        bottom.set_ylabel("Period drawdown")
        bottom.set_xlabel("Last observed date in period")
        for ax in (top, bottom):
            ax.yaxis.set_major_formatter(PercentFormatter(1, decimals=None))
            ax.yaxis.set_major_locator(MaxNLocator(nbins=5))
        if data.daily_drawdown.eq(0).all():
            bottom.set_ylim(-0.005, 0.0003)
        dates_axis(bottom, x)
    legend.legend(
        handles=handles, loc="center", ncols=len(handles), frameon=False, fontsize=8.5
    )
    save(fig, path, receipt)


def evidence_figure(path: Path, tables: dict, receipt: dict) -> None:
    """同时呈现市场状态覆盖及三个独立刻度上的效应与区间。"""
    fig, axes, legend = figure(
        2, 3, (12.5, 7.2), "Market states and statistical evidence", receipt
    )
    states = tables["regimes"]
    effects = tables["relationships"]
    for col, (axis, title) in enumerate(AXES.items()):
        ax = axes[0, col]
        data = states.loc[states.axis.eq(axis)]
        y = np.arange(len(data))
        ax.set_title(title[1], fontsize=12, loc="left", color=INK)
        ax.grid(False)
        ax.grid(axis="x", color=GRID, linewidth=0.6)
        ax.barh(
            y,
            data.sessions,
            color=[
                STRATEGY if label != "unknown" else "#a6b8c1" for label in data.label
            ],
        )
        ax.set_yticks(y, [STATES[label][1] for label in data.label])
        ax.invert_yaxis()
        ax.set_xlabel("Observed sessions")
        ax.xaxis.set_major_locator(MaxNLocator(nbins=4, integer=True))
        ax.set_xlim(0, max(1, data.sessions.max()) * 1.28)
        for i, n, episodes in zip(y, data.sessions, data.episodes, strict=True):
            ax.annotate(
                f"{n} ({episodes})",
                (n, i),
                xytext=(4, 0),
                textcoords="offset points",
                color=INK,
                va="center",
                fontsize=8.5,
            )
    for col, (metric, title) in enumerate(TESTS.items()):
        ax = axes[1, col]
        data = effects.loc[effects.test.eq(metric)].sort_values("lag")
        ax.set_title(title[1], fontsize=12, loc="left", color=INK)
        ax.grid(False)
        if data.estimate.notna().any():
            ax.axvline(0, color="#9babb3", lw=0.8)
            ax.grid(axis="x", color=GRID, linewidth=0.6)
        ax.set_yticks(np.arange(len(data)), [f"{lag} days" for lag in data.lag])
        ax.set_ylim(len(data) - 0.4, -0.65)
        ax.set_xlabel(title[2])
        ax.xaxis.set_major_locator(MaxNLocator(nbins=4))
        finite = [
            abs(float(value))
            for value in data[["estimate", "lo95", "hi95"]].to_numpy().ravel()
            if pd.notna(value)
        ]
        limit = max(finite, default=0.0) * 1.15 or 1.0
        ax.set_xlim(-limit, limit)
        if data.estimate.isna().all():
            ax.set_xticks([])
        for y, row in enumerate(data.itertuples()):
            if pd.notna(row.estimate):
                if pd.notna(row.lo95) and pd.notna(row.hi95):
                    ax.hlines(y, row.lo95, row.hi95, color=STRATEGY, lw=1.6)
                    ax.plot(row.estimate, y, "o", color=STRATEGY, ms=5)
                else:
                    ax.plot(
                        row.estimate,
                        y,
                        "o",
                        markerfacecolor="white",
                        markeredgecolor=STRATEGY,
                        ms=5,
                    )
            else:
                ax.text(
                    0.04,
                    y,
                    "No estimate",
                    transform=ax.get_yaxis_transform(),
                    color=INK,
                    va="center",
                    fontsize=8.5,
                )
    axes[0, 0].set_ylabel("State (episodes in parentheses)")
    handles = [
        Line2D(
            [],
            [],
            color=STRATEGY,
            marker="o",
            lw=1.15,
            label="Estimate and 95% interval",
        ),
        Line2D(
            [],
            [],
            color=STRATEGY,
            marker="o",
            markerfacecolor="white",
            lw=0,
            label="Estimate only (insufficient evidence)",
        ),
    ]
    legend.legend(handles=handles, loc="center", ncols=2, frameon=False, fontsize=9)
    save(fig, path, receipt)


def render_review(
    output_dir: Path, tables: dict[str, pd.DataFrame], receipt: dict
) -> None:
    """在调用方的暂存目录写入三线表、权益、周月和证据图。"""
    daily = tables["daily"]
    if "date" in daily:
        daily = daily.set_index(pd.DatetimeIndex(pd.to_datetime(daily.date)))
    currency = str(receipt.get("currency") or "account currency")
    (output_dir / "tables.html").write_text(
        tables_html(daily, tables, receipt, currency), encoding="utf-8"
    )
    equity_figure(output_dir / "equity.png", daily, receipt, currency)
    periods_figure(output_dir / "periods.png", tables, receipt)
    evidence_figure(output_dir / "evidence.png", tables, receipt)
