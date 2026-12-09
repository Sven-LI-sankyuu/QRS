"""从时点面板构造行业、规模和市场敏感度，保持输入网格且禁止未来填充。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from qrs.data.assets.feeds import get_feed
from qrs.data.research.pit_panel import PITDataPanel


def pit_raw_prices(panel: PITDataPanel) -> pd.DataFrame:
    """按已冻结价格合同选原始OHLC字段，原始行情列显式映射为raw前缀。"""
    prices = panel.prices
    definition = get_feed(panel.request.price_feed.split("@")[0], panel.settings)
    if definition.price_adjustment == "raw":
        prices = prices.rename(
            columns={name: f"raw_{name}" for name in ("open", "high", "low", "close")}
        )
    return prices


def rolling_beta(
    prices: pd.DataFrame, benchmark: pd.Series, window: int
) -> pd.DataFrame:
    """用截至当日的完整收益窗口估计带截距市场模型的斜率。"""
    if type(window) is not int or window < 2:
        raise ValueError("beta_window 必须为至少2的整数")
    returns = prices.pct_change(fill_method=None)
    market = benchmark.reindex(prices.index).pct_change(fill_method=None)
    variance = market.rolling(window, min_periods=window).var()
    return (
        returns.rolling(window, min_periods=window)
        .cov(market)
        .div(variance.where(variance > 0), axis=0)
    )


def build_pit_exposures(
    panel: PITDataPanel, beta_window: int = 60, *, size_proxy_column: str | None = None
) -> pd.DataFrame:
    """构建同日暴露；规模代理须显式指定，缺少规模输入保留可审计缺失。"""
    prices = pit_raw_prices(panel)
    result = pd.DataFrame(index=prices.index)
    if panel.request.industry_feed:
        industry = panel.industry
        column = "industry" if "industry" in industry else "sic"
        result["industry"] = industry[column].reindex(result.index)
    if panel.request.financial_feed:
        facts = panel.fundamentals().reindex(result.index)
    else:
        facts = pd.DataFrame(index=result.index)
    if "market_cap" in facts:
        cap, source = facts.market_cap, "market_cap"
    elif "shares" in facts:
        cap, source = prices.raw_close * facts.shares, "raw_close * PIT shares"
    elif size_proxy_column is not None:
        if size_proxy_column not in facts:
            raise ValueError(f"规模代理字段缺失: {size_proxy_column}")
        cap, source = facts[size_proxy_column], f"explicit proxy: {size_proxy_column}"
    else:
        cap, source = (
            pd.Series(np.nan, index=result.index),
            "missing_market_cap_or_shares",
        )
    result["log_market_cap"] = np.log(cap.where(cap > 0))
    if panel.request.benchmark_feed:
        benchmark = panel.benchmark
        if benchmark.index.get_level_values("symbol").nunique() != 1:
            raise ValueError("市场 Beta 要求恰好一个冻结基准")
        close = prices.adjclose.unstack("symbol")
        market = benchmark.adjclose.droplevel("symbol")
        beta = rolling_beta(close, market, beta_window)
        result["beta"] = beta.stack(future_stack=True).reindex(result.index)
    result.attrs["size_source"] = source
    result.attrs["beta_window"] = beta_window
    return result
