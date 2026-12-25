"""从冻结时点面板构建完整研究网格，保留原始价量和输入时间证据。"""

from __future__ import annotations

import exchange_calendars as xcals
import numpy as np
import pandas as pd

from qrs.data.research.pit_panel import PITDataPanel


def raw_prices(panel: PITDataPanel) -> pd.DataFrame:
    """从冻结合同识别原始价格列，保持供应商字段与研究价格分列。"""
    prices = panel.prices
    if panel.contract.price_adjustment == "raw":
        prices = prices.rename(
            columns={name: f"raw_{name}" for name in ("open", "high", "low", "close")}
        )
    return prices


def _assets_prior_year(panel: PITDataPanel) -> pd.Series:
    """选择同一财政期末的上年已知资产，披露与修订逐日受决策屏障约束。"""
    ref = panel.request.financial_feed
    if ref is None:
        raise ValueError("资产同比要求financial_feed")
    raw = panel._load(ref, observations=True)
    metric = "metric" if "metric" in raw else "concept"
    raw = raw.loc[raw[metric].eq("assets")].copy()
    records = []
    for day, decision in panel.decisions.items():
        known = raw.loc[raw.available_at.le(decision)]
        if "reported_at" in known:
            known = known.loc[pd.to_datetime(known.reported_at, utc=True).le(decision)]
        if "symbol" not in known:
            known = known.merge(
                panel._sec_issuers(ref, decision), on="cik", validate="many_to_many"
            )
        known = known.sort_values(
            ["symbol", "period_end", "available_at"]
        ).drop_duplicates(["symbol", "period_end"], keep="last")
        for symbol, facts in known.groupby("symbol"):
            latest = facts.iloc[-1]
            prior_end = (
                (pd.Timestamp(latest.period_end) - pd.DateOffset(years=1))
                .date()
                .isoformat()
            )
            previous = facts.loc[facts.period_end.astype(str).eq(prior_end)]
            records.append(
                {
                    "date": day,
                    "symbol": symbol,
                    "assets_prior_year": float(previous.value.iloc[-1])
                    if not previous.empty
                    else np.nan,
                }
            )
    if not records:
        return pd.Series(
            dtype=float,
            index=pd.MultiIndex.from_arrays([[], []], names=["date", "symbol"]),
        )
    return pd.DataFrame(records).set_index(["date", "symbol"]).assets_prior_year


def panel_frames(
    panel: PITDataPanel, *, require_asset_growth: bool = False
) -> dict[str, pd.DataFrame]:
    """构建完整交易网格，拆股复权与原始价量分开，缺日不前填。"""
    grid = pd.MultiIndex.from_product(
        [panel.decisions, panel.symbols], names=["date", "symbol"]
    )
    prices = raw_prices(panel).reindex(grid)
    for required in [
        "adjclose",
        "raw_close",
        "raw_open",
        "raw_high",
        "raw_low",
        "volume",
    ]:
        if required not in prices:
            raise ValueError(f"PIT研究行情缺少明确口径字段: {required}")
    ratio = prices.adjclose / prices.raw_close
    result = pd.DataFrame(index=grid)
    for name in ("open", "high", "low", "close"):
        result[name] = prices[f"raw_{name}"] * ratio
    result["raw_close"], result["raw_volume"] = prices.raw_close, prices.volume
    result["volume"] = prices.volume
    result["source_volume"] = prices.volume / ratio
    for field in ("source_available_at", "reported_at", "retrieved_at"):
        if field in prices:
            result[field] = prices[field]
    if "amt" in prices:
        result["amt"] = prices.amt
    if "vwap" in prices:
        result["vwap"] = prices.vwap * ratio
    elif "amt" in prices:
        result["vwap"] = prices.amt / prices.volume.where(prices.volume > 0) * ratio
    if panel.universe is not None or panel.contract.topic == "cn_equity":
        _session_membership(panel, result)
    if panel.contract.topic == "cn_equity" and panel.frequency == "1d":
        _china_session_prices(result)
    if panel.request.margin_feed:
        result = result.join(panel.margin)
    if panel.request.financial_feed:
        fundamentals = panel.fundamentals()
        result = result.join(fundamentals)
        if "market_cap" not in result and "shares" in result:
            result["market_cap"] = prices.raw_close * result.shares
        if require_asset_growth:
            result["assets_prior_year"] = _assets_prior_year(panel).reindex(grid)
    if panel.request.benchmark_feed:
        benchmark = panel.benchmark
        if benchmark.index.get_level_values("symbol").nunique() != 1:
            raise ValueError("经典风险因子要求一个冻结基准")
        result["benchmark_close"] = result.index.get_level_values("date").map(
            benchmark.adjclose.droplevel("symbol")
        )
    if panel.request.industry_feed:
        industry = panel.industry.reindex(grid)
        for level in ("sector", "industry", "subindustry"):
            if level in industry:
                result[level] = industry[level]
    decisions = pd.Series(
        result.index.get_level_values("date").map(panel.decisions), index=grid
    )
    # 辅助事实按决策时刻对齐，以该时刻作为可见上界，避免回推到更早的行情发布时刻。
    result["available_at"] = decisions
    result["decision_at"] = decisions
    calendar = xcals.get_calendar(
        panel.contract.calendar,
        start=panel.request.start,
        end=panel.request.end_exclusive,
    )
    actual_closes = (
        result.index.get_level_values("date").map(
            lambda day: (
                pd.Timestamp(day, tz="UTC") + pd.Timedelta(days=1)
                if panel.contract.calendar == "24/7"
                else calendar.session_close(day)
            )
        )
        if panel.frequency == "1d"
        else result.available_at
    )
    result["observed_at"] = actual_closes
    result["datetime"] = actual_closes
    frames = {
        symbol: result.xs(symbol, level="symbol")
        .reset_index()
        .assign(instrument_id=symbol)
        for symbol in panel.symbols
    }

    for frame in frames.values():
        frame.attrs["research_contract"] = panel.contract.model_dump(mode="json")
        frame.attrs["availability_bound"] = (
            "decision_at; conservative upper bound for combined PIT dependencies"
        )
    return frames


def _session_membership(panel, result):
    """沿决策网格保留比较全集与已知停牌，覆盖率不依赖因子输出。"""
    active = panel.universe_mask.stack().reindex(result.index)
    member = panel.comparison_mask.stack().reindex(result.index)
    if active.isna().any() or member.isna().any():
        raise ValueError("交易状态网格不完整")
    result["in_comparison"] = member
    result["suspended"] = member & ~active


def _china_session_prices(result):
    """保留原始估值，阻止停牌或不在池内的开收盘价参与成交标签。"""
    active = result.in_comparison & ~result.suspended
    prices = ["open", "high", "low", "close"]
    tradable = result.loc[active, [*prices, "raw_volume"]]
    if not np.isfinite(tradable).all().all() or tradable.le(0).any().any():
        raise ValueError("中国股票可交易场次缺少有效行情")
    if result.loc[result.suspended, "raw_volume"].fillna(0).ne(0).any():
        raise ValueError("中国股票停牌状态与成交量冲突")
    result.loc[~active, prices] = np.nan
