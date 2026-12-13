"""逐笔核对单合约、单档逐仓账户的标记、结算与成交，证据缺失或触及维持线即中止。

调用者提供已验证的连续标记序号及实际结算表。此处不推算结算间隔，不从小时线插值。
成交由原生撮合产生，本模块只按结算前余仓更新资产与风险。
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from qrs.brokers.adapters.simulated.accounting import ZERO, position_change
from qrs.data.instruments.binance import BinanceInstrument


class MarginTerms(BaseModel):
    """冻结适用于本次回放的单档逐仓保证金条件，离开档位须停止。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    instrument: BinanceInstrument
    mode: Literal["isolated_one_way"]
    revision: str = Field(min_length=1)
    effective_at: AwareDatetime
    end_exclusive: AwareDatetime
    leverage: int = Field(ge=1, strict=True)
    leverage_max: int = Field(ge=1, strict=True)
    notional_cap: Decimal = Field(gt=0)
    maintenance_rate: Decimal = Field(gt=0, lt=1)

    @model_validator(mode="after")
    def check_terms(self):
        """只接受零起点、无速算扣除、初始率高于维持率的首档。"""
        if (
            self.instrument.product != "usdt_perpetual"
            or self.leverage > self.leverage_max
            or self.leverage * self.maintenance_rate >= 1
            or self.effective_at < self.instrument.effective_at
            or self.end_exclusive <= self.effective_at
        ):
            raise ValueError("逐仓合约、档位或生效期无效")
        return self


@dataclass(frozen=True)
class MarginPosition:
    """保存上一次标记后的逐仓余额、净头寸及平均成本。"""

    wallet: Decimal
    quantity: Decimal = ZERO
    average: Decimal = ZERO
    sequence: int = 0
    at: datetime | None = None


def mark_perpetual(
    terms: MarginTerms,
    prior: MarginPosition,
    *,
    sequence: int,
    at: datetime,
    mark: Decimal,
    settlement: dict | None,
    next_settlement: datetime | None,
    delta: Decimal = ZERO,
    price: Decimal | None = None,
    fee: Decimal = ZERO,
):
    """先核对标记，再按持仓结算，最后处理同刻原生成交。每一步均检查维持保证金。"""
    instrument = terms.instrument
    if (
        sequence != prior.sequence + 1
        or at.utcoffset() is None
        or not terms.effective_at <= at < terms.end_exclusive
        or prior.at is not None
        and at <= prior.at
    ):
        raise ValueError("盘中标记缺口、乱序或保证金规格失效")
    if (
        not all(
            v.is_finite()
            for v in (mark, prior.wallet, prior.quantity, prior.average, delta, fee)
        )
        or mark <= 0
        or fee < 0
        or prior.average < 0
        or bool(prior.quantity) != bool(prior.average)
        or bool(delta) != (price is not None)
        or not delta
        and fee
    ):
        raise ValueError("逐仓账户或成交无效")
    if delta and (
        not price.is_finite()
        or price <= 0
        or delta % instrument.step
        or price % instrument.tick
    ):
        raise ValueError("原生成交不符合数量或价格步长")
    if (
        next_settlement is not None
        and next_settlement < at
        or (next_settlement == at) != (settlement is not None)
    ):
        raise ValueError("结算时点或覆盖缺失")

    def value(wallet, quantity, average):
        """用当时标记价和实际乘数重估，触及维持线即停止。"""
        units = quantity * instrument.multiplier
        notional = abs(units) * mark
        if notional >= terms.notional_cap:
            raise ValueError("超过已核实的保证金档位")
        unrealized = units * (mark - average)
        equity = wallet + unrealized
        initial = notional / terms.leverage
        maintenance = notional * terms.maintenance_rate
        if equity <= maintenance:
            raise ValueError(f"{at.isoformat()} 触及维持保证金，缺少强平执行证据")
        return dict(
            equity=equity,
            unrealized=unrealized,
            initial=initial,
            maintenance=maintenance,
            available=equity - initial,
            used_leverage=notional / equity,
            maintenance_to_equity=maintenance / equity,
        )

    before = value(prior.wallet, prior.quantity, prior.average)
    funding = ZERO
    rate = None
    if settlement is not None:
        rate = Decimal(str(settlement["funding_rate"]))
        if (
            settlement["timestamp"] != at
            or settlement["available_at"] != at
            or settlement["symbol"] != instrument.pair
            or not rate.is_finite()
            or settlement.get("mark_price") is None
            or Decimal(str(settlement["mark_price"])) != mark
        ):
            raise ValueError("结算费率、标记价或时刻证据不足")
        funding = -prior.quantity * instrument.multiplier * mark * rate
    wallet = prior.wallet + funding
    settled = value(wallet, prior.quantity, prior.average)
    held, average, realized = position_change(
        prior.quantity,
        prior.average,
        delta,
        price if delta else mark,
        instrument.multiplier,
    )
    wallet += realized - fee
    after = value(wallet, held, average)
    if (abs(held) > abs(prior.quantity) or held * prior.quantity < 0) and after[
        "available"
    ] < 0:
        raise ValueError("新增仓位初始保证金不足")
    return MarginPosition(wallet, held, average, sequence, at), dict(
        at=at,
        sequence=sequence,
        symbol=instrument.identity,
        revision=terms.revision,
        eligible=prior.quantity,
        rate=rate,
        mark=mark,
        funding=funding,
        realized=realized,
        commission=fee,
        wallet=wallet,
        before=before,
        settled=settled,
        after=after,
    )
