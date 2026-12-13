"""冻结账户风险预算并校验资金、权益和单笔名义限额。"""

from __future__ import annotations

from typing import Literal

from pydantic import (
    Field,
    model_validator,
)

from qrs.contracts import StrictModel


class BrokerAccountRiskControls(StrictModel):
    """定义策略资金之外的整账户放行边界。"""

    funding_policy: Literal["settled_cash_only", "ibkr_auto_fx"]
    max_auto_fx_notional: float | None = Field(default=0, ge=0)
    max_account_gross_exposure_fraction: float = Field(gt=0, le=2)
    max_account_position_fraction: float = Field(gt=0, le=1)
    max_account_daily_loss_fraction: float = Field(gt=0, le=0.2)
    max_account_drawdown_fraction: float = Field(gt=0, le=0.5)
    minimum_available_funds: float = Field(default=0, ge=0)
    defensive_instrument_limits: dict[int, float] = Field(
        default_factory=dict, description="显式核验的资金占位基金及其整账户市值比例上限"
    )
    allow_defensive_rebalance_after_stop: bool = Field(
        default=False,
        description="账户触发亏损停止后，仅允许已核验资金占位基金的现金配置买入",
    )
    cash_allocation_daily_fraction: float | None = Field(
        default=None,
        gt=0,
        le=2,
        description="占位基金当日买入额占实际净值的独立上限，避免补足仓位挤占股票买入预算",
    )

    @model_validator(mode="after")
    def validate_funding_policy(self) -> BrokerAccountRiskControls:
        """区分现金模式、有限额自动换汇和无单独限额自动换汇。"""
        if any(
            k <= 0 or not 0 < v <= 1
            for k, v in self.defensive_instrument_limits.items()
        ):
            raise ValueError("防守基金合约身份或仓位比例无效")
        if (
            self.allow_defensive_rebalance_after_stop
            or self.cash_allocation_daily_fraction is not None
        ) and not self.defensive_instrument_limits:
            raise ValueError("防守补仓例外必须明确冻结基金合约")
        if (
            self.funding_policy == "ibkr_auto_fx"
            and self.max_auto_fx_notional is not None
            and self.max_auto_fx_notional <= 0
        ):
            raise ValueError("自动换汇额度必须为正数，或用 null 表示无单独上限")
        if (
            self.funding_policy == "settled_cash_only"
            and self.max_auto_fx_notional != 0
        ):
            raise ValueError("结算现金模式的自动换汇额度必须为零")
        return self


class EquityNotionalLimits(StrictModel):
    """以本次券商净资产为基数冻结金额预算，按次决策计算美元值。"""

    order: float = Field(gt=0, le=1, description="单笔金额占整账户实际净资产的最大比例")
    daily_buy: float = Field(
        gt=0, le=10, description="当日累计买入金额占整账户实际净资产的最大比例"
    )
    strategy_value: float = Field(
        gt=0, le=2, description="策略持仓总市值占整账户实际净资产的最大比例"
    )

    @model_validator(mode="after")
    def consistent(self):
        """单笔预算同时受单日和总市值预算约束。"""
        if self.order > min(self.daily_buy, self.strategy_value):
            raise ValueError("单笔比例不能超过单日或策略市值比例")
        return self


class BrokerTradingRiskLimits(StrictModel):
    """冻结账户 Run 的绝对金额、数量和数据时效限制。"""

    capital_basis: Literal["allocated", "account_equity"] = "allocated"
    allocated_capital: float | None = Field(default=None, gt=0)
    currency: str = Field(default="USD", pattern=r"^(?:[A-Z]{3}|USDT)$")
    observation_only: bool = False
    max_order_notional: float | None = Field(default=None, gt=0)
    max_daily_buy_notional: float | None = Field(default=None, gt=0)
    max_total_strategy_market_value: float | None = Field(default=None, gt=0)
    equity_notional_limits: EquityNotionalLimits | None = Field(
        default=None, description="显式整账户比例预算，与固定美元预算互斥"
    )
    max_quote_age_seconds: float = Field(gt=0, le=300)
    allow_extended_hours: bool = False
    allow_fractional_shares: bool = False
    minimum_quantity_increment: float = Field(default=1, gt=0, le=1)
    cash_absolute_tolerance: float = Field(default=1, ge=0)
    cash_relative_tolerance: float = Field(default=1e-6, ge=0, le=1)
    settlement_grace_seconds: float = Field(default=120, ge=0, le=86_400)
    account_controls: BrokerAccountRiskControls | None = None

    @model_validator(mode="after")
    def validate_consistent_limits(self) -> BrokerTradingRiskLimits:
        """保证小额限额随资金范围单调收紧并明确碎股语义。"""
        if self.capital_basis == "allocated" and self.allocated_capital is None:
            raise ValueError("旧分配资金模式必须显式提供 allocated_capital")
        if (
            self.capital_basis == "account_equity"
            and self.allocated_capital is not None
        ):
            raise ValueError("整账户模式不接受虚拟策略预算")
        limits = (
            self.max_order_notional,
            self.max_daily_buy_notional,
            self.max_total_strategy_market_value,
        )
        if self.equity_notional_limits is not None:
            if (
                self.observation_only
                or self.capital_basis != "account_equity"
                or any(v is not None for v in limits)
            ):
                raise ValueError("比例预算仅用于整账户模式，不能混用固定美元额度")
            if (
                not self.allow_fractional_shares
                and self.minimum_quantity_increment != 1
            ):
                raise ValueError("整股模式的最小数量步长必须为一股")
            return self
        if self.observation_only:
            if (
                self.capital_basis != "account_equity"
                or any(value is not None for value in limits)
                or self.account_controls is not None
            ):
                raise ValueError(
                    "只读观察使用整账户事实，执行金额限额和资金政策必须保持缺项"
                )
            return self
        if any(value is None for value in limits):
            raise ValueError("可执行配置必须完整冻结所有金额限额")
        assert self.max_order_notional is not None
        assert self.max_daily_buy_notional is not None
        assert self.max_total_strategy_market_value is not None
        if self.max_order_notional > self.max_daily_buy_notional:
            raise ValueError("单笔金额上限不能超过单日新增买入上限")
        if self.max_order_notional > self.max_total_strategy_market_value:
            raise ValueError("单笔金额上限不能超过策略总市值上限")
        if (
            self.allocated_capital is not None
            and self.max_total_strategy_market_value > self.allocated_capital
        ):
            raise ValueError("策略总市值上限不能超过虚拟资金")
        if not self.allow_fractional_shares and self.minimum_quantity_increment != 1:
            raise ValueError("整股模式的最小数量步长必须为一股")
        return self

    def resolved_notional_limits(self, equity: float | None):
        """对本次实际账户净值解析预算，不修改原冻结比例合同。"""
        if self.equity_notional_limits is None:
            return self
        import math

        if equity is None or not math.isfinite(equity) or equity <= 0:
            raise ValueError("整账户比例预算缺少有效券商净资产")
        ratio = self.equity_notional_limits
        return self.model_copy(
            update={
                "equity_notional_limits": None,
                "max_order_notional": equity * ratio.order,
                "max_daily_buy_notional": equity * ratio.daily_buy,
                "max_total_strategy_market_value": equity * ratio.strategy_value,
            }
        )
