"""横截面选股与线性约束组合；缓冲容量固定，无解直接暴露求解器诊断。"""

from decimal import Decimal

import numpy as np
from scipy.optimize import linprog

from qrs.strategy.definition.core import TargetDecision


class TopKBufferConstructor:
    """优先保留缓冲区内旧仓，再按分数及代码稳定补位；停牌仓占用容量。"""

    def __init__(
        self, k: int, buffer: int = 0, *, short_k=0, long_budget=1.0, short_budget=0.0
    ):
        """冻结两侧容量、资金预算与保留带宽；默认采用全额多头。"""
        if (
            not isinstance(k, int)
            or not isinstance(buffer, int)
            or k <= 0
            or buffer < 0
            or not isinstance(short_k, int)
            or short_k < 0
            or not np.isfinite([long_budget, short_budget]).all()
            or long_budget <= 0
            or short_budget < 0
            or bool(short_k) != bool(short_budget)
        ):
            raise ValueError("容量及缓冲须为有效整数，两侧预算须与启用侧一致")
        self.k, self.buffer = k, buffer
        self.short_k = short_k
        self.long_budget, self.short_budget = long_budget, short_budget

    def select(self, scores: dict[str, float], held=(), *, tradable=None):
        """缺分可交易仓退出，停牌仓保留；旧仓超容量时明确拒绝。"""
        held = sorted(set(held))
        if tradable is None:
            tradable = {s: True for s in set(scores) | set(held)}
        locked = [s for s in held if not tradable.get(s, False)]
        if len(locked) > self.k:
            raise ValueError("停牌旧仓超过目标容量")
        ranked = sorted(
            (s for s, v in scores.items() if np.isfinite(v)),
            key=lambda s: (-scores[s], s),
        )
        band = set(ranked[: self.k + self.buffer])
        kept = (
            locked
            + [s for s in ranked if s in held and s in band and s not in locked][
                : self.k - len(locked)
            ]
        )
        fill = [
            s
            for s in ranked
            if s not in kept and s not in held and tradable.get(s, False)
        ]
        return kept + fill[: self.k - len(kept)]

    def construct(self, scores, previous, *, tradable=None):
        """两侧独立缓冲，停牌仓固定，先多后空分配名额且同票只入一侧。"""
        if not self.short_k and any(w < 0 for w in previous.values()):
            raise ValueError("多空模式必须显式声明 short_k 和 short_budget")
        locked_shorts = {
            s
            for s, w in previous.items()
            if w < 0 and tradable is not None and not tradable.get(s, False)
        }
        longs = self.select(
            {s: v for s, v in scores.items() if s not in locked_shorts},
            [s for s, w in previous.items() if w > 0],
            tradable=tradable,
        )
        shorts = (
            TopKBufferConstructor(self.short_k, self.buffer).select(
                {s: -v for s, v in scores.items() if s not in longs},
                [s for s, w in previous.items() if w < 0 and s not in longs],
                tradable=tradable,
            )
            if self.short_k
            else []
        )
        result = {}
        for chosen, sign, budget in (
            (longs, 1, self.long_budget),
            (shorts, -1, self.short_budget),
        ):
            locked = {
                s: previous[s]
                for s in chosen
                if tradable is not None and not tradable.get(s, False)
            }
            remaining = budget - sum(abs(w) for w in locked.values())
            if remaining < 0:
                raise ValueError("停牌仓超过该侧冻结预算")
            free = [s for s in chosen if s not in locked]
            result.update(locked)
            result.update({s: sign * remaining / len(free) for s in free})
        return result


class ConstrainedCrossSectionalConstructor:
    """线性规划同时约束行业、单票、总净敞口及 ADV；L1 换手为真实目标项。"""

    def __init__(
        self,
        *,
        max_weight=0.1,
        gross_exposure=1.0,
        net_exposure=0.0,
        turnover_penalty=0.001,
        adv_fraction=0.05,
    ):
        """冻结明确的优化边界；支持多空且总敞口为上限。"""
        values = (
            max_weight,
            gross_exposure,
            net_exposure,
            turnover_penalty,
            adv_fraction,
        )
        if (
            not np.isfinite(values).all()
            or not 0 < max_weight <= 1
            or gross_exposure <= 0
            or abs(net_exposure) > gross_exposure
            or turnover_penalty < 0
            or not 0 < adv_fraction <= 1
        ):
            raise ValueError("组合约束参数无效")
        self.max_weight, self.gross, self.net = max_weight, gross_exposure, net_exposure
        self.penalty, self.adv_fraction = turnover_penalty, adv_fraction

    def construct(self, scores, previous, *, industries, adv, equity, tradable=None):
        """以权重、绝对权重和绝对换手为变量求解，行业有符号权重合计为零。"""
        symbols = sorted(set(scores) | set(previous))
        n = len(symbols)
        if not n or not np.isfinite(equity) or equity <= 0:
            raise ValueError("优化输入为空或权益无效")
        score = np.array([scores[s] for s in symbols], float)
        old = np.array([previous.get(s, 0) for s in symbols], float)
        liquidity = np.array([adv[s] for s in symbols], float)
        if (
            not np.isfinite(score).all()
            or not np.isfinite(old).all()
            or not np.isfinite(liquidity).all()
            or (liquidity < 0).any()
        ):
            raise ValueError("分数、旧仓和 ADV 必须完整且有限")
        bounds = (
            [(-self.max_weight, self.max_weight)] * n
            + [(0, None)] * n
            + [(0, None)] * n
        )
        for i, s in enumerate(symbols):
            if tradable is not None and not tradable.get(s, False):
                bounds[i] = (old[i], old[i])
        a, b = [], []
        for i in range(n):
            for sign in (-1, 1):
                row = np.zeros(3 * n)
                row[i], row[n + i] = sign, -1
                a.append(row)
                b.append(0)
                row = np.zeros(3 * n)
                row[i], row[2 * n + i] = sign, -1
                a.append(row)
                b.append(sign * old[i])
            row = np.zeros(3 * n)
            row[2 * n + i] = 1
            a.append(row)
            b.append(liquidity[i] * self.adv_fraction / equity)
        row = np.zeros(3 * n)
        row[n : 2 * n] = 1
        a.append(row)
        b.append(self.gross)
        equalities, rhs = [], []
        row = np.zeros(3 * n)
        row[:n] = 1
        equalities.append(row)
        rhs.append(self.net)
        for industry in sorted(set(industries[s] for s in symbols)):
            row = np.zeros(3 * n)
            row[:n] = [float(industries[s] == industry) for s in symbols]
            equalities.append(row)
            rhs.append(0)
        objective = np.r_[-score, np.zeros(n), np.full(n, self.penalty)]
        result = linprog(
            objective,
            A_ub=np.array(a),
            b_ub=np.array(b),
            A_eq=np.array(equalities),
            b_eq=np.array(rhs),
            bounds=bounds,
            method="highs",
        )
        if not result.success:
            raise ValueError(f"组合约束无解：{result.message}")
        return dict(zip(symbols, result.x[:n], strict=True))


class MultiFactorPortfolioCore:
    """把同一组合构建器接到纯策略协议；分数必须已通过输入可知时间核验。"""

    def __init__(self, constructor):
        """注入构建器；核心不保存券商或引擎对象。"""
        self.constructor = constructor

    def decide(self, context):
        """按真实持仓市值计算旧权重，冻结输入提供的下一执行时间。"""
        if set(context.portfolio.quantities) - set(context.portfolio.position_values):
            raise ValueError("组合旧仓缺少按合约乘数核验的市值")
        previous = {
            s: float(value / context.portfolio.equity)
            for s, value in context.portfolio.position_values.items()
        }
        weights = self.constructor.construct(
            context.features["scores"],
            previous,
            **context.features.get("constructor_inputs", {}),
        )
        return TargetDecision(
            weights={s: Decimal(str(w)) for s, w in weights.items()},
            timing=context.features["timing"],
            untradable=tuple(
                s
                for s, active in context.features.get("constructor_inputs", {})
                .get("tradable", {})
                .items()
                if not active
            ),
        )
