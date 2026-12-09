"""跨实验可比性核对与共用账户口径的曲线比较。"""

from __future__ import annotations

from typing import Any

from qrs.config import Settings
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import (
    load_contract,
)
from qrs.experiment.query.models import (
    ComparisonCurvePoint,
    ComparisonItem,
    ExperimentDetail,
    ResultComparison,
)


class ComparisonQuery:
    """跨实验可比性核对与共用账户口径的曲线比较。"""

    settings: Settings
    registry: Registry

    def result_comparison(
        self, experiment_ids: list[str], variant_keys: list[str] | None = None
    ) -> dict[str, Any]:
        """按各实验代表方案生成可比性审计和归一化时序。"""
        if not experiment_ids or len(experiment_ids) > 8:
            raise ValueError("结果比较必须选择 1 到 8 个 Experiment")
        if len(set(experiment_ids)) != len(experiment_ids):
            raise ValueError("结果比较不能重复选择同一 Experiment")
        details = [self._experiment_detail(item) for item in experiment_ids]
        if len({item.mode for item in details}) != 1:
            raise ValueError("因子统计实验与策略回测实验必须分别比较，请选择同一类别")
        if variant_keys is not None and len(variant_keys) != len(details):
            raise ValueError("variant 必须与 experiment_id 按顺序逐一对应")
        chosen = []
        for index, detail in enumerate(details):
            variant = detail.representative_variant or detail.browser_variant
            if variant_keys is not None:
                variant = next(
                    (
                        item
                        for item in detail.variants
                        if item.variant_key == variant_keys[index]
                    ),
                    None,
                )
                if variant is None:
                    raise ValueError(f"无效参数方案: {variant_keys[index]}")
            chosen.append(variant)
        missing = [
            item.experiment_id
            for item, variant in zip(details, chosen, strict=True)
            if variant is None or variant.result_run_id is None
        ]
        if missing:
            raise ValueError(f"这些 Experiment 需要手动选择参数方案: {missing}")
        comparison_details = [
            item.model_copy(update={"representative_variant": variant})
            for item, variant in zip(details, chosen, strict=True)
        ]
        differences = self._comparison_differences(comparison_details)
        items: list[ComparisonItem] = []
        for detail, variant in zip(details, chosen, strict=True):
            if variant is None or variant.result_run_id is None:
                raise RuntimeError("代表参数方案缺少成功 Run")
            curve: list[ComparisonCurvePoint] = []
            curve_basis = None
            if detail.mode == "backtest":
                account = self.run_diagnostics(variant.result_run_id, "account")
                curve_basis = account.get("curve_basis")
                if curve_basis == "realized_balance":
                    curve = [
                        ComparisonCurvePoint(
                            date=point["date"][:10],
                            equity=1 + point["return_pct"] / 100,
                            cumulative_return_percent=point["return_pct"],
                            drawdown_percent=point["drawdown_pct"],
                        )
                        for point in account["realized_balance"]
                    ]
                else:
                    curve = [
                        ComparisonCurvePoint(
                            date=point["date"][:10],
                            equity=point["net_index"] / 100,
                            cumulative_return_percent=point["net_index"] - 100,
                            drawdown_percent=point["net_drawdown_percent"],
                        )
                        for point in account["points"]
                    ]
            items.append(
                ComparisonItem(
                    experiment_id=detail.experiment_id,
                    experiment_name=detail.name,
                    strategy_id=detail.strategy_id,
                    strategy_name=detail.strategy_name,
                    mode=detail.mode,
                    selection_status=detail.selection_status,
                    variant=variant,
                    curve=curve,
                    curve_basis=curve_basis,
                    engine=detail.engine,
                    selection=detail.selection,
                    research_targets=detail.research_targets,
                    compatibility_warnings=detail.compatibility_warnings,
                )
            )
        if len({item.curve_basis for item in items}) > 1:
            differences.append("比较包含不同来源或采样口径的收益曲线")
        curves = [item.curve for item in items if item.mode == "backtest"]
        overlap_start = overlap_end = None
        if curves:
            if any(not curve for curve in curves):
                raise ValueError("比较结果缺少账户曲线，无法确定共同区间")
            overlap_start = max(curve[0].date for curve in curves)
            overlap_end = min(curve[-1].date for curve in curves)
            if overlap_start > overlap_end:
                raise ValueError("所选实验没有共同重叠区间")
            for item in items:
                item.curve = [
                    point
                    for point in item.curve
                    if overlap_start <= point.date <= overlap_end
                ]
            if any(not item.curve for item in items):
                raise ValueError("共同区间内缺少实际账户观测")
            shared_days = set.intersection(
                *[{point.date for point in item.curve} for item in items]
            )
            if not shared_days:
                raise ValueError("共同区间内没有同日账户观测")
            overlap_start, overlap_end = min(shared_days), max(shared_days)
            for item in items:
                points = [point for point in item.curve if point.date in shared_days]
                base = points[0].equity
                if base <= 0:
                    raise ValueError("重叠区间期初权益须为正数")
                peak = 1.0
                for point in points:
                    point.equity /= base
                    peak = max(peak, point.equity)
                    point.cumulative_return_percent = (point.equity - 1) * 100
                    point.drawdown_percent = (point.equity / peak - 1) * 100
                item.curve = points
        return ResultComparison(
            overlap_start=overlap_start,
            overlap_end=overlap_end,
            comparable=not differences,
            differences=differences,
            items=items,
        ).model_dump(mode="json")

    def _comparison_differences(self, details: list[ExperimentDetail]) -> list[str]:
        """逐项核对会影响结果解释的冻结研究条件。"""
        if len(details) < 2:
            return []
        labels = {
            "mode": "运行模式不同",
            "data": "数据、标的集合或研究区间不同",
            "portfolio": "组合资金或总敞口不同",
            "cost": "费用或滑点假设不同",
            "execution": "执行规则不同",
            "evaluation": "评价分段不同",
            "performance": "年化周期或无风险收益率不同",
            "selection": "选择目标、阶段、标签或样本要求不同",
        }
        first = details[0]
        differences: list[str] = []
        for detail in details:
            differences.extend(
                warning
                for warning in detail.engine.get("comparison_warnings", [])
                if warning not in differences
            )
        comparison_fields = {
            "commission": "佣金口径不同",
            "initial_capital": "初始资金不同",
            "currency": "账户货币不同",
            "quote_model": "报价模型不同",
        }
        for field, label in comparison_fields.items():
            values = [item.engine.get("comparison", {}).get(field) for item in details]
            if any(value != values[0] for value in values[1:]):
                differences.append(label)
        for field, label in labels.items():
            reference = getattr(first, field)
            actual = [getattr(item, field) for item in details[1:]]
            if field == "selection" and first.mode == "research":
                reference = {
                    key: value
                    for key, value in (reference or {}).items()
                    if key != "output_key"
                }
                actual = [
                    {
                        key: value
                        for key, value in (value or {}).items()
                        if key != "output_key"
                    }
                    for value in actual
                ]
            if any(value != reference for value in actual):
                differences.append(label)
        if first.mode == "research":

            def research_conditions(item: ExperimentDetail) -> dict[str, Any]:
                """输出公式是可比较变量，标签、方法和处理保持共同口径。"""
                parameters = item.representative_variant or item.browser_variant
                values = (
                    parameters.parameters if parameters else item.strategy_parameters
                )
                evaluation = values.get("evaluation", {})
                contract = load_contract(
                    self.registry.get_experiment_path(item.experiment_id)
                )
                if contract.research_specifications:
                    specifications = [
                        specification
                        for resolved, specification in zip(
                            contract.resolved_variants,
                            contract.research_specifications,
                            strict=True,
                        )
                        if self._parameter_key(resolved) == self._parameter_key(values)
                    ]
                    if len(specifications) != 1:
                        raise ValueError("比较方案缺少唯一冻结研究规格")
                    evaluation = specifications[0]["evaluation"]
                analyses = [
                    {
                        key: value
                        for key, value in declaration.items()
                        if key != "output_keys"
                    }
                    for declaration in evaluation.get("analyses", [])
                ]
                return {
                    "evaluation": {**evaluation, "analyses": analyses},
                    "processing": [
                        factor.get("processing", {})
                        for factor in values.get("factors", [])
                    ],
                }

            if any(
                research_conditions(item) != research_conditions(first)
                for item in details[1:]
            ):
                differences.append("评价标签、统计方法或处理条件不同，只能并列阅读")
        else:
            if any(
                item.strategy_parameters != first.strategy_parameters
                for item in details[1:]
            ):
                differences.append("策略参数不同，作为明确比较变量展示")
        return differences
