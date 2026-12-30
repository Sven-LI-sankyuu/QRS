"""从研究合同及运行工件建立因子引用、研究次数和发布目录。"""

from __future__ import annotations

import json
from typing import Any

from qrs.experiment.definition.contracts import ExperimentContract
from qrs.factor.definition.registry import list_factors
from qrs.io import (
    read_json,
    write_json,
)


class FactorIndex:
    """维护所属实验与已登记因子的可重建关系。"""

    def _factor_instance_rows(
        self, contract: ExperimentContract
    ) -> list[tuple[object, ...]]:
        """从纯研究冻结参数提取局部实例索引行。"""
        if contract.research_specifications:
            spec: dict[str, Any] = dict(contract.research_specifications[0])
            raw: list[dict[str, Any]] = [
                *spec.get("factors", []),
                *(
                    dict(
                        factor_key=x["output_key"],
                        factor_id=x["factor_id"],
                        parameters={"weights": x["weights"]},
                    )
                    for x in spec.get("combinations", [])
                    if x.get("factor_id")
                ),
            ]
        elif "factors" in contract.strategy_parameters:
            parameters: dict[str, Any] = dict(contract.strategy_parameters)
            raw = parameters.get("factors", [])
        else:
            raw = []
            directory = self.settings.experiments_root / contract.experiment_id
            for path in sorted(directory.glob("runs/*/factor_metrics.json")):
                definitions = read_json(path).get("definitions", {})
                if definitions:
                    raw = [
                        {
                            "factor_key": key,
                            "factor_id": value["definition"]["factor_id"],
                            "parameters": value["parameters"],
                            "processing": value.get("processing", {}),
                        }
                        for key, value in definitions.items()
                    ]
                    break
        if not isinstance(raw, list):
            raise ValueError("factor_evaluation.factors 必须是列表")
        rows: list[tuple[object, ...]] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, dict):
                raise ValueError("Factor 实例配置必须是对象")
            factor_key = str(item["factor_key"])
            if factor_key in seen:
                raise ValueError(f"Factor 实例键重复: {factor_key}")
            seen.add(factor_key)
            rows.append(
                (
                    contract.experiment_id,
                    factor_key,
                    str(item["factor_id"]),
                    json.dumps(
                        item.get("parameters", {}), ensure_ascii=False, sort_keys=True
                    ),
                    json.dumps(
                        item.get("processing", {}), ensure_ascii=False, sort_keys=True
                    ),
                )
            )
        return rows

    def _write_factor_indexes(self) -> None:
        """从当前定义和冻结实验事实重建只含引用的文件检索索引。"""
        with self._connect() as connection:
            rows = [
                dict(row)
                for row in connection.execute(
                    """
                SELECT factor_id, experiment_id, factor_key,
                       parameters_json, processing_json
                FROM factor_instances
                ORDER BY experiment_id, factor_key
                """
                ).fetchall()
            ]
        grouped: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            grouped.setdefault(str(row["factor_id"]), []).append(
                {
                    "experiment_id": row["experiment_id"],
                    "factor_key": row["factor_key"],
                    "parameters": json.loads(str(row["parameters_json"])),
                    "processing": json.loads(str(row["processing_json"])),
                }
            )
        definitions = list_factors(self.settings)
        active = {item.factor_id for item in definitions}
        for path in self.settings.factors_root.glob("*/*/index.json"):
            if read_json(path)["factor_id"] not in active:
                path.unlink()
                if not any(path.parent.iterdir()):
                    path.parent.rmdir()
        for definition in definitions:
            directory = (
                self.settings.factors_root
                / definition.primary_kind.value
                / definition.factor_id
            )
            write_json(
                directory / "index.json",
                {
                    "schema_version": "1.0",
                    "factor_id": definition.factor_id,
                    "primary_kind": definition.primary_kind.value,
                    "definition": definition.model_dump(mode="json"),
                    "research_references": grouped.get(definition.factor_id, []),
                },
            )

    def list_factor_instances(
        self, factor_id: str | None = None
    ) -> list[dict[str, Any]]:
        """返回公式与冻结实验局部实例之间的可重建关联。"""
        if factor_id is None:
            rows = self._rows(
                "SELECT * FROM factor_instances ORDER BY experiment_id, factor_key"
            )
        else:
            rows = self._rows(
                """
                SELECT * FROM factor_instances WHERE factor_id=?
                ORDER BY experiment_id, factor_key
                """,
                (factor_id,),
            )
        for row in rows:
            row["parameters"] = json.loads(row.pop("parameters_json"))
            row["processing"] = json.loads(row.pop("processing_json"))
        return rows

    def factor_experiment_summaries(self, factor_id: str) -> list[dict[str, Any]]:
        """一次 SQL 返回因子关联实验投影及实际执行进度。"""
        with self._connect() as connection:
            rows = connection.execute(
                """
                WITH progress AS (
                    SELECT experiment_id, SUM(status='completed') completed,
                        SUM(status IN ('failed','cancelled')) failed,
                        MAX(COALESCE(finished_at,created_at)) latest
                    FROM runs GROUP BY experiment_id
                )
                SELECT e.list_json,COALESCE(p.completed,0) completed,
                    COALESCE(p.failed,0) failed,p.latest
                FROM experiments e LEFT JOIN progress p USING(experiment_id)
                WHERE e.experiment_id IN (
                    SELECT experiment_id FROM factor_instances WHERE factor_id=?
                ) ORDER BY e.created_at DESC
            """,
                (factor_id,),
            ).fetchall()
        return [
            json.loads(row["list_json"])
            | {
                "completed_run_count": row["completed"],
                "failed_run_count": row["failed"],
                "latest_run_at": row["latest"],
            }
            for row in rows
        ]

    def factor_progress(self) -> dict[str, dict[str, Any]]:
        """先去重关联实验，再聚合每个公式的执行进度。"""
        with self._connect() as connection:
            rows = connection.execute("""
                WITH linked AS (
                    SELECT DISTINCT factor_id,experiment_id FROM factor_instances
                ), run_stats AS (
                    SELECT experiment_id,SUM(status='completed') completed,
                        SUM(status IN ('failed','cancelled')) failed,
                        MAX(COALESCE(finished_at,created_at)) latest
                    FROM runs WHERE experiment_id IN (
                        SELECT experiment_id FROM linked
                    ) GROUP BY experiment_id
                )
                SELECT l.factor_id,COUNT(*) research_count,
                    COALESCE(SUM(r.completed),0) completed_run_count,
                    COALESCE(SUM(r.failed),0) failed_run_count,
                    MAX(r.latest) latest_research_at
                FROM linked l LEFT JOIN run_stats r USING(experiment_id)
                GROUP BY l.factor_id
            """).fetchall()
        return {row["factor_id"]: dict(row) for row in rows}
