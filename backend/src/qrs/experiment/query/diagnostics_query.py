"""账户、风险、交易和工件诊断，只计算请求需要的视图。"""

from __future__ import annotations

from typing import Any

import pyarrow.dataset as pads

from qrs.config import Settings
from qrs.data.query.benchmarks import BenchmarkQuery
from qrs.experiment.artifacts.lifecycle import require_artifacts
from qrs.experiment.artifacts.tables import RunTableReader
from qrs.experiment.definition.index import Registry
from qrs.io import read_json


class DiagnosticsQuery(BenchmarkQuery, RunTableReader):
    """账户、风险、交易和工件诊断，只计算请求需要的视图。"""

    settings: Settings
    registry: Registry

    def _backtest_facts(self, run_id):
        """按索引打开该次运行的规范事实，核查身份和版本。"""
        path = self.registry.get_run_path(run_id)
        require_artifacts(path, ["backtest-facts.json"])
        facts = read_json(path / "backtest-facts.json")
        if facts["run_id"] != run_id or facts["schema_version"] != "1":
            raise ValueError("回测事实的运行身份或版本不符")
        return facts

    def run_equity(self, run_id: str, limit: int = 5000):
        """按冻结顺序返回核实过的权益点。"""
        return self._backtest_facts(run_id)["equity"][:limit]

    def run_diagnostics(
        self, run_id: str, view: str, *, offset: int = 0, limit: int = 500
    ):
        """读取所有引擎共用的账户、风险及成交诊断，保留真实缺项。"""
        facts = self._backtest_facts(run_id)
        if view == "account":
            if facts["account"] is None:
                raise FileNotFoundError("运行没有冻结日终权益")
            return facts["account"]
        if view not in {"trades", "trade-performance", "risk"}:
            raise ValueError("不支持的诊断视图")
        path = self.registry.get_run_path(run_id)
        require_artifacts(path, ["backtest-details.json"])
        value = read_json(path / "backtest-details.json")[view]
        if view == "trades":
            require_artifacts(path, ["closed-trades.parquet"])
            value = {
                **value,
                "items": self._arrow_page(
                    pads.dataset(path / "closed-trades.parquet").scanner(),
                    offset,
                    limit,
                ),
            }
        return value

    def run_benchmarks(self, run_id: str):
        """有公共基准声明的运行按已核验权益范围读取基准。"""
        facts = self._backtest_facts(run_id)
        rows = facts["equity"]
        if not facts["catalog_benchmarks"] or not rows:
            return []
        days = [str(row["date"])[:10] for row in rows]
        return self.benchmark_overlays(min(days), max(days))

    def run_logs(self, run_id: str, limit: int = 100_000) -> dict[str, Any]:
        """按需读取有界执行日志，失败审计保留异常和调用阶段。"""
        run_path = self.registry.get_run_path(run_id)
        require_artifacts(run_path, ["logs.txt"])
        path = run_path / "logs.txt"
        with path.open(encoding="utf-8") as handle:
            content = handle.read(limit + 1)
        return {
            "run_id": run_id,
            "text": content[:limit],
            "truncated": len(content) > limit,
        }

    def run_weights(
        self, run_id: str, limit: int = 50_000, offset: int = 0
    ) -> list[dict[str, Any]]:
        """分页读取目标权重，支持全量快照和稀疏变化事件。"""
        if not 1 <= limit <= 50_000 or offset < 0:
            raise ValueError("limit 必须位于 1 到 50000，offset 必须非负")
        run_path = self.registry.get_run_path(run_id)
        from qrs.experiment.artifacts.lifecycle import artifact_state, core_available

        if not core_available(artifact_state(run_path)):
            raise FileNotFoundError(f"Run 结果处于冷态或恢复中: {run_id}")
        path = run_path / "weights.parquet"
        require_artifacts(run_path, ["weights.parquet"])
        if not path.is_file():
            raise FileNotFoundError(f"Run 没有 weights.parquet 工件: {run_id}")
        return self._arrow_page(pads.dataset(path).scanner(), offset, limit)

    def run_optimizer_diagnostics(
        self, run_id: str, limit: int = 50_000
    ) -> list[dict[str, Any]]:
        """读取组合优化在每次调仓时保存的求解诊断。"""
        return self._run_table(run_id, "optimizer_diagnostics.parquet", limit)
