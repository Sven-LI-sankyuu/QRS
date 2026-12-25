"""表示活动报表实际提供的财务行，金额保持十进制，日期保持来源精度。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class Position:
    """一条账户汇总持仓，来源引用定位到原始节点和行。"""

    con_id: int
    symbol: str
    currency: str
    quantity: Decimal
    cost_price: Decimal
    mark_price: Decimal
    value: Decimal
    fx_rate: Decimal
    unrealized_pnl: Decimal
    source_ref: str


@dataclass(frozen=True)
class NetAsset:
    """实际日终净资产；未知持仓用 None，已确认空仓用空元组。"""

    day: date
    total: Decimal
    cash: Decimal
    stock: Decimal
    dividends: Decimal
    interest: Decimal
    positions: tuple[Position, ...] | None
    source_ref: str


@dataclass(frozen=True)
class CashBalance:
    """原币或基币现金及精确等式、来源舍入精度的独立验账证据。"""

    currency: str
    starting: Decimal
    ending: Decimal
    changes: tuple[tuple[str, Decimal], ...]
    detailed_commission: Decimal | None
    source_ref: str
    rounding_residual: Decimal = Decimal(0)
    rounding_terms: tuple[tuple[str, Decimal], ...] = ()


@dataclass(frozen=True)
class CashMovement:
    """报表中的真实现金活动，不预先决定收入或外部资金流归属。"""

    day: date
    kind: str
    symbol: str
    currency: str
    amount: Decimal
    fx_rate: Decimal
    raw_time: str
    transaction_id: str
    source_ref: str


@dataclass(frozen=True)
class BrokerFill:
    """券商逐笔成交，费用币种独立，原始时间没有时区时不补猜。"""

    day: date
    asset_category: str
    con_id: int
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    currency: str
    commission: Decimal
    commission_currency: str
    proceeds: Decimal
    realized_pnl: Decimal
    raw_time: str
    trade_id: str
    execution_id: str
    source_ref: str
    fx_rate_to_base: Decimal | None = None
    revision: tuple[str, ...] = ()


@dataclass(frozen=True)
class ActivityPeriod:
    """一个实际报表节点的期间与明细，缺失分区保持未知。"""

    start: date
    end: date
    generated_raw: str
    net_assets: tuple[NetAsset, ...]
    cash: tuple[CashBalance, ...]
    movements: tuple[CashMovement, ...] | None
    fills: tuple[BrokerFill, ...] | None
    recurring_raw: str
    opening_equity: Decimal | None = None
    external_flow_base: Decimal | None = None
    time_weighted_return: Decimal | None = None
    has_external_flows: bool | None = None


@dataclass(frozen=True)
class AccountActivity:
    """同一账户的已验账报表包，保留真实开户日及全部节点。"""

    account_digest: str
    environment: str
    currency: str
    opened: date | None
    raw_sha256: str
    periods: tuple[ActivityPeriod, ...]
