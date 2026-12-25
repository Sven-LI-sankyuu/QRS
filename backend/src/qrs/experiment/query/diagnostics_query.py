"""账户、风险、交易和工件诊断，只计算请求需要的视图。"""

from __future__ import annotations

from typing import Any

import pandas as pd
import pyarrow.dataset as pads

from qrs.config import Settings
from qrs.data.query.benchmarks import BenchmarkQuery
from qrs.experiment.artifacts.lifecycle import require_artifacts
from qrs.experiment.artifacts.tables import RunTableReader
from qrs.experiment.definition.index import Registry
from qrs.io import read_json, read_yaml


class DiagnosticsQuery(BenchmarkQuery, RunTableReader):
    """账户、风险、交易和工件诊断，只计算请求需要的视图。"""

    settings: Settings
    registry: Registry

    def run_activity(self, run_id: str, **filters):
        """从不可变运行工件读取窗口摘要与分页复盘。"""
        from qrs.experiment.query.activity import run_activity

        return run_activity(self, run_id, **filters)

    def run_review(self, run_id: str):
        """读取单资产同源行情和日内权益的实际能力。"""
        from qrs.experiment.query.market_review import run_review_source

        return run_review_source(self, run_id)[0]

    def run_candles(self, run_id: str, **filters):
        """按窗口读取原生或严格聚合的同源 K 线。"""
        from qrs.experiment.query.market_review import run_review_candles

        return run_review_candles(self, run_id, **filters)

    def run_intraday_equity(self, run_id: str, **filters):
        """读取真实日内权益，保持日终主绩效合同。"""
        from qrs.experiment.query.market_review import run_intraday_equity

        return run_intraday_equity(self, run_id, **filters)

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
        if (
            view in {"trades", "trade-performance"}
            and value.get("summary") is None
            and facts["engine"]["engine_id"] == "vnpy"
        ):
            require_artifacts(path, ["trades.parquet", "equity.parquet", "run.yaml"])
            daily = pd.read_parquet(path / "equity.parquet")
            if any(
                daily[column].abs().sum() > 0
                for column in ("financing_cost", "borrow_cost")
                if column in daily
            ):
                value = {
                    **value,
                    "capabilities": {
                        **value["capabilities"],
                        "trade_edge": {
                            "status": "unavailable",
                            "reason": "未记录各分片的融资费用，无法核验分片净收益",
                        },
                    },
                }
            else:
                from qrs.experiment.artifacts.bundle_facts import trade_view
                from qrs.experiment.backtest.engines.vnpy.to_bundle import (
                    paired_trade_rows,
                )

                config = read_yaml(path / "run.yaml")["resolved_config"]
                fills = pd.read_parquet(path / "trades.parquet")
                rows = paired_trade_rows(
                    fills,
                    {
                        "contract_size": config["execution"]["contract_size"],
                        "commission_rate": config["cost"]["commission_rate"],
                        "slippage_per_unit": config["cost"]["slippage"],
                    },
                    require_flat=False,
                )
                for row in rows:
                    row["exit_reason"] = "未记录"
                result = trade_view(
                    path, run_id, view, offset, limit, paired_rows=pd.DataFrame(rows)
                )
                result["summary"].update(
                    trade_count_basis="fifo_closed_slices",
                    fill_count=len(fills),
                    profitable_slice_count=sum(
                        float(row["net_pnl"]) > 0 for row in rows
                    ),
                )
                result["capabilities"] = {
                    "trade_edge": {
                        "status": "generated" if rows else "unavailable",
                        "reason": "按先进先出配对已闭合分片，余仓不参与统计"
                        if rows
                        else "当前回测没有已闭合分片，未平仓部分不计入分片胜率",
                    }
                }
                return result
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

    def run_benchmarks(self, run_id: str, benchmark_ids: tuple[str, ...] | None = None):
        """有公共基准声明的运行按已核验权益范围读取基准。"""
        facts = self._backtest_facts(run_id)
        rows = facts["equity"]
        if not facts["catalog_benchmarks"] or not rows:
            return []
        days = [str(row["date"])[:10] for row in rows]
        return self.benchmark_overlays(min(days), max(days), benchmark_ids)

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
