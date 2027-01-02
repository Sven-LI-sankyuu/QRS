"""冻结实验、执行审计和历史参数方案的只读投影。"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

import numpy as np

from qrs.config import Settings
from qrs.contracts import RunMode
from qrs.data.assets.contracts import CrossFrequencyDatasetRef
from qrs.data.assets.paths import resolve_dataset
from qrs.experiment.artifacts.lifecycle import core_available
from qrs.experiment.definition.contracts import (
    BacktestSelectionConfig,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import load_contract
from qrs.experiment.query.diagnostics_query import DiagnosticsQuery
from qrs.experiment.query.models import (
    ExecutionSummary,
    ExperimentDetail,
    ExperimentSummary,
    MetricSummary,
    ParameterVariantSummary,
)
from qrs.experiment.query.mt5_metrics import mt5_metrics
from qrs.factor.evaluation.metric import ResearchMetric
from qrs.factor.query.factor_query import FactorQuery, factor_report_scope
from qrs.io import read_json, read_yaml
from qrs.strategy.definition.contracts import StrategyDefinition
from qrs.strategy.definition.registry import (
    StrategyNotFoundError,
    list_strategies,
    strategy_descriptor,
)


class ExperimentQuery(DiagnosticsQuery, FactorQuery):
    """冻结实验、执行审计和历史参数方案的只读投影。"""

    settings: Settings
    registry: Registry

    def experiments(self, mode: str | None = None) -> list[dict[str, Any]]:
        """列出含代表参数方案的 Experiment 摘要。"""
        if mode is not None and mode not in {"research", "backtest"}:
            raise ValueError("实验类别必须为 research 或 backtest")
        return [
            item.model_dump(mode="json")
            for item in self._experiment_summaries()
            if mode is None or item.mode == mode
        ]

    def experiment(self, experiment_id: str) -> dict[str, Any]:
        """读取冻结合同、参数方案与底层执行记录。"""
        return self._experiment_detail(experiment_id).model_dump(mode="json")

    def runs(self, experiment_id: str | None = None) -> list[dict[str, Any]]:
        """列出全部 Runs 或指定实验 Runs，并移除内部路径。"""
        rows = self.registry.list_runs(experiment_id)
        return [self._without_paths(item) for item in rows]

    def run(self, run_id: str) -> dict[str, Any]:
        """读取 Run 事实、指标和成功工件清单。"""
        path = self.registry.get_run_path(run_id)
        if path.name.startswith("."):
            record = self.registry.get_run_record(run_id)
            return record.model_dump(mode="json") | {
                "metrics": None,
                "manifest": None,
                "artifact_state": None,
            }
        from qrs.data.assets.reference_access import check_run_access

        check_run_access(self.settings, path)
        payload = read_yaml(path / "run.yaml")
        payload.setdefault("failure_stage", None)
        metrics_path = path / "metrics.json"
        manifest_path = path / "manifest.json"
        state_path = path / "artifact_state.json"
        artifact_state = read_json(state_path) if state_path.is_file() else None
        payload["metrics"] = (
            read_json(metrics_path)
            if payload["resolved_config"]["mode"] == "research"
            and metrics_path.is_file()
            else read_json(metrics_path)
            if metrics_path.is_file() and core_available(artifact_state)
            else None
        )
        payload["manifest"] = (
            read_json(manifest_path) if manifest_path.is_file() else None
        )
        payload["artifact_state"] = artifact_state
        reference = path.parents[1] / "source_ref.json"
        payload["source_reference"] = (
            read_json(reference) if reference.is_file() else None
        )
        return payload

    def _experiment_summaries(
        self, *, limit: int | None = None
    ) -> list[ExperimentSummary]:
        """读取物化摘要并验证策略归属，保持详情与 CLI 的完整兼容合同。"""
        summaries = [
            ExperimentSummary.model_validate(row)
            for row in self.registry.list_experiment_summaries(limit=limit)
        ]
        available = {
            definition.strategy_id for definition in list_strategies(self.settings)
        }
        for summary in summaries:
            if summary.variant_count == 1 and summary.completed_variant_count == 1:
                summary.selection_status = "single"
                summary.representative_variant = (
                    summary.representative_variant or summary.browser_variant
                )
            if summary.strategy_id is not None and summary.strategy_id not in available:
                summary.integrity_status = "missing_strategy"
                summary.integrity_error = (
                    f"实验 {summary.experiment_id} 缺少策略定义 {summary.strategy_id}"
                )
        return summaries

    def experiment_page(self, **filters: Any) -> dict[str, Any]:
        """返回网页专用轻量分页，同时核对当页策略归属。"""
        page = self.registry.experiment_page(**filters)
        available = {
            definition.strategy_id for definition in list_strategies(self.settings)
        }
        for item in page["items"]:
            item["integrity_status"] = (
                "ok"
                if item["strategy_id"] is None or item["strategy_id"] in available
                else "missing_strategy"
            )
            item["integrity_error"] = (
                None
                if item["integrity_status"] == "ok"
                else f"实验 {item['experiment_id']} 缺少策略定义 {item['strategy_id']}"
            )
        return page

    def missing_strategy_summary(
        self, experiment_id: str, error: str
    ) -> ExperimentSummary:
        """策略缺失时只公开冻结身份和明确错误，结果与参数模型保持不可用。"""
        path = self.registry.get_experiment_path(experiment_id)
        contract = load_contract(path)
        variants = contract.resolved_variants
        variant_count = len(variants) if variants else 1
        return ExperimentSummary(
            experiment_id=experiment_id,
            name=contract.name,
            hypothesis=contract.hypothesis,
            strategy_id=contract.strategy_id,
            strategy_name=contract.strategy_id,
            strategy_functional_kind=None,
            mode=contract.mode.value,
            status=self.registry.get_experiment(experiment_id)["status"],
            created_at=contract.created_at.isoformat(),
            source_id=contract.data.source_id,
            dataset_id=contract.data.dataset_id,
            dataset_revision=contract.data.revision,
            start=contract.data.start.isoformat(),
            end_exclusive=contract.data.end_exclusive.isoformat(),
            symbol_count=None
            if isinstance(contract.data, CrossFrequencyDatasetRef)
            else len(contract.data.symbols),
            variant_count=variant_count,
            completed_variant_count=None,
            failed_variant_count=None,
            selection_status="unavailable",
            integrity_status="missing_strategy",
            integrity_error=error,
            compatibility_warnings=[error],
        )

    def experiment_result_run(
        self, experiment_id: str, variant: str | None = None, *, purpose: str = "result"
    ) -> str:
        """验证方案归属，选择成功结果或明确的审计／冷态执行。"""
        detail = self._experiment_detail(experiment_id)
        selected = (
            next((row for row in detail.variants if row.variant_key == variant), None)
            if variant
            else detail.representative_variant
            or detail.browser_variant
            or (detail.variants[0] if len(detail.variants) == 1 else None)
        )
        if selected is None:
            raise ValueError("参数方案不存在或需指定历史方案")
        if purpose == "audit":
            if not selected.executions:
                raise FileNotFoundError("该实验方案尚无执行记录")
            return selected.executions[-1].run_id
        if purpose == "cold":
            cold = [
                row
                for row in selected.executions
                if row.artifact_state
                in {"warm", "cold", "rehydrate_failed", "rehydrating"}
            ]
            if not cold:
                raise ValueError("所选方案没有可恢复的冷态结果")
            return cold[-1].run_id
        if selected.result_run_id is None:
            raise FileNotFoundError("所选方案尚无可用成功结果")
        return selected.result_run_id

    def _experiment_strategy(
        self, experiment_id: str, strategy_id: str
    ) -> StrategyDefinition:
        """按实验明确的策略 ID 查询定义，附上归属失败的实验身份。"""
        from qrs.storage.plugin_snapshots import frozen_strategy_descriptor

        frozen = frozen_strategy_descriptor(
            self.settings, self.registry.get_experiment_path(experiment_id), strategy_id
        )
        if frozen is not None:
            return StrategyDefinition.model_validate(frozen[0])
        try:
            return strategy_descriptor(strategy_id, self.settings)[0]
        except StrategyNotFoundError as exc:
            raise StrategyNotFoundError(
                f"实验 {experiment_id} 引用了当前后端未登记的策略: {strategy_id}"
            ) from exc

    def _factor_references(self, experiment_id: str) -> list[dict[str, str]]:
        """批量解析当前定义；任何关联已撤下时整体回到因子库导航。"""
        from qrs.factor.definition.registry import list_factors

        identities = self.registry.experiment_factor_ids(experiment_id)
        if not identities:
            return []
        names = {row.factor_id: row.name for row in list_factors(self.settings)}
        if any(identity not in names for identity in identities):
            return []
        return [
            {"factor_id": identity, "name": names[identity]} for identity in identities
        ]

    @factor_report_scope()
    def _experiment_detail(self, experiment_id: str) -> ExperimentDetail:
        """从冻结合同和运行工件构造一项完整研究视图。"""
        experiment_path = self.registry.get_experiment_path(experiment_id)
        contract = load_contract(experiment_path)
        registry_experiment = self.registry.get_experiment(experiment_id)
        if (
            contract.experiment_id != experiment_id
            or contract.strategy_id != registry_experiment["strategy_id"]
        ):
            raise RuntimeError(f"实验合同与 Registry 身份不一致: {experiment_id}")
        definition = (
            self._experiment_strategy(experiment_id, contract.strategy_id)
            if contract.strategy_id
            else None
        )
        registry_rows = {
            row["run_id"]: row
            for row in self.registry.list_runs(experiment_id, include_record=True)
        }
        grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(
            list
        )
        expected: dict[str, dict[str, Any]] = {
            self._parameter_key(parameters): parameters
            for parameters in contract.resolved_variants
        }
        warnings: list[str] = []
        completed = [
            row["run_id"]
            for row in registry_rows.values()
            if row["status"] == "completed" and isinstance(row.get("metrics"), dict)
        ]
        if completed and contract.mode is RunMode.BACKTEST:
            engine = self._backtest_facts(completed[-1])["engine"]
        else:
            from qrs.experiment.artifacts.result_facts import portfolio_metadata

            engine = portfolio_metadata(
                contract, sampled=False, weights=False, orders=False
            )
            engine["engine_id"] = contract.engine or getattr(
                contract.data,
                "engine_id",
                "vnpy" if contract.mode is RunMode.BACKTEST else "research",
            )
            engine["name"] = engine["engine_id"]
        warnings.extend(engine["notes"])
        # 独立因子实验把方案保存在研究规格中，策略参数恒为空。
        parameter_field = (
            "research_specification"
            if contract.factor_research is not None
            else "strategy_parameters"
        )
        for run_id, row in registry_rows.items():
            payload = row.get("record")
            if not isinstance(payload, dict):
                raise RuntimeError(f"Registry 缺少 Run 检索记录: {run_id}")
            if (
                payload["strategy_id"] != contract.strategy_id
                or payload["experiment_id"] != experiment_id
            ):
                raise RuntimeError(f"Run 与所属实验的策略身份不一致: {run_id}")
            parameters = payload["resolved_config"][parameter_field]
            key = self._parameter_key(parameters)
            if contract.factor_research is not None and key not in expected:
                raise RuntimeError(f"Run 的因子研究规格与冻结方案不一致: {run_id}")
            expected.setdefault(key, parameters)
            grouped[key].append((payload, row))

        output_keys: dict[str, list[str]] = {}
        for parameters, specification in zip(
            contract.resolved_variants,
            contract.research_specifications,
            strict=bool(contract.research_specifications),
        ):
            output_keys[self._parameter_key(parameters)] = cast(
                list[str], specification.get("output_keys", [])
            )

        variants: list[ParameterVariantSummary] = []
        for index, key in enumerate(sorted(expected), start=1):
            executions = sorted(
                grouped.get(key, []), key=lambda item: item[0]["created_at"]
            )
            successful = [
                item
                for item in executions
                if item[0]["status"] == "completed"
                and isinstance(item[1].get("metrics"), dict)
            ]
            result_payload, result_row = successful[-1] if successful else (None, None)
            if result_payload is not None and contract.mode.value == "research":
                self._assert_research_integrity(str(result_payload["run_id"]))
            latest_payload = executions[-1][0] if executions else None
            metrics = self._metric_summary(
                result_row.get("metrics") if result_row else None,
                str(result_payload["run_id"]) if result_payload is not None else None,
                data=contract.data,
            )
            if metrics is not None and engine["comparison"].get("currency"):
                metrics.currency = engine["comparison"]["currency"]
            validation_sharpe = self._validation_sharpe(metrics)
            research_metric: float | None = None
            research_sample_count: int | None = None
            selection_reason: str | None = None
            if (
                contract.mode.value == "research"
                and result_payload is not None
                and contract.selection is not None
            ):
                research_metric, research_sample_count, selection_reason = (
                    self._research_score(
                        str(result_payload["run_id"]), contract.selection
                    )
                )
            variants.append(
                ParameterVariantSummary(
                    variant_key=f"variant-{index:03d}",
                    parameters=expected[key],
                    status=(
                        "completed"
                        if result_payload is not None
                        else "cold"
                        if any(item[0]["status"] == "completed" for item in executions)
                        else str(latest_payload["status"])
                        if latest_payload is not None
                        else "registered"
                    ),
                    result_run_id=(
                        str(result_payload["run_id"])
                        if result_payload is not None
                        else None
                    ),
                    metrics=metrics,
                    validation_sharpe_ratio=validation_sharpe,
                    research_metric=research_metric,
                    research_sample_count=research_sample_count,
                    selection_reason=selection_reason,
                    research_output_keys=output_keys.get(
                        key,
                        [
                            str(item["factor_key"])
                            for item in expected[key].get("factors", [])
                        ],
                    ),
                    executions=[
                        ExecutionSummary(
                            run_id=str(payload["run_id"]),
                            status=str(payload["status"]),
                            created_at=str(payload["created_at"]),
                            finished_at=(
                                str(payload["finished_at"])
                                if payload.get("finished_at")
                                else None
                            ),
                            retry_of=payload.get("retry_of"),
                            error=payload.get("error"),
                            failure_stage=payload.get("failure_stage"),
                            **self._execution_artifact_state(str(payload["run_id"])),
                        )
                        for payload, _ in executions
                    ],
                )
            )

        representative, browser_variant, selection_status = self._select_variants(
            variants, contract
        )
        if representative is not None:
            representative.is_representative = True
        data = contract.data
        universe_revision = getattr(data, "universe_revision", None)
        symbol_count = len(data.symbols)
        if isinstance(data, CrossFrequencyDatasetRef):
            summary = read_json(
                resolve_dataset(
                    self.settings,
                    data.source_id,
                    data.dataset_id,
                    data.revision,
                )
                / "summary.json"
            )
            symbol_count = int(summary["symbol_count"])
        common = {
            "group": contract.group,
            "tags": contract.tags,
            "experiment_id": contract.experiment_id,
            "name": contract.name,
            "hypothesis": contract.hypothesis,
            "strategy_id": contract.strategy_id,
            "selected_engine": contract.engine
            or getattr(contract.data, "engine_id", None)
            or ("vnpy" if contract.mode.value == "backtest" else "research"),
            "strategy_name": definition.name if definition else "因子研究",
            "strategy_functional_kind": definition.strategy_functional_kind.value
            if definition
            else None,
            "strategy_business_family": (
                definition.strategy_business_family.value
                if definition and definition.strategy_business_family
                else None
            ),
            "mode": contract.mode.value,
            "status": registry_experiment["status"],
            "created_at": contract.created_at.isoformat(),
            "source_id": contract.data.source_id,
            "dataset_id": contract.data.dataset_id,
            "dataset_revision": contract.data.revision,
            "universe_revision": universe_revision,
            "start": contract.data.start.isoformat(),
            "end_exclusive": contract.data.end_exclusive.isoformat(),
            "symbol_count": symbol_count,
            "variant_count": len(variants),
            "completed_variant_count": sum(
                item.status == "completed" for item in variants
            ),
            "failed_variant_count": sum(
                item.status in {"failed", "cancelled"} for item in variants
            ),
            "selection_status": selection_status,
            "selection": contract.selection.model_dump(mode="json")
            if contract.selection
            else None,
            "compatibility_warnings": warnings,
            "research_targets": sorted(
                {
                    str(label["label_key"])
                    for specification in cast(
                        list[dict[str, Any]], contract.research_specifications
                    )
                    for label in specification.get("evaluation", {}).get("labels", [])
                }
            ),
            "representative_variant": representative,
            "browser_variant": browser_variant,
        }
        from qrs.storage.plugin_snapshots import plugin_snapshot_reference

        plugins = plugin_snapshot_reference(experiment_path)
        return ExperimentDetail(
            factors=self._factor_references(experiment_id),
            plugin_snapshot=plugins["sha256"] if plugins else None,
            **common,
            engine=engine,
            description=contract.description,
            code_revision=contract.code_revision,
            data=contract.data.model_dump(mode="json"),
            strategy_parameters=contract.strategy_parameters,
            parameter_space=contract.parameter_space,
            portfolio=(
                contract.portfolio.model_dump(mode="json")
                if contract.portfolio is not None
                else None
            ),
            cost=(
                contract.cost.model_dump(mode="json")
                if contract.cost is not None
                else None
            ),
            execution=(
                contract.execution.model_dump(mode="json")
                if contract.execution is not None
                else None
            ),
            evaluation=(
                contract.evaluation.model_dump(mode="json")
                if contract.evaluation
                else None
            ),
            performance=(
                contract.performance.model_dump(mode="json")
                if contract.performance is not None
                else {"annual_risk_free_rate": 0.0, "periods_per_year": 240}
                if contract.mode.value == "backtest"
                and engine["capabilities"]["rehydratable"]
                else None
            ),
            variants=variants,
        )

    def _execution_artifact_state(self, run_id: str) -> dict[str, str | None]:
        """返回执行记录的结果物化状态，热态使用空值。"""
        state_path = self.registry.get_run_path(run_id) / "artifact_state.json"
        if not state_path.is_file():
            return {"artifact_state": None, "rehydrate_error": None}
        state = read_json(state_path)
        return {
            "artifact_state": str(state.get("state", "unknown")),
            "rehydrate_error": (
                str(state["rehydrate_error"]) if state.get("rehydrate_error") else None
            ),
        }

    def _assert_research_integrity(self, run_id: str) -> None:
        """读取清单并检查必需文件存在，完整性损坏不能显示成正常空态。"""
        path = self.registry.get_run_path(run_id)
        manifest = read_json(path / "manifest.json")
        if manifest.get("run_id") != run_id:
            raise ValueError(f"研究 manifest 身份不一致: {run_id}")
        names = {item["path"] for item in manifest["files"]}
        required = {
            "factor_metrics.json",
            "factors.parquet",
        }
        metrics = self._factor_report(run_id)
        if metrics.get("schema_version") == "3.0":
            analyses = metrics["evaluation"]["analyses"]
            if any(
                item["kind"] in {"cross_sectional", "static_comparison"}
                for item in analyses
            ):
                required.add("factor_periods.parquet")
            if any(
                item["kind"] == "cross_sectional" and item["quantiles"] is not None
                for item in analyses
            ):
                required.add("factor_quantiles.parquet")
            for capability in metrics["required_outputs"]:
                required.add(
                    {
                        "relations": "factor_relations.parquet",
                        "combinations": "factor_combination.parquet",
                        "events": "factor_events.parquet",
                    }[capability]
                )
        if not names & {"factor_observations.parquet", "factor_value_refs.json"}:
            raise ValueError("研究 manifest 缺少原始观察或共享值引用")
        if not required <= names:
            raise ValueError(f"研究 manifest 缺少必需文件: {sorted(required - names)}")
        for name in names:
            if Path(name).name != name:
                raise ValueError("研究 manifest 包含非法工件路径")
            if not (path / name).is_file():
                raise FileNotFoundError(f"研究必需工件损坏或丢失: {name}")
        if "factor_value_refs.json" in names:
            from qrs.data.assets.paths import resolve_dataset

            for item in read_json(path / "factor_value_refs.json")["references"]:
                reference = item["reference"]
                source = resolve_dataset(
                    self.settings,
                    reference["source_id"],
                    reference["dataset_id"],
                    reference["revision"],
                )
                if not (source / "values.parquet").is_file():
                    raise FileNotFoundError("研究引用的共享原始值已丢失")

    def _select_variants(
        self, variants: list[ParameterVariantSummary], contract: Any
    ) -> tuple[ParameterVariantSummary | None, ParameterVariantSummary | None, str]:
        """按运行模式使用冻结规则选择代表方案并另给浏览默认。"""
        completed = [item for item in variants if item.status == "completed"]
        browser = (
            sorted(completed, key=lambda item: item.variant_key)[0]
            if completed
            else None
        )
        if len(variants) == 1 and browser is not None:
            return browser, browser, "single"
        active_statuses = {"registered", "pending", "running"}
        if any(item.status in active_statuses for item in variants):
            return None, browser, "selection_pending"
        if any(item.status in {"failed", "cancelled"} for item in variants):
            return None, browser, "manual_required" if browser else "unavailable"
        if contract.mode.value == "research":
            if contract.selection is None:
                return None, browser, "browser_default" if browser else "unavailable"
            research_eligible = [
                item
                for item in completed
                if item.research_metric is not None
                and item.research_sample_count is not None
                and item.research_sample_count >= contract.selection.min_samples
            ]
            if not research_eligible:
                return None, browser, "manual_required"
            selected = sorted(
                research_eligible,
                key=lambda item: (
                    (
                        -cast(float, item.research_metric)
                        if contract.selection.direction == "maximize"
                        else cast(float, item.research_metric)
                    ),
                    item.variant_key,
                ),
            )[0]
            return selected, browser, "automatic"
        selection = getattr(contract, "selection", None)
        if isinstance(selection, BacktestSelectionConfig):
            backtest_eligible: list[tuple[float, ParameterVariantSummary]] = []
            for item in completed:
                metrics = item.metrics
                if metrics is None:
                    continue
                validation = metrics.evaluation_periods.get("validation")
                if not isinstance(validation, dict):
                    continue
                validation_return = validation.get("total_return_percent")
                validation_sharpe = validation.get("sharpe_ratio")
                if not isinstance(validation_return, int | float) or not isinstance(
                    validation_sharpe, int | float
                ):
                    continue
                if (
                    validation_return < selection.minimum_validation_return_percent
                    or validation_sharpe < selection.minimum_validation_sharpe_ratio
                ):
                    continue
                if selection.maximum_max_drawdown_percent is not None and (
                    metrics.max_ddpercent is None
                    or abs(metrics.max_ddpercent)
                    > selection.maximum_max_drawdown_percent
                ):
                    continue
                if selection.minimum_completed_trade_count is not None and (
                    metrics.completed_trade_count is None
                    or metrics.completed_trade_count
                    < selection.minimum_completed_trade_count
                ):
                    continue
                if selection.maximum_transaction_cost_ratio_percent is not None and (
                    metrics.transaction_cost_ratio_percent is None
                    or metrics.transaction_cost_ratio_percent
                    > selection.maximum_transaction_cost_ratio_percent
                ):
                    continue
                if selection.maximum_sector_market_value_fraction is not None and (
                    metrics.maximum_sector_market_value_fraction is None
                    or metrics.maximum_sector_market_value_fraction
                    > selection.maximum_sector_market_value_fraction
                ):
                    continue
                if selection.maximum_sector_open_risk_fraction is not None and (
                    metrics.maximum_sector_open_risk_fraction is None
                    or metrics.maximum_sector_open_risk_fraction
                    > selection.maximum_sector_open_risk_fraction
                ):
                    continue
                score = (
                    float(validation_sharpe)
                    if selection.metric == "validation_sharpe_ratio"
                    else float(validation_return)
                )
                backtest_eligible.append((score, item))
            if not backtest_eligible:
                return None, browser, "manual_required" if browser else "unavailable"
            selected = sorted(
                backtest_eligible,
                key=lambda pair: (-pair[0], pair[1].variant_key),
            )[0][1]
            return selected, browser, "automatic"
        return None, browser, "browser_default" if browser else "unavailable"

    def _research_score(
        self, run_id: str, selection: Any
    ) -> tuple[float | None, int, str | None]:
        """只解释已生成的选择工件；无定义保留原因，损坏文件明确失败。"""
        value: Any = self._factor_report(run_id)
        if value.get("schema_version") != "3.0" or "results" not in value:
            raise ValueError("具名选择缺少 3.0 结果工件")
        matches = [
            ResearchMetric.model_validate(item)
            for item in value["results"]
            if item.get("output_key") == selection.output_key
            and item.get("stage") == selection.stage
            and item.get("label_key") == selection.label_key
            and item.get("segment") == "validation"
            and item.get("method") == "cross_sectional"
            and item.get("metric") == selection.metric
        ]
        if len(matches) != 1:
            raise ValueError("必需的验证选择结果缺失或重复")
        metric = matches[0]
        if metric.sample_unit != "periods":
            raise ValueError("研究选择样本单位必须为有效期数")
        reason = metric.reason
        if metric.sample_count < selection.min_samples:
            reason = (
                reason or f"有效期数 {metric.sample_count} < {selection.min_samples}"
            )
        return metric.value, metric.sample_count, reason

    def _metric_summary(
        self, metrics: Any, run_id: str | None = None, *, data=None
    ) -> MetricSummary | None:
        """从可扩展指标工件中提取公共比较合同。"""
        if not isinstance(metrics, dict):
            return None
        if metrics.get("mode") == "research":
            return None
        if metrics.get("engine_id") == "mt5" and run_id:
            metrics = metrics | mt5_metrics(
                metrics,
                self.registry.get_run_path(run_id),
                run_id,
                self.registry.mt5_policy,
            )
        if metrics.get("currency") is None and run_id is not None:
            from qrs.data.research.input import frozen_feed_contract

            data = data or self.registry.get_run_record(run_id).resolved_config.data
            if data.source_id == "data_feed":
                contract, _ = frozen_feed_contract(
                    self.settings,
                    f"{data.feed_id or data.dataset_id}@{data.revision}",
                    require_research=False,
                )
                if contract.currency != "per_record":
                    metrics = {**metrics, "currency": contract.currency}
        fields = MetricSummary.model_fields
        return MetricSummary.model_validate(
            {key: value for key, value in metrics.items() if key in fields}
        )

    def _validation_sharpe(self, metrics: MetricSummary | None) -> float | None:
        """读取验证区间夏普比率，缺失时保持空值。"""
        if metrics is None:
            return None
        validation = metrics.evaluation_periods.get("validation")
        if not isinstance(validation, dict):
            return None
        value = validation.get("sharpe_ratio")
        return (
            float(value)
            if isinstance(value, int | float) and np.isfinite(value)
            else None
        )

    def _parameter_key(self, parameters: dict[str, Any]) -> str:
        """生成只用于查询层分组和确定性排序的规范参数文本。"""
        return json.dumps(
            parameters, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    def _without_paths(self, payload: dict[str, Any]) -> dict[str, Any]:
        """递归移除只对本机存储实现有意义的路径字段。"""
        return {
            key: self._without_paths(value)
            if isinstance(value, dict)
            else [
                self._without_paths(item) if isinstance(item, dict) else item
                for item in value
            ]
            if isinstance(value, list)
            else value
            for key, value in payload.items()
            if key not in {"path", "source_config"}
        }
