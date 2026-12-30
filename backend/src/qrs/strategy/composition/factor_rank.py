"""共享因子原值、方向、截面排名和完整目标规则，状态只保存已消费的行情。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

from qrs.strategy.definition.core import StrategyContext

if TYPE_CHECKING:
    from qrs.strategy.implementations.multi_factor_rank import MultiFactorRankParameters


import math
from decimal import Decimal

import numpy as np
import pandas as pd

from qrs.factor.engine.combination import (
    process_cross_section,
    rolling_ic_weights,
    score_cross_section,
)
from qrs.factor.library.classic.momentum import momentum_series
from qrs.factor.library.classic.moving_average import moving_average_distance_series
from qrs.factor.library.classic.volatility import volatility_series
from qrs.strategy.composition.cross_sectional import TopKBufferConstructor
from qrs.strategy.definition.core import ExecutionTimingContract, TargetDecision


class FactorRankRule:
    """用历史可见价格产生实际分数；同一实现用于表值与逐时计算。"""

    def __init__(self, parameters: MultiFactorRankParameters) -> None:
        """保存已校验参数和恢复所需历史。"""
        from qrs.strategy.implementations.multi_factor_rank import (
            MultiFactorRankStrategy,
        )

        self.recipe = MultiFactorRankStrategy.factor_research_parameters(
            parameters.model_dump(), 3
        )
        self.parameters = parameters
        self.history: dict[str, list[float]] = {}
        self.pending: list[dict[str, Any]] = []
        self.correlations: list[dict[str, Any]] = []
        self.count = 0
        self.last_at: str | None = None

    def raw_values(self) -> pd.DataFrame:
        """复用因子库的原始计算函数，低波动方向在处理时施加。"""
        p = self.parameters
        result = {}
        for symbol, values in self.history.items():
            prices = pd.Series(values, dtype=float)
            result[symbol] = dict(
                momentum=float(momentum_series(prices, p.momentum_window).iloc[-1]),
                low_volatility=float(
                    volatility_series(prices, p.volatility_window).iloc[-1]
                ),
            )
            if p.include_trend:
                result[symbol]["trend"] = float(
                    moving_average_distance_series(prices, p.trend_window).iloc[-1]
                )
        return pd.DataFrame.from_dict(result, orient="index")

    def decide(
        self,
        context: StrategyContext,
        *,
        raw: pd.DataFrame | None = None,
        score: pd.DataFrame | None = None,
    ) -> tuple[TargetDecision, dict[str, Any]] | None:
        """消费实际可知账户上下文，冻结完整目标、资金基数与执行有效期。"""
        if pd.Timestamp(context.features["bar_at"]) > pd.Timestamp(context.decision_at):
            raise ValueError("策略行情观察晚于实际决策时钟")
        result = self.consume(
            {s: bar["close"] for s, bar in context.features["bars"].items()},
            context.features["bar_at"],
            raw=raw,
            score=score,
            previous={
                s: float(
                    context.portfolio.quantities.get(
                        s,
                        context.portfolio.quantities.get(
                            s.removesuffix(".SMART").removesuffix(".LOCAL"), 0
                        ),
                    )
                )
                * b["close"]
                / float(context.portfolio.equity)
                for s, b in context.features["bars"].items()
            },
            decision_at=context.decision_at,
            available_at=context.available_at,
        )
        if result is None:
            return None
        weights, diagnostics = result
        effective = pd.Timestamp(
            context.features.get(
                "effective_at", context.decision_at + pd.Timedelta(microseconds=1)
            )
        )
        target = TargetDecision(
            weights={s: Decimal(str(w)) for s, w in weights.items()},
            timing=ExecutionTimingContract(
                calendar="24/7" if hasattr(self.parameters, "instruments") else "XNYS",
                signal_at=context.decision_at,
                quote_visible_until=context.decision_at,
                effective_at=effective,
                expires_at=effective + pd.Timedelta(days=7),
            ),
            semantics="complete",
            capital_basis="equity",
            fixed_capital=Decimal(str(self.parameters.capital)),
            limit_offset=Decimal(str(self.parameters.price_add)),
        )
        diagnostics.update(
            context_json=context.model_dump_json(), target_json=target.model_dump_json()
        )
        return target, diagnostics

    def _rolling(
        self,
        processed: pd.DataFrame,
        closes: dict[str, float],
        at: pd.Timestamp,
        cutoff: pd.Timestamp,
    ) -> dict[str, float] | None:
        """保留两个待到期截面。次期收盘入场，再下一期收盘确认标签。"""
        p = self.parameters
        if len(self.pending) == 2:
            prior = self.pending.pop(0)
            realized = pd.Series(closes) / pd.Series(prior["entry"]) - 1
            corr = pd.DataFrame(prior["components"]).corrwith(
                realized, method="spearman"
            )
            if not np.isfinite(corr).all():
                raise ValueError("成熟标签或组件为常数，无法计算滚动排序相关")
            self.correlations.append(
                dict(mature_at=at.isoformat(), values=corr.to_dict())
            )
            self.correlations = self.correlations[-p.ic_lookback :]
        if self.pending:
            self.pending[-1]["entry"] = closes.copy()
        self.pending.append(dict(components=processed.to_dict()))
        if len(self.correlations) < p.ic_min_periods:
            return None
        return rolling_ic_weights(
            pd.DataFrame([v["values"] for v in self.correlations]),
            lookback=p.ic_lookback,
            min_periods=p.ic_min_periods,
            maturity_at=pd.Series([v["mature_at"] for v in self.correlations]),
            decision_at=cutoff,
            information_ratio=p.weighting == "rolling_information_ratio",
        )

    def consume(
        self,
        closes: dict[str, float],
        at: str | datetime | pd.Timestamp,
        *,
        raw: pd.DataFrame | None = None,
        score: pd.DataFrame | None = None,
        previous: dict[str, float] | None = None,
        decision_at: datetime | None = None,
        available_at: datetime | None = None,
    ) -> tuple[dict[str, float], dict[str, Any]] | None:
        """按已冻结时钟消费完整切片；缺必要因子硬失败，终期退出优先执行。"""
        p = self.parameters
        at = pd.Timestamp(at)
        if (
            at.tzinfo is None
            or self.last_at is not None
            and at <= pd.Timestamp(self.last_at)
        ):
            raise ValueError("因子策略时钟缺时区或倒序")
        if available_at and pd.Timestamp(available_at) > pd.Timestamp(
            decision_at or at
        ):
            raise ValueError("行情晚于决策")
        if not closes or self.history and set(closes) != set(self.history):
            raise ValueError("因子策略行情切片不完整")
        if not all(math.isfinite(v) and v > 0 for v in closes.values()):
            raise ValueError("因子策略行情无效")
        window = max(
            p.momentum_window,
            p.volatility_window,
            p.trend_window - 1 if p.include_trend else 0,
        )
        self.count += 1
        self.last_at = at.isoformat()
        self.history = {
            s: (self.history.get(s, []) + [v])[-window - 1 :] for s, v in closes.items()
        }
        if (
            p.exit_date is not None
            and at.tz_convert(
                "UTC" if hasattr(p, "instruments") else "America/New_York"
            )
            .date()
            .isoformat()
            >= p.exit_date
        ):
            return dict.fromkeys(closes, 0.0), {
                "reason": "scheduled_exit",
                "summary": "达到冻结退出日期，目标仓位归零",
            }
        first = window + 1 + p.first_offset
        if p.weighting != "equal":
            first += p.ic_min_periods + 1
        scheduled = (
            self.count >= first and (self.count - first) % p.rebalance_interval == 0
        )
        if self.count <= window or (not scheduled and p.weighting == "equal"):
            return None
        inputs = self.recipe["factors"]
        nodes = self.recipe["combinations"]
        values = (
            self.raw_values()
            if raw is None
            else raw.reindex(
                index=list(closes), columns=[x["factor_key"] for x in inputs]
            )
        )
        if not np.isfinite(values.to_numpy()).all():
            raise ValueError("调仓缺少必要因子原值")
        ranks, processed = process_cross_section(values, inputs)
        rolling = None
        if p.weighting != "equal":
            rolling = self._rolling(
                processed,
                closes,
                pd.Timestamp(available_at or at),
                pd.Timestamp(decision_at or at),
            )
            if not scheduled or rolling is None:
                return None
        factors, contributions, scores = score_cross_section(
            processed, nodes, rolling, score
        )
        count = p.top_n or max(1, math.ceil(len(scores) * p.top_fraction))
        if count > len(scores):
            raise ValueError("指定选入数量超过可交易标的数")
        previous = previous or {}
        if any(v < 0 for v in previous.values()):
            raise ValueError("多头配方不能接管空头旧仓")
        selected = TopKBufferConstructor(count, p.rank_buffer).select(
            {symbol: float(scores[symbol]) for symbol in closes},
            [k for k, v in previous.items() if v > 0],
        )
        ideal = {s: p.gross_exposure / count if s in selected else 0.0 for s in closes}
        if p.allocation == "inverse_volatility":
            from qrs.strategy.composition.allocators import inverse_volatility_weights
            from qrs.strategy.composition.contracts import AllocationConstraints

            returns = pd.DataFrame({s: self.history[s] for s in selected}).pct_change(
                fill_method=None
            )
            allocation = inverse_volatility_weights(
                returns.tail(p.volatility_window),
                AllocationConstraints(gross_exposure=p.gross_exposure),
            )
            ideal = {s: allocation.weights.get(s, 0.0) for s in closes}
        retained = {
            s
            for s, v in ideal.items()
            if p.weight_buffer
            and previous.get(s, 0) > 0
            and v > 0
            and abs(previous[s] - v) <= p.weight_buffer
        }
        weights = {s: previous[s] if s in retained else v for s, v in ideal.items()}
        if sum(weights.values()) > p.gross_exposure + 1e-12:
            retained.clear()
            weights = ideal
        return weights, dict(
            retained_json=json.dumps(sorted(retained)),
            rank_components_json=json.dumps(
                ranks.sort_index().to_dict(), sort_keys=True, allow_nan=False
            ),
            factor_weights_json=json.dumps(factors, sort_keys=True),
            contributions_json=json.dumps(
                contributions.sort_index().to_dict(), sort_keys=True, allow_nan=False
            ),
            fit_maturities_json=json.dumps([v["mature_at"] for v in self.correlations]),
            raw_components_json=json.dumps(
                values.sort_index().to_dict(), sort_keys=True, allow_nan=False
            ),
            processed_components_json=json.dumps(
                processed.sort_index().to_dict(), sort_keys=True, allow_nan=False
            ),
            scores_json=json.dumps(
                scores.sort_index().to_dict(), sort_keys=True, allow_nan=False
            ),
            selected_json=json.dumps(selected),
        )

    def dump_state(self) -> dict[str, Any]:
        """冻结全部预热行情和调仓进度。"""
        state = dict(history=self.history, count=self.count, last_at=self.last_at)
        if self.parameters.weighting != "equal":
            from copy import deepcopy

            state.update(
                pending=deepcopy(self.pending), correlations=deepcopy(self.correlations)
            )
        return state

    def load_state(self, state: dict[str, Any]) -> None:
        """拒绝不完整状态，恢复后继续同一调仓序号。"""
        state = dict(state)
        if self.parameters.weighting != "equal":
            from copy import deepcopy

            pending = deepcopy(state.pop("pending", None))
            correlations = deepcopy(state.pop("correlations", None))
            if (
                not isinstance(pending, list)
                or not isinstance(correlations, list)
                or len(pending) > 2
                or len(correlations) > self.parameters.ic_lookback
            ):
                raise ValueError("滚动因子恢复状态缺失")

        if set(state) != {"history", "count", "last_at"}:
            raise ValueError("因子策略恢复状态缺失")
        if state["count"] < 0 or state["count"] and not state["history"]:
            raise ValueError("因子策略恢复状态损坏")
        count = state["count"]
        window = max(
            self.parameters.momentum_window,
            self.parameters.volatility_window,
            self.parameters.trend_window - 1 if self.parameters.include_trend else 0,
        )
        if type(count) is not int or any(
            len(values) != min(count, window + 1)
            or not all(math.isfinite(v) and v > 0 for v in values)
            for values in state["history"].values()
        ):
            raise ValueError("因子策略恢复窗口损坏")
        if count and (
            state["last_at"] is None or pd.Timestamp(state["last_at"]).tzinfo is None
        ):
            raise ValueError("因子策略恢复时钟损坏")
        if self.parameters.weighting != "equal":
            factors = {"momentum", "low_volatility"}
            if self.parameters.include_trend:
                factors.add("trend")
            last = None
            if count > window and not self.parameters.exit_date:
                if len(pending) != min(2, count - window) or len(correlations) != min(
                    self.parameters.ic_lookback, max(0, count - window - 2)
                ):
                    raise ValueError("滚动因子恢复记录数不符")
            for item in correlations:
                time = pd.Timestamp(item["mature_at"])
                values = item["values"]
                if (
                    time.tzinfo is None
                    or time > pd.Timestamp(state["last_at"])
                    or last is not None
                    and time <= last
                    or set(values) != factors
                    or any(
                        not math.isfinite(x) or abs(x) > 1.00000001
                        for x in values.values()
                    )
                ):
                    raise ValueError("滚动权重含未来、乱序或无效记录")
                last = time
            for index, obs in enumerate(pending):
                components = obs["components"]
                if set(components) != factors or any(
                    set(v) != set(state["history"])
                    or not all(math.isfinite(x) for x in v.values())
                    for v in components.values()
                ):
                    raise ValueError("待到期组件缺失或无效")
                if index < len(pending) - 1:
                    entry = obs.get("entry", {})
                    if set(entry) != set(state["history"]) or any(
                        not math.isfinite(x) or x <= 0 for x in entry.values()
                    ):
                        raise ValueError("缺少滚动标签入场价")
                elif "entry" in obs:
                    raise ValueError("尚未到期的组件含入场价")
            self.pending, self.correlations = pending, correlations
        self.history = {s: list(v) for s, v in state["history"].items()}
        self.count, self.last_at = state["count"], state["last_at"]
