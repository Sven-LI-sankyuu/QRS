"""零引擎依赖的纯策略合同；输入只包含决策时可见事实，输出目标或订单意图。"""

from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, Field, model_validator

from qrs.brokers.contracts import (
    BrokerModel,
    BrokerOrderStatus,
    BrokerPosition,
    BrokerQuote,
)
from qrs.brokers.orders.intent import OrderIntent


class ExecutionTimingContract(BrokerModel):
    """冻结日历、触发时间、报价边界和有效区间，收盘信号在后续时刻执行。"""

    calendar: str = Field(min_length=1)
    signal_at: AwareDatetime
    quote_visible_until: AwareDatetime
    effective_at: AwareDatetime
    expires_at: AwareDatetime
    trigger: Literal["preopen", "bar", "close"] = "close"

    @model_validator(mode="after")
    def causal(self):
        """执行须晚于信号，可见报价不得来自信号未来。"""
        if (
            not self.quote_visible_until
            <= self.signal_at
            < self.effective_at
            < self.expires_at
        ):
            raise ValueError("执行时间合同违反因果顺序")
        return self


class PortfolioView(BrokerModel):
    """真实账户组合快照，数量按券商单位。"""

    equity: Decimal = Field(gt=0)
    cash: Decimal
    available_funds: Decimal
    quantities: dict[str, Decimal] = Field(default_factory=dict)
    positions: tuple[BrokerPosition, ...] = ()
    currency: str | None = None
    position_values: dict[str, Decimal] = Field(default_factory=dict)
    cash_by_currency: dict[str, Decimal] | None = None
    settled_by_currency: dict[str, Decimal] | None = None
    open_orders: tuple[BrokerOrderStatus, ...] = ()


class StrategyContext(BrokerModel):
    """每次决策的完整输入证据。"""

    decision_at: AwareDatetime
    available_at: AwareDatetime
    input_version: str = Field(min_length=1)
    portfolio: PortfolioView
    quotes: dict[str, BrokerQuote]
    features: dict[str, Any] = Field(default_factory=dict)
    model_digests: tuple[str, ...] = ()

    @model_validator(mode="after")
    def visible(self):
        """明确拒绝未来输入与未来报价。"""
        if self.available_at > self.decision_at or any(
            q.observed_at > self.decision_at or key != q.symbol
            for key, q in self.quotes.items()
        ):
            raise ValueError("策略输入尚不可见")
        return self


class TargetDecision(BrokerModel):
    """完整目标关闭未列持仓，增量目标仅调整列出的标的。"""

    weights: dict[str, Decimal]
    timing: ExecutionTimingContract
    semantics: Literal["complete", "incremental"] = "complete"
    capital_basis: Literal["equity", "cash"] = "equity"
    fixed_capital: Decimal | None = Field(default=None, gt=0)
    limit_offset: Decimal = Field(default=Decimal(0), ge=0)
    cash_buffer: Decimal = Field(default=Decimal(0), ge=0, lt=1)
    untradable: tuple[str, ...] = ()


@runtime_checkable
class TargetWeightCore(Protocol):
    """给定同一输入必须返回同一目标；可选状态通过 dump_state/load_state 冻结。"""

    def decide(self, context: StrategyContext) -> TargetDecision:
        """计算纯目标决策。"""
        ...


@runtime_checkable
class BarEventCore(Protocol):
    """逐事件策略；on_preopen/on_fill 和状态钩子由驱动按需调用。"""

    def on_bar(self, context: StrategyContext) -> list[OrderIntent]:
        """按可见 Bar 返回待激活意图。"""
        ...


def core_state(core) -> dict:
    """读取显式策略状态，纯无状态策略返回空字典。"""
    return core.dump_state() if hasattr(core, "dump_state") else {}


def restore_core(core, state: dict) -> None:
    """恢复状态；有状态证据缺少加载钩子时明确失败。"""
    if state and not hasattr(core, "load_state"):
        raise ValueError("策略缺少 load_state")
    if hasattr(core, "load_state"):
        core.load_state(state)
