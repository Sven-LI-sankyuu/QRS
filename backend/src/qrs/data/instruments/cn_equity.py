"""读取有时点证据的沪深交易条件和除权事实，仅用于离线意图和账务核对。

涨跌价、数量单位、费用与可卖数量必须来自本次证券和交易日的明确输入。
不推定板块历史规则，也不从日线推断排队顺序或成交。
"""

from datetime import date, datetime
from decimal import Decimal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .calendar import calendar_for_range


class SessionTerms(BaseModel):
    """本次下达意图时可核实的单一证券交易条件，金额按人民币计。"""

    model_config = ConfigDict(
        extra="forbid", frozen=True, allow_inf_nan=False, str_strip_whitespace=True
    )
    symbol: str = Field(pattern=r"^[A-Z0-9]+\.(SSE|SZSE)$")
    board: str = Field(min_length=1)
    session: date
    available_at: AwareDatetime
    revision: str = Field(min_length=1)
    suspended: bool = Field(strict=True)
    lower: Decimal = Field(gt=0)
    upper: Decimal = Field(gt=0)
    tick: Decimal = Field(gt=0)
    lot: int = Field(gt=0, strict=True)
    sellable: int = Field(ge=0, strict=True)
    buy_fee_rate: Decimal = Field(ge=0, lt=1)
    sell_fee_rate: Decimal = Field(ge=0, lt=1)

    @model_validator(mode="after")
    def valid_limits(self):
        """只接收已核对有价格限制和整手交易的样本。"""
        if self.lower >= self.upper or self.lower % self.tick or self.upper % self.tick:
            raise ValueError("价格上下限或报价精度不符")
        return self

    def check_clock(self, signal_date: date, at: datetime):
        """仅接受前一交易日收盘信号在下一交易日开盘的禁发送检查。"""
        calendar = calendar_for_range("XSHG", signal_date, self.session)
        if (
            at.tzinfo is None
            or at < self.available_at
            or not calendar.is_session(self.session)
            or calendar.previous_session(self.session).date() != signal_date
            or calendar.session_open(self.session) != at
        ):
            raise ValueError("交易条件尚未知或信号与开盘场次错位")


class Distribution(BaseModel):
    """单次送转和现金分红，股数与现金到账各有独立时钟。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    event_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    available_at: AwareDatetime
    ex_at: AwareDatetime
    shares_at: AwareDatetime
    cash_at: AwareDatetime
    cash_per_share: Decimal = Field(ge=0)
    share_ratio: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def valid_clocks(self):
        """拒绝未经核实的除权前到账。"""
        if min(self.cash_at, self.shares_at) < self.ex_at:
            raise ValueError("现金或股份到账早于除权")
        return self


def distribution_at(releases: list[Distribution], at: datetime, record_shares: int):
    """对同一事件按当时版本从登记股数重算累计权益，不叠加修订或复权收益。"""
    if (
        at.tzinfo is None
        or type(record_shares) is not int
        or record_shares < 0
        or len({v.event_id for v in releases}) != 1
    ):
        raise ValueError("分红事件身份、股数或决策时间无效")
    visible = [v for v in releases if v.available_at <= at]
    if len({v.available_at for v in visible}) != len(visible):
        raise ValueError("同一时刻存在冲突分红版本")
    event = max(visible, key=lambda v: v.available_at, default=None)
    if not event or at < event.ex_at:
        return dict(
            shares=record_shares,
            cash=Decimal(0),
            receivable=Decimal(0),
            pending_shares=0,
        )
    entitlement = record_shares * event.cash_per_share
    shares = record_shares * event.share_ratio
    if shares != int(shares):
        raise ValueError("缺少零碎股处置证据")
    return dict(
        shares=int(shares) if at >= event.shares_at else record_shares,
        pending_shares=0 if at >= event.shares_at else int(shares) - record_shares,
        cash=entitlement if at >= event.cash_at else Decimal(0),
        receivable=entitlement if at < event.cash_at else Decimal(0),
    )
