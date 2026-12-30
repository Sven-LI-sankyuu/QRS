"""把实际行情、研究原值与原生订单连接到同一排名规则，并保存可恢复决策证据。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from qrs.strategy.definition.core import StrategyContext

if TYPE_CHECKING:
    from vnpy.trader.object import BarData

    from qrs.experiment.research.workflow import StrategyFactorArtifacts


import pandas as pd

from qrs.strategy.adapters.vnpy.targets import AuditedTargetStrategy
from qrs.strategy.composition.factor_rank import FactorRankRule
from qrs.strategy.implementations.multi_factor_rank import (
    MultiFactorRankParameters,
    SpotRankParameters,
)


class FactorRankTemplate(AuditedTargetStrategy):
    """历史端注入经核验原值，持续端按同源行情逐时计算。"""

    parameter_type = MultiFactorRankParameters
    parameters = list(MultiFactorRankParameters.model_fields)
    variables = ["factor_state"]
    decision_delay_seconds = 1
    requires_canonical_bundle = True
    decision_summary = "按当时因子原值、排名和账户约束更新目标仓位"

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """参数逐项校验；表值仅由历史引擎显式装配。"""
        for key, field in self.parameter_type.model_fields.items():
            if not field.is_required():
                setattr(self, key, field.get_default(call_default_factory=True))
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.rule = FactorRankRule(self.parameter_type.model_validate(setting))
        self.requires_canonical_bundle = bool(self.rule.parameters.exit_date)
        self.score_inputs: pd.DataFrame | None = None
        self.factor_inputs: pd.DataFrame | None = None
        self.input_context: StrategyContext | None = None

    def set_input_context(self, context: StrategyContext) -> None:
        """由持续账户会话交入真实资金、报价和处理时钟。"""
        self.input_context = context

    def bind_factor_inputs(self, factor: StrategyFactorArtifacts) -> None:
        """绑定同次运行的原值与合成值，逐决策检查可知时间。"""
        key = self.rule.parameters.score_factor_id or "multi_factor_score"
        self.score_inputs = factor.values.loc[factor.values.stage.eq("combined")]
        if key not in set(self.score_inputs.output_key):
            raise ValueError(f"缺少已冻结的合成输出 {key}")
        self.factor_inputs = factor.observations
        if self.factor_inputs.empty:
            raise ValueError("多因子交易缺少同次运行原值")

    @property
    def factor_state(self) -> dict[str, Any]:
        """原生检查点包括全部行情、调仓进度及上次目标。"""
        return dict(rule=self.rule.dump_state(), weights=self._last_recorded_weights)

    @factor_state.setter
    def factor_state(self, state: dict[str, Any]) -> None:
        """在首条新增行情前恢复状态，缺项明确失败。"""
        if set(state) != {"rule", "weights"}:
            raise ValueError("因子策略检查点不完整")
        self.rule.load_state(state["rule"])
        self._last_recorded_weights = state["weights"]

    def on_bars(self, bars: dict[str, BarData]) -> None:
        """只从当前可知原值定权，原生模板管理撤单、调仓和订单回报。"""
        if (
            set(bars) != set(self.vt_symbols)
            or len({b.datetime for b in bars.values()}) != 1
        ):
            raise ValueError("因子策略要求同刻完整行情")
        at = next(iter(bars.values())).datetime
        raw = None
        score = None
        if self.factor_inputs is not None:
            rows = self.factor_inputs.loc[
                pd.to_datetime(self.factor_inputs.decision_at, utc=True).eq(at)
            ]
            if rows.empty or pd.to_datetime(rows.available_at, utc=True).gt(at).any():
                raise ValueError("交易决策缺少当时可知的原值")
            raw = rows.pivot(
                index="instrument_id", columns="factor_key", values="value"
            )
            raw.index = [
                s.split(":", 1)[-1] + ".SMART" if not s.endswith(".SMART") else s
                for s in raw.index
            ]
            frozen = self.score_inputs
            if frozen is None:
                raise ValueError("交易缺少合成分数表")
            current = frozen.loc[pd.to_datetime(frozen.decision_at, utc=True).eq(at)]
            if pd.to_datetime(current.available_at, utc=True).gt(at).any():
                raise ValueError("合成值尚不可知")
            score = current.pivot(
                index="instrument_id", columns="output_key", values="value"
            )
            score.index = [
                s.split(":", 1)[-1] + ".SMART" if not s.endswith(".SMART") else s
                for s in score.index
            ]
        elif self.factor_values_refs:
            raise ValueError("持续部署须显式选择同源计算，不能读取历史未来表")
        context = self.input_context or self.strategy_engine.strategy_context(bars)
        context = context.model_copy(
            update={
                "features": {
                    **context.features,
                    "bar_at": pd.Timestamp(at).isoformat(),
                    "bars": {s: {"close": b.close_price} for s, b in bars.items()},
                }
            }
        )
        self.input_context = None
        result = self.rule.decide(context, raw=raw, score=score)
        if result is not None and self.trading:
            target, diagnostics = result
            weights = {s: float(w) for s, w in target.weights.items()}
            diagnostics.update(
                input_at=pd.Timestamp(at).isoformat(),
                input_mode=(
                    "published_combined"
                    if (self.score_factor_id or "multi_factor_score")
                    in self.factor_values_refs
                    else "frozen_raw"
                )
                if raw is not None
                else "stream_compute",
            )
            self.apply_weights(
                bars,
                weights,
                "multi_factor_rank_target",
                diagnostics,
                timing=target.timing,
            )


class SpotRankTemplate(FactorRankTemplate):
    """复用同一因子和调仓模板，按交易所步长计算现货限价及小数数量。"""

    parameter_type = SpotRankParameters
    parameters = list(SpotRankParameters.model_fields)

    def on_bars(self, bars):
        """校验已确认的完整切片，拒绝迟到、间隔错位和缺标的。"""
        from qrs.data.quality.continuous_grid import STEPS

        p = self.rule.parameters
        step = STEPS[p.frequency]
        at = pd.Timestamp(next(iter(bars.values())).datetime)
        if at.tzinfo is None or (at - pd.Timedelta(seconds=1)).value % step.value:
            raise ValueError("现货决策必须在 UTC 确认后一秒")
        if self.rule.last_at and at - pd.Timestamp(self.rule.last_at) != step:
            raise ValueError("连续市场决策网格缺行情")
        self.rules = {r.identity + ".LOCAL": r for r in p.instruments}
        if set(bars) != set(self.rules) or any(
            at < r.effective_at for r in p.instruments
        ):
            raise ValueError("现货规格缺失或尚未生效")
        if self.input_context:
            if (
                self.input_context.portfolio.currency != "USDT"
                or self.input_context.available_at != at - pd.Timedelta(seconds=1)
            ):
                raise ValueError("现货确认时刻或账户币种不符")
            self.sizing_equity = float(self.input_context.portfolio.equity)
        else:
            self.sizing_equity = self.strategy_engine.get_decision_equity()
        super().on_bars(bars)

    def apply_weights(self, bars, weights, signal, diagnostics=None, *, timing=None):
        """先核对全部目标和实际增量，再记录低于门槛的跳过原因并发送。"""
        import json
        from decimal import Decimal

        if (
            min(weights.values()) < 0
            or sum(weights.values()) > self.rule.parameters.gross_exposure + 1e-12
        ):
            raise ValueError("现货目标敞口越界")
        at = timing.signal_at
        self.orders_to_send = {}
        skipped = {}
        targets = {}
        for symbol, weight in weights.items():
            instrument = self.rules[symbol]
            price = Decimal(str(bars[symbol].close_price))
            held = Decimal(str(self.get_pos(symbol)))
            if held < 0:
                raise ValueError("现货禁止借币")
            desired = (
                Decimal(str(self.sizing_equity))
                * Decimal(str(weight))
                / (price + Decimal(str(self.price_add)))
            )
            target = desired // instrument.step * instrument.step
            if symbol in json.loads(diagnostics.get("retained_json", "[]")):
                target = held
            delta = target - held
            targets[symbol] = float(target)
            if not delta:
                if desired and not target:
                    skipped[symbol] = "below_step"
                continue
            limit = price + Decimal(str(self.price_add)) * (1 if delta > 0 else -1)
            order = instrument.limit(abs(delta), limit, at)
            if order is None:
                skipped[symbol] = "below_minimum"
                continue
            quantity, limit = order
            if (
                Decimal(str(float(quantity))) != quantity
                or Decimal(str(float(limit))) != limit
            ):
                raise ValueError("原生交易接口无法精确表示价格或数量")
            self.orders_to_send[symbol] = (delta > 0, float(limit), float(quantity))
        # 旧仓卖出尚无成交证据，不能提前释放风险额度。
        current = sum(
            Decimal(str(self.get_pos(s))) * Decimal(str(b.close_price))
            for s, b in bars.items()
        )
        cap = Decimal(str(self.sizing_equity)) * Decimal(
            str(self.rule.parameters.gross_exposure)
        )
        for symbol, (buy, price, size) in list(self.orders_to_send.items()):
            if buy:
                amount = Decimal(str(size)) * Decimal(str(price))
                if current + amount > cap:
                    skipped[symbol] = "pending_risk_budget"
                    del self.orders_to_send[symbol]
                else:
                    current += amount
        self.record_target_snapshot(
            decision_at=at,
            effective_at=timing.effective_at,
            expires_at=timing.expires_at,
            weights=weights,
            targets=targets,
            reference_prices={s: b.close_price for s, b in bars.items()},
            sizing_basis="current_equity",
            sizing_equity=self.sizing_equity,
        )
        row = dict(datetime=at, **diagnostics, skipped_json=json.dumps(skipped))
        self.optimizer_records.append(row)
        self._pending_decision_diagnostics = row
        self.apply_targets(bars, targets, signal, timing=timing)

    def rebalance_portfolio(self, bars):
        """使用原生委托和成交反馈，未确认撤单时不得重复下单。"""
        self.cancel_all()
        if self.active_orderids:
            raise ValueError("原委托撤单尚未确认")
        for symbol, (buy, price, size) in sorted(
            self.orders_to_send.items(), key=lambda pair: pair[1][0]
        ):
            (self.buy if buy else self.sell)(symbol, price, size)

    def update_trade(self, trade):
        """使用十进制逐笔相加，避免二进制尾差产生虚假余仓。"""
        from decimal import Decimal

        from vnpy.trader.constant import Direction

        old = Decimal(str(self.get_pos(trade.vt_symbol)))
        super().update_trade(trade)
        signed = Decimal(str(trade.volume)) * (
            1 if trade.direction == Direction.LONG else -1
        )
        self.pos_data[trade.vt_symbol] = float(old + signed)
