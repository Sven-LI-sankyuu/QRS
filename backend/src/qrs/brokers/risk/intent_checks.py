"""执行独立于策略的账户级绝对风险检查。

风险层使用冻结的虚拟资金、当日买入金额、策略市值、券商持仓和 IBKR 实时报价。
任何超限意图都完整拒绝，不自动缩放数量。
"""

from __future__ import annotations

import math
from datetime import datetime

from pydantic import Field

from qrs.brokers.accounts.futures_economics import FuturesMarginEvidence
from qrs.brokers.orders.instructions import (
    TradingIntent,
    TradingIntentAction,
    TradingIntentSide,
    TradingOrderType,
)
from qrs.brokers.risk.budgets import BrokerTradingRiskLimits
from qrs.brokers.risk.stop import KillSwitchStore
from qrs.contracts import StrictModel
from qrs.data.instruments.subscription import InstrumentSubscription


class RuntimeRiskState(StrictModel):
    """保存一次风险裁决所需的实际账户和虚拟账本摘要。"""

    daily_buy_notional: float = Field(default=0, ge=0)
    strategy_market_value: float = Field(default=0, ge=0)
    virtual_cash: float = Field(ge=0)
    broker_quantity: float = 0
    quote_price: float = Field(gt=0)
    quote_observed_at: datetime
    settled_cash: float | None = None
    available_funds: float | None = None
    account_equity: float | None = None
    account_gross_exposure: float | None = None
    account_position_value: float | None = None
    account_session_start_equity: float | None = None
    account_peak_equity: float | None = None
    instrument: InstrumentSubscription | None = None
    account_digest: str | None = None
    futures_margin: FuturesMarginEvidence | None = None
    reserved_initial_margin: float = Field(default=0, ge=0)
    pending_signed_quantity: float = 0
    cash_allocation_daily_buy_notional: float = Field(default=0, ge=0)


class RiskDecision(StrictModel):
    """表示风险层对完整交易意图的接受或拒绝。"""

    accepted: bool
    reason: str
    order_notional: float = Field(ge=0)


def evaluate_trading_intent(
    intent: TradingIntent,
    limits: BrokerTradingRiskLimits,
    state: RuntimeRiskState,
    now: datetime,
    *,
    kill_switch: KillSwitchStore | None = None,
    allow_halted_reduction: bool = False,
) -> RiskDecision:
    """按报价时效、数量步长、金额、现金和持仓检查交易意图。"""
    if kill_switch is not None:
        if intent.action is TradingIntentAction.CANCEL:
            return RiskDecision(
                accepted=True, reason="cancel_allowed", order_notional=0
            )
        controls = limits.account_controls
        if controls is not None:
            equity = state.account_equity
            start, peak = state.account_session_start_equity, state.account_peak_equity
            if (
                equity is not None
                and start is not None
                and start > 0
                and (start - equity) / start >= controls.max_account_daily_loss_fraction
            ):
                kill_switch.halt("max_account_daily_loss", "daily_loss_limit")
            elif (
                equity is not None
                and peak is not None
                and peak > 0
                and (peak - equity) / peak >= controls.max_account_drawdown_fraction
            ):
                kill_switch.halt("max_account_drawdown", "max_drawdown")
        reduction = (
            allow_halted_reduction
            and intent.purpose in {"exit", "protective_stop"}
            and intent.quantity <= abs(state.broker_quantity)
            and (
                (intent.side is TradingIntentSide.SELL and state.broker_quantity > 0)
                or (intent.side is TradingIntentSide.BUY and state.broker_quantity < 0)
            )
            and state.pending_signed_quantity == 0
        )
        switch = kill_switch.status()
        defensive_rebalance = (
            switch.trigger_source in {"daily_loss_limit", "max_drawdown"}
            and controls is not None
            and controls.allow_defensive_rebalance_after_stop
            and intent.side is TradingIntentSide.BUY
            and intent.purpose == "cash_allocation"
            and intent.con_id in controls.defensive_instrument_limits
        )
        if switch.state == "halted" and not (reduction or defensive_rebalance):
            return RiskDecision(
                accepted=False, reason="kill_switch_halted", order_notional=0
            )
    if limits.observation_only:
        return RiskDecision(
            accepted=False, reason="observation_only_not_executable", order_notional=0
        )
    limits = limits.resolved_notional_limits(state.account_equity)
    assert limits.max_order_notional is not None
    assert limits.max_daily_buy_notional is not None
    assert limits.max_total_strategy_market_value is not None
    if now.tzinfo is None or state.quote_observed_at.tzinfo is None:
        raise ValueError("风险检查时刻和行情时刻必须包含时区")
    if intent.action is TradingIntentAction.CANCEL:
        return RiskDecision(accepted=True, reason="cancel_allowed", order_notional=0)
    if intent.outside_regular_hours and (
        not limits.allow_extended_hours
        or intent.order_type is not TradingOrderType.LIMIT
    ):
        return RiskDecision(
            accepted=False, reason="extended_hours_not_allowed", order_notional=0
        )
    if not intent.effective_at <= now < intent.expires_at:
        return RiskDecision(
            accepted=False, reason="intent_not_active", order_notional=0
        )
    age = (now - state.quote_observed_at).total_seconds()
    if not 0 <= age <= limits.max_quote_age_seconds:
        return RiskDecision(accepted=False, reason="stale_quote", order_notional=0)
    units = intent.quantity / limits.minimum_quantity_increment
    if not math.isclose(units, round(units), abs_tol=1e-9):
        return RiskDecision(
            accepted=False,
            reason="invalid_quantity_increment",
            order_notional=0,
        )
    if not limits.allow_fractional_shares and not float(intent.quantity).is_integer():
        return RiskDecision(
            accepted=False, reason="fractional_disabled", order_notional=0
        )
    if state.instrument is not None and state.instrument.sec_type == "FUT":
        return evaluate_futures_intent(intent, limits, state, now)
    if intent.side is TradingIntentSide.BUY and intent.limit_price is None:
        return RiskDecision(
            accepted=False, reason="unbounded_buy_price", order_notional=0
        )
    reference_price = intent.limit_price or intent.stop_price or state.quote_price
    notional = intent.quantity * reference_price
    if (
        intent.side is TradingIntentSide.BUY
        and notional > limits.max_order_notional + 1e-9
    ):
        return RiskDecision(
            accepted=False,
            reason="max_order_notional",
            order_notional=notional,
        )
    if intent.side is TradingIntentSide.BUY:
        controls = limits.account_controls
        defensive = intent.purpose == "cash_allocation"
        if defensive and (
            controls is None
            or intent.con_id not in controls.defensive_instrument_limits
        ):
            return RiskDecision(
                accepted=False,
                reason="unapproved_cash_allocation",
                order_notional=notional,
            )
        if controls is not None:
            values = {
                "settled_cash": state.settled_cash,
                "available_funds": state.available_funds,
                "account_equity": state.account_equity,
                "account_gross_exposure": state.account_gross_exposure,
                "account_position_value": state.account_position_value,
                "account_session_start_equity": state.account_session_start_equity,
                "account_peak_equity": state.account_peak_equity,
            }
            if any(value is None for value in values.values()):
                raise ValueError("整账户风险控制缺少券商快照字段")
            settled_cash = float(state.settled_cash)
            available_funds = float(state.available_funds)
            equity = float(state.account_equity)
            gross = float(state.account_gross_exposure)
            position_value = float(state.account_position_value)
            session_start = float(state.account_session_start_equity)
            peak = float(state.account_peak_equity)
            if min(equity, session_start, peak) <= 0:
                raise ValueError("整账户风险控制的权益基数必须为正数")
            daily_loss = max(session_start - equity, 0) / session_start
            drawdown = max(peak - equity, 0) / peak
            cash_buffer_exception = (
                defensive and controls.allow_defensive_rebalance_after_stop
            )
            if (
                daily_loss >= controls.max_account_daily_loss_fraction
                and not cash_buffer_exception
            ):
                return RiskDecision(
                    accepted=False,
                    reason="max_account_daily_loss",
                    order_notional=notional,
                )
            if (
                drawdown >= controls.max_account_drawdown_fraction
                and not cash_buffer_exception
            ):
                return RiskDecision(
                    accepted=False,
                    reason="max_account_drawdown",
                    order_notional=notional,
                )
            if (
                gross + notional
                > equity * controls.max_account_gross_exposure_fraction + 1e-9
            ):
                return RiskDecision(
                    accepted=False,
                    reason="max_account_gross_exposure",
                    order_notional=notional,
                )
            if (
                position_value + notional
                > equity
                * (
                    controls.defensive_instrument_limits.get(
                        intent.con_id, controls.max_account_position_fraction
                    )
                    if defensive
                    else controls.max_account_position_fraction
                )
                + 1e-9
            ):
                return RiskDecision(
                    accepted=False,
                    reason="max_account_position_value",
                    order_notional=notional,
                )
            if available_funds - notional < controls.minimum_available_funds - 1e-9:
                return RiskDecision(
                    accepted=False,
                    reason="minimum_available_funds",
                    order_notional=notional,
                )
            cash_shortfall = max(notional - settled_cash, 0)
            if controls.funding_policy == "settled_cash_only" and cash_shortfall:
                return RiskDecision(
                    accepted=False,
                    reason="settled_cash",
                    order_notional=notional,
                )
            if (
                controls.funding_policy == "ibkr_auto_fx"
                and settled_cash < -limits.cash_absolute_tolerance
            ):
                return RiskDecision(
                    accepted=False,
                    reason="negative_settled_cash",
                    order_notional=notional,
                )
            if (
                controls.max_auto_fx_notional is not None
                and cash_shortfall > controls.max_auto_fx_notional + 1e-9
            ):
                return RiskDecision(
                    accepted=False,
                    reason="max_auto_fx_notional",
                    order_notional=notional,
                )
        if defensive and controls.cash_allocation_daily_fraction is not None:
            if (
                state.cash_allocation_daily_buy_notional + notional
                > state.account_equity * controls.cash_allocation_daily_fraction + 1e-9
            ):
                return RiskDecision(
                    accepted=False,
                    reason="cash_allocation_daily_limit",
                    order_notional=notional,
                )
        elif (
            max(
                0.0, state.daily_buy_notional - state.cash_allocation_daily_buy_notional
            )
            + notional
            > limits.max_daily_buy_notional + 1e-9
        ):
            return RiskDecision(
                accepted=False,
                reason="max_daily_buy_notional",
                order_notional=notional,
            )
        if (
            state.strategy_market_value + notional
            > limits.max_total_strategy_market_value + 1e-9
        ):
            return RiskDecision(
                accepted=False,
                reason="max_strategy_market_value",
                order_notional=notional,
            )
        if notional > state.virtual_cash + 1e-9:
            return RiskDecision(
                accepted=False,
                reason="virtual_cash",
                order_notional=notional,
            )
    elif intent.quantity > state.broker_quantity + 1e-9:
        return RiskDecision(
            accepted=False,
            reason="broker_position",
            order_notional=notional,
        )
    return RiskDecision(accepted=True, reason="accepted", order_notional=notional)


def evaluate_futures_intent(
    intent: TradingIntent,
    limits: BrokerTradingRiskLimits,
    state: RuntimeRiskState,
    now: datetime,
) -> RiskDecision:
    """对线性期货多空同向限额，使用券商保证金证据检查活动订单占用。"""
    if limits.observation_only:
        return RiskDecision(
            accepted=False, reason="observation_only_not_executable", order_notional=0
        )
    assert limits.max_order_notional is not None
    assert limits.max_daily_buy_notional is not None
    assert limits.max_total_strategy_market_value is not None
    spec = state.instrument
    assert spec is not None
    if (
        spec.con_id != intent.con_id
        or spec.instrument_id != intent.instrument_id
        or spec.currency != limits.currency
    ):
        raise ValueError("期货风险检查的冻结合约身份或币种不同")
    notional = (
        intent.quantity * (intent.limit_price or state.quote_price) * spec.multiplier
    )

    def reject(reason: str) -> RiskDecision:
        """统一保留拒绝原因与按乘数核算的名义金额。"""
        return RiskDecision(accepted=False, reason=reason, order_notional=notional)

    if intent.limit_price is None:
        return reject("unbounded_futures_price")
    if not float(intent.quantity).is_integer():
        return reject("fractional_futures_disabled")
    if notional > limits.max_order_notional + 1e-9:
        return reject("max_order_notional")
    if state.daily_buy_notional + notional > limits.max_daily_buy_notional + 1e-9:
        return reject("max_daily_futures_turnover")
    if (
        state.strategy_market_value + notional
        > limits.max_total_strategy_market_value + 1e-9
    ):
        return reject("max_strategy_gross_exposure")
    margin = state.futures_margin
    if margin is None:
        return reject("missing_verified_futures_margin")
    if (margin.con_id, margin.currency, margin.side, margin.account_digest) != (
        intent.con_id,
        limits.currency,
        intent.side.value,
        state.account_digest,
    ):
        return reject("futures_margin_identity_mismatch")
    if not margin.observed_at <= now < margin.valid_until:
        return reject("stale_futures_margin")
    if state.available_funds is None or state.account_equity is None:
        return reject("missing_futures_account_funds")
    required = (
        intent.quantity * margin.initial_per_contract + state.reserved_initial_margin
    )
    minimum = (
        limits.account_controls.minimum_available_funds
        if limits.account_controls
        else 0
    )
    if state.available_funds - required < minimum - 1e-9:
        return reject("insufficient_futures_initial_margin")
    if limits.account_controls is not None:
        controls = limits.account_controls
        if any(
            value is None
            for value in (
                state.account_gross_exposure,
                state.account_position_value,
                state.account_session_start_equity,
                state.account_peak_equity,
            )
        ):
            return reject("missing_futures_account_risk")
        equity = float(state.account_equity)
        start, peak = (
            float(state.account_session_start_equity),
            float(state.account_peak_equity),
        )
        if min(equity, start, peak) <= 0:
            raise ValueError("期货账户权益基数必须为正")
        if (start - equity) / start >= controls.max_account_daily_loss_fraction:
            return reject("max_account_daily_loss")
        if (peak - equity) / peak >= controls.max_account_drawdown_fraction:
            return reject("max_account_drawdown")
        if (
            float(state.account_gross_exposure) + notional
            > equity * controls.max_account_gross_exposure_fraction + 1e-9
        ):
            return reject("max_account_gross_exposure")
        if (
            float(state.account_position_value) + notional
            > equity * controls.max_account_position_fraction + 1e-9
        ):
            return reject("max_account_position_value")
    return RiskDecision(
        accepted=True, reason="accepted_futures", order_notional=notional
    )
