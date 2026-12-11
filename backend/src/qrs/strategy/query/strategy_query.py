"""策略定义、目录聚合与策略关联实验读取。"""

from __future__ import annotations

from typing import Any

from qrs.config import Settings
from qrs.experiment.definition.index import Registry
from qrs.experiment.query.models import ExperimentSummary
from qrs.strategy.definition.contracts import StrategyDefinition
from qrs.strategy.definition.registry import (
    StrategyNotFoundError,
    list_strategies,
    strategy_descriptor,
)
from qrs.strategy.query.models import StrategyDetail, StrategySummary


class StrategyQuery:
    """策略定义、目录聚合与策略关联实验读取。"""

    settings: Settings
    registry: Registry

    def strategies(self) -> list[dict[str, Any]]:
        """列出带研究进展的策略摘要。"""
        return [item.model_dump(mode="json") for item in self._strategy_summaries()]

    def _strategy_summaries(self) -> list[StrategySummary]:
        """读取一次 SQL 聚合，避免按实验反复查询 Run。"""
        progress = self.registry.strategy_progress()
        definitions = list_strategies(self.settings)
        missing = {key for key in progress if key is not None} - {
            item.strategy_id for item in definitions
        }
        definitions.extend(
            item[0] for item in self._historical_descriptors(missing).values()
        )
        return [
            self._strategy_summary(definition, progress.get(definition.strategy_id, {}))
            for definition in definitions
        ]

    def _historical_descriptors(self, identities: set[str]) -> dict:
        """一次查询定位已移除插件的最近冻结定义，仅读取元数据且不导入源码。"""
        from pathlib import Path

        from qrs.storage.plugin_snapshots import frozen_strategy_descriptor

        if not identities:
            return {}
        marks = ",".join("?" for _ in identities)
        rows = self.registry._rows(
            "SELECT strategy_id,path FROM (SELECT strategy_id,path,"
            "ROW_NUMBER() OVER (PARTITION BY strategy_id ORDER BY created_at DESC) n "
            f"FROM experiments WHERE strategy_id IN ({marks})) WHERE n=1",
            tuple(sorted(identities)),
        )
        result = {}
        for row in rows:
            descriptor = frozen_strategy_descriptor(
                self.settings, Path(row["path"]), row["strategy_id"]
            )
            if descriptor is not None:
                result[row["strategy_id"]] = (
                    StrategyDefinition.model_validate(descriptor[0]),
                    descriptor[1],
                )
        return result

    def strategy(
        self, strategy_id: str, allowed_deployments: set[str] | None = None
    ) -> dict[str, Any]:
        """读取策略定义、参数 Schema 和关联实验。"""
        try:
            definition, schema = strategy_descriptor(strategy_id, self.settings)
        except StrategyNotFoundError:
            historical = self._historical_descriptors({strategy_id})
            if strategy_id not in historical:
                raise
            definition, schema = historical[strategy_id]
        experiments = []
        offset = 0
        while True:
            page = self.registry.experiment_page(strategy_id=strategy_id, offset=offset)
            experiments.extend(
                ExperimentSummary.model_validate(row) for row in page["items"]
            )
            offset += len(page["items"])
            if offset >= page["total"]:
                break
        progress = self.registry.strategy_progress().get(strategy_id, {})
        summary = self._strategy_summary(definition, progress)
        from qrs.storage.workspace_sources import records

        row = records(self.settings, "qrs.strategy_plugins").get(strategy_id)
        return StrategyDetail(
            definition_version=row["snapshot"] if row else None,
            **summary.model_dump(),
            parameter_schema=schema,
            experiments=experiments,
            deployments=self.deployment_query.summaries(
                strategy_id=strategy_id, allowed=allowed_deployments
            ),
        ).model_dump(mode="json")

    def _strategy_summary(
        self, definition: Any, progress: dict[str, Any]
    ) -> StrategySummary:
        """将登记定义和聚合进度投影为策略目录，读时修正旧市场标签。"""
        values = definition.model_dump(mode="json")
        return StrategySummary(
            **values,
            experiment_count=progress.get("experiment_count", 0),
            completed_run_count=progress.get("completed_run_count", 0),
            failed_run_count=progress.get("failed_run_count", 0),
            last_experiment_at=progress.get("last_experiment_at"),
        )
