"""从交易所现行规格冻结场所、产品、币种和限价过滤器，按生效时间核实委托。"""

from decimal import ROUND_DOWN, Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class BinanceInstrument(BaseModel):
    """单一交易对的限价规则快照。规格的最早可用时间由采集或历史档案提供。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    venue: Literal["BINANCE"] = "BINANCE"
    product: Literal["spot", "usdt_perpetual"]
    base: str = Field(pattern=r"^[A-Z0-9]+$")
    quote: Literal["USDT"]
    settlement: Literal["USDT"]
    multiplier: Decimal = Field(gt=0)
    revision: str = Field(min_length=1)
    effective_at: AwareDatetime
    tick: Decimal = Field(gt=0)
    price_min: Decimal = Field(ge=0)
    price_max: Decimal = Field(ge=0)
    step: Decimal = Field(gt=0)
    minimum: Decimal = Field(gt=0)
    maximum: Decimal = Field(gt=0)
    notional_min: Decimal = Field(gt=0)
    notional_max: Decimal | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_bounds(self):
        """拒绝矛盾的价格、数量、名义金额和合约边界。"""
        if (
            self.maximum < self.minimum
            or self.price_max
            and self.price_max < self.price_min
            or self.notional_max
            and self.notional_max < self.notional_min
            or self.product == "spot"
            and self.multiplier != 1
            or self.base == self.quote
        ):
            raise ValueError("Binance 规格边界矛盾")
        return self

    @property
    def pair(self):
        """仅在供应商边界使用不含市场的交易对代码。"""
        return self.base + self.quote

    @property
    def identity(self):
        """保持同名现货与永续的资产身份互斥。"""
        return f"{self.venue}:{self.product}:{self.pair}"

    @classmethod
    def from_exchange(cls, row, *, product, revision, effective_at):
        """读取交易所 exchangeInfo，拒绝不在交易期或缺少限价规则的合约。"""
        if (
            row["status"] != "TRADING"
            or row["symbol"] != row["baseAsset"] + row["quoteAsset"]
        ):
            raise ValueError("交易对不可交易或资产不符")
        if product == "spot":
            if row.get("isSpotTradingAllowed") is not True:
                raise ValueError("未声明现货交易资格")
        elif row["contractType"] != "PERPETUAL" or row["marginAsset"] != "USDT":
            raise ValueError("仅接受 USDT 本位永续")
        filters = {item["filterType"]: item for item in row["filters"]}
        if len(filters) != len(row["filters"]):
            raise ValueError("重复过滤规则")
        price, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
        limits = [
            Decimal(filters[k]["minNotional" if product == "spot" else "notional"])
            for k in ("NOTIONAL", "MIN_NOTIONAL")
            if k in filters
        ]
        if not limits:
            raise ValueError("缺名义金额下限")
        return cls(
            product=product,
            base=row["baseAsset"],
            quote=row["quoteAsset"],
            settlement=row["quoteAsset"],
            revision=revision,
            effective_at=effective_at,
            multiplier=1,
            tick=price["tickSize"],
            price_min=price["minPrice"],
            price_max=price["maxPrice"],
            step=lot["stepSize"],
            minimum=lot["minQty"],
            maximum=lot["maxQty"],
            notional_min=max(limits),
            notional_max=filters.get("NOTIONAL", {}).get("maxNotional"),
        )

    def limit(self, quantity, price, at):
        """只向下取整。低于门槛返回空订单，其他异常均中止。"""
        if at.utcoffset() is None or at < self.effective_at:
            raise ValueError("规格尚未生效")
        quantity, price = Decimal(str(quantity)), Decimal(str(price))
        if (
            not quantity.is_finite()
            or not price.is_finite()
            or quantity < 0
            or price <= 0
        ):
            raise ValueError("非法委托数量或价格")
        q = (quantity / self.step).to_integral_value(rounding=ROUND_DOWN) * self.step
        p = (price / self.tick).to_integral_value(rounding=ROUND_DOWN) * self.tick
        if p <= 0 or p < self.price_min or (self.price_max and p > self.price_max):
            raise ValueError("超过价格档位范围")
        amount = q * p * self.multiplier
        if q > self.maximum or self.notional_max and amount > self.notional_max:
            raise ValueError("超过委托上限")
        return None if q < self.minimum or amount < self.notional_min else (q, p)
