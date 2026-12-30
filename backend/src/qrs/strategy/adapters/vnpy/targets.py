"""提供目标仓位类策略共享的 VN.py 边界能力。

具体策略只负责计算目标仓位；本基类统一完成目标写入、信号留痕、组合调仓和限价
计算，使策略研究逻辑不重复依赖引擎细节。
"""

from __future__ import annotations

from datetime import datetime
from math import isfinite
from typing import Any

from qrs.optional_dependencies import optional_import_error
from qrs.strategy.composition import StrategyTarget
from qrs.strategy.definition.core import ExecutionTimingContract

try:
    from vnpy.trader.constant import Direction
    from vnpy.trader.object import BarData
    from vnpy_portfoliostrategy import StrategyTemplate
except ModuleNotFoundError as error:
    raise optional_import_error(error, "vnpy") from None


class AuditedTargetStrategy(StrategyTemplate):  # type: ignore[misc]
    """为目标仓位策略提供统一、可审计的执行出口。"""

    author = "QRS"
    price_add = 0.0
    allow_short = False
    max_net_exposure = 1.0
    sizing_basis = "initial_capital"

    def __init__(
        self,
        strategy_engine: Any,
        strategy_name: str,
        vt_symbols: list[str],
        setting: dict[str, Any],
    ) -> None:
        """初始化 VN.py 策略并建立公共信号记录。"""
        super().__init__(strategy_engine, strategy_name, vt_symbols, setting)
        self.signal_records: list[dict[str, object]] = []
        self.weight_records: list[dict[str, object]] = []
        self.optimizer_records: list[dict[str, object]] = []
        self.target_records: list[dict[str, object]] = []
        self._last_recorded_weights: dict[str, float] | None = None
        self.decision_records: list[dict[str, object]] = []
        self.current_decision_id: str | None = None
        self.decision_context: dict[str, Any] = {}
        self._pending_decision_diagnostics = None

    def record_decision(
        self,
        *,
        decision_at: datetime,
        reason_code: str | None = None,
        summary: str | None = None,
        context_metrics: dict | None = None,
        instrument_id: str | None = None,
        purpose=None,
        bar_open_at=None,
        bar_close_at=None,
        trigger_timing=None,
        reference_price=None,
    ) -> str:
        """先保存同次判断，再允许模板发送；可选解释不进入订单身份或请求。"""
        from qrs.strategy.decisions import capture_decision

        return capture_decision(
            self,
            decision_at=decision_at,
            reason_code=reason_code,
            summary=summary,
            context_metrics=context_metrics,
            instrument_id=instrument_id,
            purpose=purpose,
            bar_open_at=bar_open_at,
            bar_close_at=bar_close_at,
            trigger_timing=trigger_timing,
            reference_price=reference_price,
        )

    def record_target_snapshot(
        self,
        *,
        decision_at: datetime,
        effective_at: datetime | dict[str, datetime],
        weights: dict[str, float],
        targets: dict[str, int],
        reference_prices: dict[str, float | None],
        sizing_basis: str,
        sizing_equity: float,
        expires_at: datetime | None = None,
        changed_symbols: set[str] | None = None,
    ) -> None:
        """记录完整目标快照或目标变化事件，不触发调仓。"""
        expected = set(self.vt_symbols)
        for name, values in (("weights", weights), ("targets", targets)):
            if set(values) != expected:
                raise RuntimeError(f"{name} 必须覆盖策略的全部标的")
        recorded = expected if changed_symbols is None else set(changed_symbols)
        if not recorded:
            raise ValueError("目标记录至少应包含一个发生变化的标的")
        if not recorded <= expected:
            raise ValueError("目标记录包含策略范围外的标的")
        if set(reference_prices) != recorded:
            raise RuntimeError("reference_prices 必须覆盖本次记录的标的")
        if decision_at.tzinfo is None:
            raise ValueError("目标决策时刻必须包含时区")
        if not sizing_basis:
            raise ValueError("目标权重必须声明资金基数")
        if not isfinite(sizing_equity) or sizing_equity <= 0:
            raise ValueError("目标权重的决策时账户权益必须为正数")
        if self.weight_records and self.weight_records[-1]["datetime"] == decision_at:
            raise RuntimeError(f"同一决策时刻只能记录一批目标变化: {decision_at}")

        effective_times = (
            dict.fromkeys(recorded, effective_at)
            if isinstance(effective_at, datetime)
            else effective_at
        )
        if set(effective_times) != recorded:
            raise RuntimeError("effective_at 必须覆盖本次记录的标的")
        gross = sum(abs(float(weights[symbol])) for symbol in self.vt_symbols)
        net = sum(float(weights[symbol]) for symbol in self.vt_symbols)
        if not all(isfinite(float(value)) for value in weights.values()):
            raise ValueError("目标权重必须为有限数")
        for vt_symbol in self.vt_symbols:
            if vt_symbol not in recorded:
                continue
            weight = float(weights[vt_symbol])
            target = targets[vt_symbol]
            reference_price = reference_prices[vt_symbol]
            if reference_price is not None and (
                not isfinite(reference_price) or reference_price <= 0
            ):
                raise ValueError(f"{vt_symbol} 的参考价格必须为正数")
            if target != 0 and reference_price is None:
                raise ValueError(f"{vt_symbol} 的非零目标缺少参考价格")
            effective = effective_times[vt_symbol]
            target_record = StrategyTarget(
                decision_at=decision_at,
                effective_at=effective,
                expires_at=expires_at,
                strategy_id=self.strategy_name,
                instrument_id=vt_symbol,
                target_weight=weight,
            )
            self.weight_records.append(
                {
                    "datetime": decision_at,
                    "effective_at": effective,
                    "expires_at": expires_at,
                    "vt_symbol": vt_symbol,
                    "target_weight": weight,
                    "target_position": target,
                    "reference_price": reference_price,
                    "sizing_basis": sizing_basis,
                    "sizing_equity": sizing_equity,
                    "gross_exposure": gross,
                    "net_exposure": net,
                }
            )
            self.target_records.append(target_record.model_dump(mode="python"))

    def apply_weights(
        self,
        bars: dict[str, BarData],
        weights: dict[str, float],
        signal: str,
        diagnostics: dict[str, object] | None = None,
        *,
        timing: ExecutionTimingContract | None = None,
    ) -> None:
        """按合约乘数和步长把完整账户权重转换为目标数量，并保留组合诊断。"""
        if timing is not None:
            self.strategy_engine.validate_target_timing(timing)
        if set(weights) != set(self.vt_symbols):
            raise RuntimeError("目标权重必须覆盖策略的全部标的")
        missing = sorted(set(self.vt_symbols) - set(bars))
        if missing:
            raise RuntimeError(f"调仓切片缺少标的: {missing}")
        if not self.allow_short and any(weight < 0 for weight in weights.values()):
            raise ValueError("当前合同未允许负目标权重")
        gross = sum(abs(weight) for weight in weights.values())
        net = sum(weights.values())
        if gross > float(self.gross_exposure) + 1e-12:
            raise ValueError("目标总敞口超过冻结限制")
        if abs(net) > float(self.max_net_exposure) + 1e-12:
            raise ValueError("目标净敞口超过冻结限制")
        if self.sizing_basis == "current_equity":
            base_equity = float(self.strategy_engine.get_decision_equity())
        elif self.sizing_basis == "initial_capital":
            base_equity = float(self.capital)
        else:
            raise ValueError(f"未知权重换算基数: {self.sizing_basis}")
        if base_equity <= 0:
            raise RuntimeError("决策时账户权益必须为正")
        import json

        retained = set(json.loads((diagnostics or {}).get("retained_json", "[]")))
        targets: dict[str, int] = {}
        reference_prices: dict[str, float | None] = {}
        for vt_symbol in self.vt_symbols:
            price = bars[vt_symbol].close_price
            notional = base_equity * weights[vt_symbol]
            from decimal import Decimal

            spec = getattr(
                getattr(self, "strategy_engine", None), "contract_specs", {}
            ).get(vt_symbol.rsplit(".", 1)[0])
            if spec is not None:
                native = spec.native_quantity(
                    Decimal(str(notional)) / Decimal(str(price)), exact=False
                )
                target = int(native) if native == int(native) else float(native)
            else:
                target = int(abs(notional) // price)
                if notional < 0:
                    target = -target
            if vt_symbol in retained:
                target = self.get_pos(vt_symbol)
            targets[vt_symbol] = target
            reference_prices[vt_symbol] = price
        if gross > 0 and not any(targets.values()):
            if any(
                abs(base_equity * weights[s]) >= bars[s].close_price
                for s in weights
                if s in retained
            ):
                raise RuntimeError("保留持仓约束使全部目标为零")
            self.budget_failure = {
                "reason": "insufficient_budget",
                "sizing_equity": base_equity,
                "unit": 1,
                "targets": [
                    dict(
                        symbol=s,
                        budget=abs(base_equity * w),
                        reference_price=reference_prices[s],
                    )
                    for s, w in weights.items()
                    if w
                ],
            }
            raise RuntimeError("全部目标分配资金均不足以购买一股")
        decision_times = {bars[symbol].datetime for symbol in self.vt_symbols}
        if len(decision_times) != 1:
            raise RuntimeError("同一完整目标快照的 Bar 时刻必须一致")
        decision_at = timing.signal_at if timing else decision_times.pop()
        normalized_weights = {
            symbol: float(weights[symbol]) for symbol in self.vt_symbols
        }
        weights_changed = self._last_recorded_weights is None or any(
            abs(normalized_weights[symbol] - self._last_recorded_weights[symbol])
            > 1e-12
            for symbol in self.vt_symbols
        )
        if weights_changed:
            self.record_target_snapshot(
                decision_at=decision_at,
                effective_at=timing.effective_at if timing else decision_at,
                expires_at=timing.expires_at if timing else None,
                weights=normalized_weights,
                targets=targets,
                reference_prices=reference_prices,
                sizing_basis=self.sizing_basis,
                sizing_equity=base_equity,
            )
            self._last_recorded_weights = normalized_weights
        if diagnostics is not None:
            diagnostics = dict(
                diagnostics,
                positions_before_json=json.dumps({s: self.get_pos(s) for s in targets}),
                target_positions_json=json.dumps(targets),
                target_weights_json=json.dumps(weights),
                sizing_equity=base_equity,
                sizing_reason="retain_or_round_toward_zero"
                if retained
                else "round_toward_zero",
            )
            row = {
                "datetime": min(bar.datetime for bar in bars.values()),
                **diagnostics,
            }
            self.optimizer_records.append(row)
            self._pending_decision_diagnostics = row
        self.decision_context.update(
            reason_code=(diagnostics or {}).get("reason"),
            summary=(diagnostics or {}).get("summary"),
            context_metrics={
                **self.decision_context.get("context_metrics", {}),
                "目标总敞口": gross,
                "目标净敞口": net,
                "换算权益": base_equity,
                "目标标的数": sum(value != 0 for value in targets.values()),
                **(
                    {
                        "诊断工件": "optimizer_diagnostics.parquet",
                        "诊断时刻": decision_at.isoformat(),
                    }
                    if diagnostics is not None
                    else {}
                ),
            },
        )
        if timing is None:
            self.apply_targets(bars, targets, signal)
        else:
            self.apply_targets(bars, targets, signal, timing=timing)

    def apply_targets(
        self,
        bars: dict[str, BarData],
        targets: dict[str, int],
        signal: str,
        *,
        context_metrics: dict | None = None,
        reason_code: str | None = None,
        summary: str | None = None,
        timing: ExecutionTimingContract | None = None,
    ) -> None:
        """记录并执行当前切片的完整目标仓位。"""
        if timing is not None:
            self.strategy_engine.validate_target_timing(timing)
        if set(targets) != set(self.vt_symbols):
            raise RuntimeError("目标仓位必须覆盖策略的全部标的")
        missing = sorted(set(self.vt_symbols) - set(bars))
        if missing:
            raise RuntimeError(f"调仓切片缺少标的: {missing}")
        bar = next(iter(bars.values()))
        bar_context = {
            key: (bar.extra or {})[key]
            for key in ("bar_open_at", "bar_close_at", "trigger_timing")
            if key in (bar.extra or {})
        }
        if getattr(bar.interval, "value", None) == "d" and not bar_context:
            from qrs.data.instruments.calendar import calendar_from, session_date

            name = getattr(self.strategy_engine, "decision_calendar", "XNYS")
            zone = getattr(
                self.strategy_engine, "decision_timezone", "America/New_York"
            )
            day = session_date(bar.datetime.isoformat(), name, zone)
            # 原生日线回放已按完整实验区间构造 XNYS 日历。
            calendar = getattr(self.strategy_engine, "replay_calendar", None)
            if name != "XNYS" or calendar is None or calendar.name != name:
                calendar = calendar_from(name, day)
            if calendar.is_session(day):
                closed = calendar.session_close(day)
                if bar.datetime >= closed:
                    bar_context = dict(
                        bar_open_at=calendar.session_open(day),
                        bar_close_at=closed,
                        trigger_timing="bar_close",
                    )
        self.record_decision(
            decision_at=next(iter(bars.values())).datetime,
            reason_code=reason_code
            or self.decision_context.get("reason_code")
            or signal,
            summary=summary
            or self.decision_context.get("summary")
            or getattr(self, "decision_summary", None),
            context_metrics=context_metrics,
            purpose="rebalance"
            if any(targets[s] != self.get_pos(s) for s in targets)
            else None,
            instrument_id=self.vt_symbols[0] if len(self.vt_symbols) == 1 else None,
            reference_price=bar.close_price if len(self.vt_symbols) == 1 else None,
            **bar_context,
        )
        if self._pending_decision_diagnostics is not None:
            diagnostic = self._pending_decision_diagnostics
            diagnostic["decision_id"] = self.current_decision_id
            sink = getattr(self.strategy_engine, "record_diagnostics", None)
            if sink is not None:
                sink(self, diagnostic)
            self._pending_decision_diagnostics = None
        for vt_symbol in self.vt_symbols:
            target = targets[vt_symbol]
            if target < 0 and not self.allow_short:
                raise ValueError("当前合同未允许负目标仓位")
            self.set_target(vt_symbol, target)
            self.signal_records.append(
                {
                    "datetime": bars[vt_symbol].datetime,
                    "vt_symbol": vt_symbol,
                    "signal": signal,
                    "value": target,
                    "reference_price": bars[vt_symbol].close_price,
                }
            )
        self._target_timing = timing
        try:
            self.rebalance_portfolio(bars)
        finally:
            self._target_timing = None
            self.current_decision_id = None

    def calculate_price(
        self, vt_symbol: str, direction: Direction, reference: float
    ) -> float:
        """按方向增加显式限价偏移，提高下一根 Bar 的成交确定性。"""
        del vt_symbol
        if direction is Direction.LONG:
            return reference + self.price_add
        return max(reference - self.price_add, 0.01)


def portfolio_template(implementation):
    """已登记实现可直接提供原生模板，或显式返回共用模板。"""
    factory = getattr(implementation, "vnpy_template", None)
    cls = factory() if factory else implementation
    if not isinstance(cls, type) or not issubclass(cls, StrategyTemplate):
        raise ValueError("策略未声明已实现的 VN.py 组合模板")
    return cls
