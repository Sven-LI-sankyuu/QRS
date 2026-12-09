"""区分外部账户的模拟和真实资金环境。"""

from __future__ import annotations

from enum import StrEnum


class TradingEnvironment(StrEnum):
    """区分 模拟与真实资金交易环境。"""

    PAPER = "paper"
    LIVE = "live"
