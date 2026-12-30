"""因子定义、关联实验和按需统计明细读取。"""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as pads

from qrs.config import Settings
from qrs.data.assets.feed_evidence import read_operation
from qrs.experiment.artifacts.lifecycle import require_artifacts
from qrs.experiment.artifacts.tables import RunTableReader
from qrs.experiment.definition.index import Registry
from qrs.experiment.query.models import ExperimentSummary
from qrs.factor.definition.registry import factor_descriptor, list_factors
from qrs.factor.evaluation.metric import ResearchMetric
from qrs.factor.query.factor_summary import default_selection, factor_scoreboard
from qrs.factor.query.models import (
    FactorDetail,
    FactorResearchReference,
    FactorRunView,
    FactorSummary,
)
from qrs.io import read_json, read_yaml

_reports: ContextVar[dict | None] = ContextVar("factor_reports", default=None)


@contextmanager
def factor_report_scope():
    """同一同步请求内复用校验结果，退出后释放，禁止跨请求掩盖归档与损坏。"""
    if _reports.get() is not None:
        yield
        return
    token = _reports.set({})
    try:
        yield
    finally:
        _reports.reset(token)


def select_results(summary, **filters):
    """逐维核对同一份声明，防止各维分别存在但组合不存在。"""
    rows = summary["results"]
    for field, value in filters.items():
        if value is not None:
            rows = [r for r in rows if r[field] == value]
            if not rows:
                raise ValueError(f"无效报告引用 {field}={value}")
    return rows


class FactorQuery(RunTableReader):
    """因子定义、关联实验和按需统计明细读取。"""

    settings: Settings
    registry: Registry

    def factors(
        self,
        *,
        primary_kind: str | None = None,
        sources: set[str] | None = None,
        themes: set[str] | None = None,
        methods: set[str] | None = None,
        frequency: str | None = None,
        research_status: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """按定义标签和实际研究状态列出 Factor。"""
        progress = self.registry.factor_progress()
        summaries = [
            self._factor_summary(item, progress.get(item.factor_id, {}))
            for item in list_factors(self.settings)
        ]
        if primary_kind:
            summaries = [
                item for item in summaries if item.primary_kind == primary_kind
            ]
        if sources:
            summaries = [
                item for item in summaries if sources <= set(item.tags["source"])
            ]
        if themes:
            summaries = [
                item for item in summaries if themes <= set(item.tags["theme"])
            ]
        if methods:
            summaries = [
                item for item in summaries if methods <= set(item.tags["method"])
            ]
        if frequency:
            summaries = [
                item
                for item in summaries
                if frequency in {item.input_frequency, item.output_frequency}
            ]
        if research_status == "researched":
            summaries = [item for item in summaries if item.research_count > 0]
        elif research_status == "completed":
            summaries = [item for item in summaries if item.completed_run_count > 0]
        elif research_status == "unresearched":
            summaries = [item for item in summaries if item.research_count == 0]
        if search:
            needle = search.casefold()
            summaries = [
                item
                for item in summaries
                if needle
                in " ".join([item.factor_id, item.name, item.description]).casefold()
            ]
        summaries.sort(
            key=lambda item: (
                item.latest_research_at is None,
                "" if item.latest_research_at is None else item.latest_research_at,
                item.factor_id,
            ),
            reverse=False,
        )
        researched = [item for item in summaries if item.latest_research_at is not None]
        unresearched = [item for item in summaries if item.latest_research_at is None]
        researched.sort(
            key=lambda item: (item.latest_research_at or "", item.factor_id),
            reverse=True,
        )
        unresearched.sort(key=lambda item: item.factor_id)
        return [item.model_dump(mode="json") for item in [*researched, *unresearched]]

    def factor(self, factor_id: str) -> dict[str, Any]:
        """读取当前公式定义、严格参数 Schema 和关联研究。"""
        definition, schema = factor_descriptor(self.settings, factor_id)
        summary = self._factor_summary(definition)
        detail = summary.model_dump()
        detail["source_metadata"] = definition.source_metadata
        from qrs.storage.workspace_sources import records

        row = records(self.settings, "qrs.factor_plugins").get(factor_id)
        return FactorDetail(
            definition_version=row["snapshot"] if row else None,
            **detail,
            formula=definition.formula,
            update_rule=definition.update_rule,
            field_units=definition.field_units,
            time_rule=definition.time_rule,
            module_path=definition.module_path,
            parameter_schema=schema,
            research=self._factor_research_references(factor_id),
            experiments=[
                {
                    key: value
                    for key, value in row.items()
                    if key in ExperimentSummary.model_fields
                }
                for row in self.registry.factor_experiment_summaries(factor_id)
            ],
        ).model_dump(mode="json")

    def run_factors(self, run_id: str, limit: int = 50_000) -> list[dict[str, Any]]:
        """读取标准 FactorValue 工件。"""
        return self._run_table(run_id, "factors.parquet", limit)

    @read_operation
    def run_factor_metrics(self, run_id: str) -> dict[str, Any]:
        """读取 Factor 评价聚合指标。"""
        from qrs.data.assets.reference_access import check_run_access

        check_run_access(self.settings, self.registry.get_run_path(run_id))
        run_path = self.registry.get_run_path(run_id)
        require_artifacts(run_path, ["factor_metrics.json"])
        path = run_path / "factor_metrics.json"
        if not path.is_file():
            raise FileNotFoundError(f"Run 没有 Factor 评价工件: {run_id}")
        metrics = read_json(path)
        if metrics.get("schema_version") == "3.0":
            results = [
                ResearchMetric.model_validate(item) for item in metrics["results"]
            ]
            keys = [
                (
                    item.output_key,
                    item.stage,
                    item.label_key,
                    item.segment,
                    item.method,
                    item.metric,
                )
                for item in results
            ]
            if len(keys) != len(set(keys)):
                raise ValueError("研究数值工件含重复结果维度")
            metrics["results"] = [item.model_dump(mode="json") for item in results]
        return metrics

    @read_operation
    def _factor_report(self, run_id: str) -> dict[str, Any]:
        """只读复用本次请求中同一工作区、同一运行的完整报告。"""
        from qrs.data.assets.reference_access import check_run_access

        check_run_access(self.settings, self.registry.get_run_path(run_id))
        cache = _reports.get()
        if cache is None:
            return self.run_factor_metrics(run_id)
        key = (self, run_id)
        if key not in cache:
            cache[key] = self.run_factor_metrics(run_id)
        return cache[key]

    def run_factor_view(
        self,
        run_id: str,
        view: str,
        *,
        output_key: str | None = None,
        stage: str | None = None,
        label_key: str | None = None,
        segment: str | None = None,
        method: str | None = None,
        start: str | None = None,
        end: str | None = None,
        instrument_id: str | None = None,
        left_output_key: str | None = None,
        right_output_key: str | None = None,
        offset: int = 0,
        limit: int = 1000,
    ) -> dict[str, Any]:
        """读取具名因子研究视图，并在后端完成筛选、排序和分页。"""
        if view == "plots":
            from .factor_plots import factor_plots

            return factor_plots(
                self,
                run_id,
                output_key,
                stage,
                label_key,
                segment,
                method,
                start,
                end,
                instrument_id,
            )
        if view == "summary":
            if left_output_key is not None or right_output_key is not None:
                raise ValueError("组件对筛选仅适用于关系明细")
            summary = self._factor_report(run_id)
            modern = summary.get("schema_version") == "3.0"
            if any(item is not None for item in (start, end, instrument_id)):
                raise ValueError("汇总只支持冻结的输出、阶段、标签、分段和方法筛选")
            if not modern and any(
                item is not None for item in (stage, label_key, segment, method)
            ):
                raise ValueError("旧汇总缺少完整维度，不能推测阶段、标签或分段")
            if output_key is not None and output_key not in summary.get(
                "output_keys", summary.get("outputs", {})
            ):
                raise ValueError(f"无效研究输出: {output_key}")
            if modern:
                results = select_results(
                    summary,
                    output_key=output_key,
                    stage=stage,
                    label_key=label_key,
                    segment=segment,
                    method=method,
                )
                summary = {**summary, "results": results}
                summary.pop("event_benchmarks", None)
                series = summary.pop("quality_series")
                dates = defaultdict(set)
                for row in series:
                    dates[row["output_key"], row["stage"], row["segment"]].add(
                        row["date"]
                    )
                summary["date_index"] = [
                    dict(
                        output_key=output,
                        stage=phase,
                        segment=part,
                        dates=sorted(values),
                    )
                    for (output, phase, part), values in dates.items()
                ]
                persistence = summary.pop("persistence", [])
                deep = summary.pop("deep_research", None) or {}
                summary["diagnostics"] = {
                    "persistence": [
                        dict(output_key=o, stage=s, segment=t)
                        for o, s, t in sorted(
                            {
                                (r["output_key"], r["stage"], r["segment"])
                                for r in persistence
                            }
                        )
                    ],
                    "screening": list(deep.get("labels", {})),
                    "ablation": [
                        key
                        for key, row in deep.get("ablation_by_label", {}).items()
                        if row.get("candidates")
                    ],
                }
            scoreboard = factor_scoreboard(summary) if modern else []
            return FactorRunView(
                schema_version="3.0" if modern else "2.0",
                run_id=run_id,
                view="summary",
                total_rows=1,
                returned_rows=1,
                offset=0,
                limit=1,
                statistics_scope="完整冻结样本",
                sampling_rule="未抽样",
                summary=summary,
                default_selection=default_selection(summary, scoreboard)
                if modern
                else None,
                scoreboard=scoreboard,
            ).model_dump(mode="json")
        if offset < 0 or limit < 1 or limit > 50_000:
            raise ValueError("offset 必须非负，limit 必须位于 1 到 50000")
        run_path = self.registry.get_run_path(run_id)
        summary = (
            self._factor_report(run_id)
            if (run_path / "factor_metrics.json").is_file()
            else {}
        )
        dataset, expression, source_output = self._factor_dataset(
            run_id,
            view,
            summary,
            output_key=output_key,
            stage=stage,
            label_key=label_key,
            segment=segment,
            method=method,
            start=start,
            end=end,
            instrument_id=instrument_id,
            left_output_key=left_output_key,
            right_output_key=right_output_key,
        )
        schema_names = set(dataset.schema.names)
        total = dataset.count_rows(filter=expression)
        event_summary = (
            self._event_summary(dataset.scanner(filter=expression, batch_size=8192))
            if view == "events"
            else None
        )
        if event_summary is not None and all([output_key, stage, label_key, segment]):
            rows = [
                item
                for item in summary.get("event_benchmarks", [])
                if (
                    item["output_key"],
                    item["stage"],
                    item["label_key"],
                    item["segment"],
                )
                == (output_key, stage, label_key, segment)
                and (not start or item["date"] >= str(start)[:10])
                and (not end or item["date"] < str(end)[:10])
            ]
            if rows:
                count = sum(x["count"] for x in rows)
                event_summary["benchmark_path"] = [
                    dict(
                        relative_period=i,
                        mean_path_return=sum(values) / count,
                        sample_count=count,
                    )
                    for i, values in enumerate(
                        zip(*(x["sums"] for x in rows), strict=True)
                    )
                ]
        records = self._arrow_page(
            dataset.scanner(filter=expression, batch_size=max(1024, limit)),
            offset,
            limit,
        )
        if source_output != output_key:
            for record in records:
                record["output_key"] = output_key
                record["factor_key"] = output_key
        payload: dict[str, Any] = {
            "schema_version": "3.0" if "segment" in schema_names else "2.0",
            "run_id": run_id,
            "view": view,
            "total_rows": total,
            "returned_rows": len(records),
            "offset": offset,
            "limit": limit,
            "statistics_scope": "当前筛选范围内的完整冻结样本；不受 offset/limit 影响",
            "sampling_rule": "稳定排序后的 offset/limit 分页，未抽样",
            "event_summary": event_summary,
            view: records,
        }
        return FactorRunView.model_validate(payload).model_dump(mode="json")

    def _factor_dataset(
        self,
        run_id,
        view,
        summary,
        *,
        output_key=None,
        stage=None,
        label_key=None,
        segment=None,
        method=None,
        start=None,
        end=None,
        instrument_id=None,
        left_output_key=None,
        right_output_key=None,
    ):
        """明细分页与全量统计共用归属、共享原值核对及列筛选，返回未分页的数据集。"""
        names = {
            "values": "factors.parquet",
            "periods": "factor_periods.parquet",
            "quantiles": "factor_quantiles.parquet",
            "relations": "factor_relations.parquet",
            "combination": "factor_combination.parquet",
            "events": "factor_events.parquet",
        }
        if view not in names:
            raise ValueError(f"未知 Factor 视图: {view}")
        run_path = self.registry.get_run_path(run_id)
        if summary.get("schema_version") == "3.0":
            select_results(
                summary,
                output_key=output_key,
                stage=stage,
                label_key=label_key,
                segment=segment,
                method=method,
            )
            if instrument_id is not None and instrument_id not in set(
                pd.read_parquet(
                    run_path / "factors.parquet", columns=["instrument_id"]
                ).instrument_id
            ):
                raise ValueError("资产不属于冻结范围")
        require_artifacts(run_path, [names[view]])
        path = run_path / names[view]
        source_output = output_key
        shared_value = False
        references_path = run_path / "factor_value_refs.json"
        if view == "values" and references_path.is_file():
            if stage is None:
                raise ValueError("含共享原始值的 Run 请显式选择 raw 或 processed 阶段")
            if stage == "raw":
                if output_key is None:
                    raise ValueError("读取共享原始值需要明确 output_key")
                references = read_json(references_path)["references"]
                item = next(
                    (
                        item
                        for item in references
                        if item["factor_key"] == output_key
                        and item["reference"]["stage"] == "raw"
                    ),
                    None,
                )
                if item is not None:
                    from qrs.data.assets.contracts import DatasetRef
                    from qrs.data.assets.paths import resolve_dataset
                    from qrs.experiment.artifacts.factor_values import (
                        FactorValuesRef,
                        validate_factor_values_reference,
                    )

                    ref = item["reference"]
                    record = read_yaml(run_path / "run.yaml")["resolved_config"]
                    instance = next(
                        instance
                        for instance in record["research_specification"]["factors"]
                        if instance["factor_key"] == output_key
                    )
                    validate_factor_values_reference(
                        self.settings,
                        FactorValuesRef.model_validate(ref),
                        instance["factor_id"],
                        instance["parameters"],
                        DatasetRef.model_validate(record["data"]),
                        record["code_revision"],
                        pit_panel=record["research_specification"].get("pit_panel"),
                        experiment=run_path.parent.parent,
                        auxiliary_inputs=record.get("auxiliary_fred"),
                    )
                    directory = resolve_dataset(
                        self.settings,
                        ref["source_id"],
                        ref["dataset_id"],
                        ref["revision"],
                    )
                    path = directory / "values.parquet"
                    published = read_json(directory / "manifest.json")
                    if path.stat().st_size != published["files"][0]["bytes"]:
                        raise ValueError("共享原始值完整性损坏")
                    source_output = ref["output_key"]
                    shared_value = True
        if not path.is_file():
            raise FileNotFoundError(f"Run 未声明或缺少 {view} 分析: {run_id}")
        dataset = pads.dataset(path, format="parquet")
        schema_names = set(dataset.schema.names)
        filters: list[pads.Expression] = []

        def date_key(name):
            """旧工件可能用 UTC 日期或完整 ISO 收盘时刻表示同一日键。"""
            field = dataset.schema.field(name)
            expression = pads.field(name)
            if name == "date" and (
                pa.types.is_string(field.type) or pa.types.is_large_string(field.type)
            ):
                field = pa.field(name, pa.date32())
                expression = pc.utf8_slice_codeunits(expression, start=0, stop=10).cast(
                    pa.date32()
                )
            return field, expression

        if shared_value:
            shared_field, shared_date = date_key("date")
            config = read_yaml(run_path / "run.yaml")["resolved_config"]["data"]
            filters.extend(
                [
                    pads.field("instrument_id").isin(
                        pd.read_parquet(
                            run_path / "factors.parquet", columns=["instrument_id"]
                        )
                        .instrument_id.unique()
                        .tolist()
                    ),
                    shared_date
                    >= self._arrow_time_scalar(shared_field, config["start"]),
                    shared_date
                    < self._arrow_time_scalar(shared_field, config["end_exclusive"]),
                ]
            )
        for field, selected in [
            ("left_output_key", left_output_key),
            ("right_output_key", right_output_key),
        ]:
            if selected is not None:
                if view != "relations" or field not in schema_names:
                    raise ValueError("组件对筛选仅适用于关系明细")
                if selected not in summary.get(
                    "output_keys", summary.get("outputs", {})
                ):
                    raise ValueError(f"无效关系组件: {selected}")
                filters.append(pads.field(field) == selected)
        for field, selected in [
            ("output_key", source_output),
            ("stage", stage),
            ("instrument_id", instrument_id),
            ("label_key", label_key),
            ("segment", segment),
            ("method", method),
        ]:
            if selected is not None:
                if field not in schema_names:
                    raise ValueError(f"视图 {view} 缺少 {field} 维度，不能应用该筛选")
                if field == "stage" and selected not in {
                    "raw",
                    "processed",
                    "combined",
                }:
                    raise ValueError("阶段必须为 raw、processed 或 combined")
                if field == "segment" and selected not in {
                    "all",
                    "training",
                    "validation",
                    "final_observation",
                }:
                    raise ValueError("无效样本分段")
                filters.append(pads.field(field) == selected)
        # 事件路径按触发时刻回顾，筛选与累计曲线使用同一个时间键。
        date_column = (
            "event_at"
            if view == "events"
            else next(
                (name for name in ["decision_at", "date"] if name in schema_names), None
            )
        )
        if view == "events" and "label_mature_at" in schema_names:
            filters.append(pads.field("label_mature_at").is_valid())
        if date_column:
            date_field, date_expression = date_key(date_column)
        if date_column and start:
            filters.append(
                date_expression >= self._arrow_time_scalar(date_field, start)
            )
        if date_column and end:
            filters.append(date_expression < self._arrow_time_scalar(date_field, end))
        expression = filters[0] if filters else None
        for item in filters[1:]:
            expression &= item
        return dataset, expression, source_output

    def _factor_summary(
        self, definition: Any, progress: dict[str, Any] | None = None
    ) -> FactorSummary:
        """用一次聚合的实际进度构造因子目录。"""
        if progress is None:
            progress = self.registry.factor_progress().get(definition.factor_id, {})
        values = definition.model_dump(mode="json")
        values["source_metadata"] = {
            key: value
            for key, value in values["source_metadata"].items()
            if key in {"catalog", "language", "execution_backends"}
        }
        fields = FactorSummary.model_fields
        return FactorSummary(
            **{key: value for key, value in values.items() if key in fields},
            **{
                key: progress[key]
                for key in (
                    "research_count",
                    "completed_run_count",
                    "failed_run_count",
                    "latest_research_at",
                )
                if key in progress
            },
        )

    def _factor_research_references(
        self, factor_id: str
    ) -> list[FactorResearchReference]:
        """按 Experiment 聚合一个公式的局部实例与执行事实。"""
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self.registry.list_factor_instances(factor_id):
            grouped[str(row["experiment_id"])].append(row)
        result: list[FactorResearchReference] = []
        summaries = {
            item["experiment_id"]: item
            for item in self.registry.factor_experiment_summaries(factor_id)
        }
        for experiment_id, instances in grouped.items():
            item = summaries[experiment_id]
            result.append(
                FactorResearchReference(
                    experiment_id=experiment_id,
                    experiment_name=item["name"],
                    hypothesis=item["hypothesis"],
                    mode=item["mode"],
                    status=item["status"],
                    created_at=item["created_at"],
                    factor_keys=[str(row["factor_key"]) for row in instances],
                    parameters=[
                        {
                            "factor_key": row["factor_key"],
                            "parameters": row["parameters"],
                            "processing": row["processing"],
                        }
                        for row in instances
                    ],
                    completed_run_count=item["completed_run_count"],
                    failed_run_count=item["failed_run_count"],
                    latest_run_at=item["latest_run_at"],
                )
            )
        return result

    def _event_summary(self, scanner: pads.Scanner) -> dict[str, Any]:
        """按批聚合完整事件样本，汇总不受明细分页影响。"""
        event_ids: set[str] = set()
        trigger_grid: set[tuple[str, str]] = set()
        path_totals: dict[int, tuple[float, int]] = {}
        timeline: dict[str, set[str]] = {}
        observable_count = 0
        terminal_returns: dict[str, float] = {}
        overlap_policy = "—"
        for batch in scanner.to_batches():
            frame = batch.to_pandas()
            for row in frame.itertuples(index=False):
                event_id = str(row.event_id)
                event_ids.add(event_id)
                day = str(row.event_at)[:10]
                timeline.setdefault(day, set()).add(event_id)
                trigger_grid.add((str(row.instrument_id), str(row.event_at)))
                period = int(row.relative_period)
                if hasattr(row, "horizon") and period == int(row.horizon):
                    terminal_returns[event_id] = float(row.path_return)
                total, count = path_totals.get(period, (0.0, 0))
                path_totals[period] = (total + float(row.path_return), count + 1)
                observable_count = max(observable_count, int(row.observable_count))
                if overlap_policy == "—":
                    overlap_policy = str(row.overlap_policy)
        timeline_rows = []
        cumulative = 0
        for day, events in sorted(timeline.items()):
            cumulative += len(events)
            timeline_rows.append(
                {
                    "date": day,
                    "event_count": len(events),
                    "cumulative_event_count": cumulative,
                }
            )
        returns = pd.Series(list(terminal_returns.values()), dtype=float)
        complete_returns = len(returns) == len(event_ids) and not returns.empty
        return {
            "event_count": len(event_ids),
            "mean_forward_return": float(returns.mean()) if complete_returns else None,
            "median_forward_return": float(returns.median())
            if complete_returns
            else None,
            "positive_return_fraction": float(returns.gt(0).mean())
            if complete_returns
            else None,
            "timeline": timeline_rows,
            "trigger_grid_count": len(trigger_grid),
            "observable_count": observable_count,
            "overlap_policy": overlap_policy,
            "statistics_scope": (
                "按触发日归组，统计筛选范围内的冻结事件路径，不受明细分页影响"
            ),
            "path": [
                {
                    "relative_period": period,
                    "mean_path_return": total / count,
                    "sample_count": count,
                }
                for period, (total, count) in sorted(path_totals.items())
            ],
        }
