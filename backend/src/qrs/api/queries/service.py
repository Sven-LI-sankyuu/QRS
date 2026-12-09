"""从事实工件构造 CLI 与 FastAPI 共用的只读查询模型。

查询层把 Strategy、Experiment、参数方案与底层 Run 聚合为面向研究者的视图，
同时保留执行审计入口，并统一移除服务器绝对路径。
"""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from qrs.data.query.data_catalog import DataCatalog
    from qrs.deployment.query.deployments import DeploymentQuery

from qrs.data.sources.registry import list_data_sources
from qrs.data.universe import list_universes
from qrs.experiment.query.comparison_query import ComparisonQuery
from qrs.experiment.query.experiment_query import ExperimentQuery
from qrs.strategy.query.strategy_query import StrategyQuery

from .overview_query import OverviewQuery


class QueryService(
    OverviewQuery,
    StrategyQuery,
    ExperimentQuery,
    ComparisonQuery,
):
    """组合五项查询职责，CLI 与 API 共用同一读取入口。"""

    @cached_property
    def deployment_query(self) -> DeploymentQuery:
        """部署查询首次使用时才装配账户和观察读取器。"""
        from qrs.deployment.query.deployments import DeploymentQuery

        return DeploymentQuery(self.settings, self.benchmark_overlays)

    def sources(self) -> list[dict[str, Any]]:
        """列出已注册的数据源能力。"""
        return [item.model_dump(mode="json") for item in list_data_sources()]

    def datasets(self, *, all_versions: bool = False) -> list[dict[str, Any]]:
        """列出不含服务器路径、带覆盖与用途条件的数据版本。"""
        return self.registry.dataset_summaries(all_versions=all_versions)

    @cached_property
    def _data_catalog(self) -> DataCatalog:
        """在数据页首次使用时初始化只读版本目录。"""
        from qrs.data.query.data_catalog import DataCatalog

        return DataCatalog()

    def dataset_detail(
        self, source: str, dataset: str, revision: str
    ) -> dict[str, Any]:
        """打开抽屉时才读取完整主体和审计条件。"""
        from qrs.data.query.data_catalog import dataset_detail

        return dataset_detail(self.registry.dataset_record(source, dataset, revision))

    def data_ingestions(self) -> list[dict[str, Any]]:
        """只读查看获取尝试和同请求的正式后续版本。"""
        from qrs.data.query.data_catalog import ingestion_summaries

        return ingestion_summaries(self.settings, self.registry.list_datasets())

    def dataset_sample(
        self, source: str, dataset: str, revision: str
    ) -> dict[str, Any]:
        """从精确登记身份选择样本，禁止客户端指定服务器文件路径。"""
        from qrs.data.query.data_catalog import dataset_sample

        for row in self.registry.list_datasets():
            if (row["source_id"], row["dataset_id"], row["revision"]) == (
                source,
                dataset,
                revision,
            ):
                return dataset_sample(row)
        raise KeyError("数据版本未登记")

    def universes(self) -> list[dict[str, Any]]:
        """列出不含服务器路径的 Universe 工件。"""
        return [self._without_paths(item) for item in list_universes(self.settings)]
