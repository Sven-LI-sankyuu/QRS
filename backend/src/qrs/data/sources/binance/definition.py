"""登记 Binance 现货、USDT 永续成交行情、标记价及结算费率的独立合同。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from qrs.data.assets.feeds import DataFeedDefinition


def binance_feeds(
    definition_factory: type[DataFeedDefinition] | None = None,
) -> tuple[DataFeedDefinition, ...]:
    """按市场和用途区分身份；资金费率为实际结算事件，不补成固定八小时。"""
    if definition_factory is None:
        from qrs.data.assets.feeds import DataFeedDefinition

        definition_factory = DataFeedDefinition
    definitions = []
    topics = {
        "spot": "现货成交价",
        "usdt_perpetual": "USDT 永续成交价",
        "usdt_mark": "USDT 永续标记价",
    }
    frequencies = {"1d": "日线", "4h": "4 小时", "1h": "1 小时"}
    for topic in ("spot", "usdt_perpetual", "usdt_mark"):
        for frequency in ("1d", "4h", "1h"):
            definitions.append(
                definition_factory(
                    feed_id=f"binance.{topic}.{frequency}.raw",
                    name=f"Binance · {topics[topic]} · {frequencies[frequency]}",
                    provider="binance",
                    topic=topic,
                    data_kind="mark_price_bars"
                    if topic == "usdt_mark"
                    else "crypto_bars",
                    frequency=frequency,
                    price_adjustment="none",
                    time_basis="bar_start",
                    currency="USDT",
                    calendar="24/7",
                    timezone="UTC",
                    partition_granularity="month",
                )
            )
    definitions.append(
        definition_factory(
            feed_id="binance.usdt_funding.event",
            name="Binance · USDT 永续实际结算费率",
            provider="binance",
            topic="usdt_funding",
            data_kind="funding_rate",
            frequency="event",
            price_adjustment="none",
            time_basis="observed_at",
            currency="USDT",
            calendar="24/7",
            timezone="UTC",
            partition_granularity="month",
        )
    )
    return tuple(definitions)
