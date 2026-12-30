"""编排 Experiment 的 Runs，并以追加方式提交成功或失败工件。

每个 Run 先登记执行意图，再加载精确 Dataset、调用 VN.py、核对关键结果并原子发布；
失败 Run 同样保留最终配置、异常和日志，但不会生成代表完整成功的 manifest。
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import traceback
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
from threadpoolctl import threadpool_limits

from qrs.analytics import analyze_performance
from qrs.config import Settings
from qrs.contracts import RunMode
from qrs.data.assets.contracts import DatasetRef
from qrs.data.assets.store import benchmark_reference, load_dataset_frames
from qrs.data.research.mixed import mixed_input_batch
from qrs.experiment.artifacts.lifecycle import CORE_FILES
from qrs.experiment.backtest.contracts import BudgetError
from qrs.experiment.definition.contracts import ResolvedRunConfig, RunRecord, RunStatus
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import expand_run_configs, load_contract
from qrs.experiment.research.workflow import (
    ResearchSampleError,
    StrategyFactorArtifacts,
    strategy_factor_artifacts,
)
from qrs.factor.evaluation.metric import ResearchMetric
from qrs.io import (
    detect_code_revision,
    file_lock,
    read_yaml,
    sha256_file,
    write_json,
    write_yaml,
)
from qrs.strategy.definition.registry import get_strategy

if TYPE_CHECKING:
    from qrs.experiment.backtest.contracts import BacktestResult


FACTOR_ARTIFACT_SORT_COLUMNS: dict[str, tuple[str, ...]] = {
    "factors.parquet": (
        "decision_at",
        "date",
        "output_key",
        "stage",
        "instrument_id",
    ),
    "factor_periods.parquet": ("decision_at", "date", "output_key", "horizon"),
    "factor_quantiles.parquet": (
        "decision_at",
        "date",
        "output_key",
        "horizon",
        "quantile",
    ),
    "factor_relations.parquet": (
        "decision_at",
        "stage",
        "left_output_key",
        "right_output_key",
    ),
    "factor_combination.parquet": (
        "decision_at",
        "date",
        "output_key",
        "instrument_id",
        "component_key",
    ),
    "factor_events.parquet": (
        "event_at",
        "output_key",
        "instrument_id",
        "event_id",
        "relative_period",
    ),
}


def _run_id() -> str:
    """生成永久且不可复用的 Run ID。"""
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    return f"run-{timestamp}-{secrets.token_hex(3)}"


def _json_value(value: object) -> object:
    """把 Numpy、日期等结果转换为标准 JSON 值。"""
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"无法写入 JSON 的类型: {type(value).__name__}")


def _normalized_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    """规范化 VN.py 指标并补充公共口径说明。"""
    serialized = json.loads(
        json.dumps(metrics, ensure_ascii=False, default=_json_value, allow_nan=False)
    )
    return {
        "schema_version": "1.1",
        "engine": "vnpy_portfoliostrategy",
        "annualization_days": 240,
        "return_unit": "percent",
        "signal_time": "daily_bar_close",
        "order_time": "after_signal_close",
        "fill_time": "next_bar_open_if_limit_crosses",
        "order_type": "vnpy_backtest_limit_order",
        **serialized,
    }


def _write_table(path: Path, frame: pd.DataFrame) -> int:
    """按声明的查询键稳定排序，以 Parquet 保存标准表格并返回行数。"""
    sort_columns = [
        column
        for column in FACTOR_ARTIFACT_SORT_COLUMNS.get(path.name, ())
        if column in frame.columns
    ]
    if sort_columns:
        frame = frame.sort_values(sort_columns, kind="stable").reset_index(drop=True)
    frame.to_parquet(path, index=False, compression="zstd")
    return len(frame)


def _write_factor_artifacts(
    directory: Path, factor: StrategyFactorArtifacts, *, materialize: bool = True
) -> dict[str, int | None]:
    """校验并写入通用因子研究的必需与声明可选工件。"""

    def publish_table(path: Path, frame: pd.DataFrame) -> int:
        """两种档位共享表结构与行数，compact 保持无重表写入。"""
        return _write_table(path, frame) if materialize else len(frame)

    modern = factor.metrics.get("schema_version") == "3.0"
    if modern:
        results = [
            ResearchMetric.model_validate(item) for item in factor.metrics["results"]
        ]
        if not results or not any(item.method == "numeric_quality" for item in results):
            raise RuntimeError("新研究必须交付真实的数值质量结果")
    shared = {
        item["factor_key"]
        for item in factor.value_references
        if item["reference"]["stage"] == "raw"
    }
    values = factor.values.loc[
        ~(factor.values["output_key"].isin(shared) & factor.values["stage"].eq("raw"))
    ]
    observations = factor.observations.loc[
        ~factor.observations["output_key"].isin(shared)
    ]
    required_frames = {"factors.parquet": values}
    if not observations.empty or not factor.value_references:
        required_frames["factor_observations.parquet"] = observations
    if not modern or any(
        item["kind"] in {"cross_sectional", "static_comparison"}
        for item in factor.metrics["evaluation"]["analyses"]
    ):
        required_frames["factor_periods.parquet"] = factor.periods
    for name, frame in required_frames.items():
        if frame.empty:
            raise RuntimeError(f"因子研究必需工件为空: {name}")
    if (
        not modern
        and factor.quantiles.empty
        and "events" not in factor.required_outputs
    ):
        raise RuntimeError("因子研究没有生成可解释的分组工件")
    rows: dict[str, int | None] = {
        name: publish_table(directory / name, frame)
        for name, frame in required_frames.items()
    }
    if not factor.quantiles.empty:
        rows["factor_quantiles.parquet"] = publish_table(
            directory / "factor_quantiles.parquet", factor.quantiles
        )
    elif modern and any(
        item["kind"] == "cross_sectional" and item["quantiles"] is not None
        for item in factor.metrics["evaluation"]["analyses"]
    ):
        columns = {
            name: pd.Series(dtype="string")
            for name in [
                "date",
                "output_key",
                "stage",
                "label_key",
                "segment",
                "method",
            ]
        }
        columns.update(
            {
                name: pd.Series(dtype="int64")
                for name in ["horizon", "quantile", "asset_count"]
            }
        )
        columns["mean_return"] = pd.Series(dtype="float64")
        rows["factor_quantiles.parquet"] = publish_table(
            directory / "factor_quantiles.parquet", pd.DataFrame(columns)
        )
    if materialize:
        write_json(
            directory / "factor_metrics.json",
            {**factor.metadata, **factor.metrics},
        )
    rows["factor_metrics.json"] = None
    if factor.value_references:
        if materialize:
            write_json(
                directory / "factor_value_refs.json",
                {"schema_version": "1.0", "references": factor.value_references},
            )
        rows["factor_value_refs.json"] = None
    optional = {
        "relations": ("factor_relations.parquet", factor.relations),
        "combinations": ("factor_combination.parquet", factor.combinations),
        "events": ("factor_events.parquet", factor.events),
    }
    for capability, (name, frame) in optional.items():
        if (
            modern
            and capability == "events"
            and capability in factor.required_outputs
            and frame.empty
        ):
            if any(
                item.method == "event_path"
                and item.metric == "event_count"
                and item.value is not None
                and item.value > 0
                for item in results
            ):
                raise RuntimeError("已声明有成熟事件但没有生成路径事实")
            rows[name] = publish_table(directory / name, frame)
            continue
        if capability in factor.required_outputs and frame.empty:
            raise RuntimeError(f"研究声明 {capability}，但对应工件为空")
        if not frame.empty:
            rows[name] = publish_table(directory / name, frame)
    return rows


def _manifest(
    directory: Path,
    run_id: str,
    names: list[str],
    rows: dict[str, int | None],
    *,
    mode: RunMode,
) -> dict[str, Any]:
    """生成并复核一份按运行模式标识的不可变工件清单。"""
    files: list[dict[str, object]] = []
    for name in names:
        path = directory / name
        files.append(
            {
                "path": name,
                "bytes": path.stat().st_size,
                "rows": rows.get(name),
                "sha256": sha256_file(path),
            }
        )
    manifest = {
        "schema_version": "2.0" if mode is RunMode.RESEARCH else "1.0",
        "run_id": run_id,
        "mode": mode.value,
        "files": files,
    }
    write_json(directory / "manifest.json", manifest)
    for entry in files:
        if sha256_file(directory / str(entry["path"])) != entry["sha256"]:
            raise RuntimeError(f"工件写入后哈希核对失败: {entry['path']}")
    return manifest


def _trade_diagnostic(
    result: BacktestResult, strategy_id: str | None
) -> dict[str, Any] | None:
    """只用原生订单和已评估的双均线目标解释零成交。"""
    if not result.trades.empty:
        return None
    reason = "unknown"
    if not result.orders.empty:
        reason = "orders_unfilled"
    elif (
        strategy_id == "dual_moving_average"
        and not result.weights.empty
        and result.weights["target_weight"].eq(0).all()
    ):
        reason = "no_signal"
    return {"reason": reason, "order_count": len(result.orders)}


class ExperimentFailure(RuntimeError):
    """向命令行交付保留在失败运行中的结构化诊断。"""

    def __init__(self, failures: list[RunRecord]) -> None:
        """保留每次失败的运行身份和阶段。"""
        self.failures = failures
        super().__init__(
            "部分参数方案执行失败；已保留全部执行事实："
            + "; ".join(f"{record.run_id}: {record.error}" for record in failures)
        )


def _write_success_artifacts(
    directory: Path,
    record: RunRecord,
    result: BacktestResult,
    benchmark: pd.DataFrame,
    factor: StrategyFactorArtifacts | None,
    *,
    artifact_profile: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """写入成功结果、核对财务关系并生成带哈希的 manifest。"""
    metrics = _normalized_metrics(result.metrics)
    expected_balance = metrics["capital"] + metrics["total_net_pnl"]
    if not np.isclose(metrics["end_balance"], expected_balance, rtol=0, atol=1e-6):
        raise RuntimeError("结束资金与初始资金加总盈亏无法核对")
    if int(metrics["total_trade_count"]) != len(result.trades):
        raise RuntimeError("指标中的成交数与 trades 工件不一致")
    compact = (artifact_profile or record.artifact_profile) == "compact"
    frames = {
        "equity.parquet": result.equity,
        "trades.parquet": result.trades,
        "orders.parquet": result.orders,
        "positions.parquet": result.positions,
        "signals.parquet": result.signals,
        "weights.parquet": result.weights,
        "strategy_targets.parquet": result.strategy_targets,
    }
    if not result.optimizer_diagnostics.empty:
        frames["optimizer_diagnostics.parquet"] = result.optimizer_diagnostics
    if not benchmark.empty:
        frames["benchmark.parquet"] = benchmark
    factor_rows = (
        _write_factor_artifacts(directory, factor, materialize=not compact)
        if factor is not None
        else {}
    )
    reserved = (
        set(frames)
        | set(factor_rows)
        | {
            "run.yaml",
            "metrics.json",
            "logs.txt",
            "manifest.json",
            "artifact_state.json",
            "closed-trades.parquet",
        }
    )
    for name, frame in sorted(result.extra_artifacts.items()):
        if not name.endswith(".parquet") or Path(name).name != name:
            raise ValueError(f"扩展回测工件名称非法: {name}")
        if name in reserved:
            raise ValueError(f"扩展回测工件与公共工件重名: {name}")
        frames[name] = frame
    from qrs.strategy.indicator_overlays import freeze_indicators

    freeze_indicators(frames, record)
    rows: dict[str, int | None] = {
        name: _write_table(directory / name, frame)
        for name, frame in frames.items()
        if not compact or name in CORE_FILES
    }
    if not compact:
        rows.update(factor_rows)
    write_json(directory / "metrics.json", metrics)
    if not compact:
        (directory / "logs.txt").write_text(
            "\n".join(result.logs) + "\n", encoding="utf-8"
        )
    write_yaml(directory / "run.yaml", record.model_dump(mode="json"))

    names = ["run.yaml", "metrics.json", *sorted(rows)]
    if not compact:
        names.append("logs.txt")
    from qrs.experiment.artifacts.result_facts import write_portfolio_facts

    names.extend(
        write_portfolio_facts(
            directory, record, metrics, result, compact, settings=settings
        )
    )
    _, implementation, _ = get_strategy(record.resolved_config.strategy_id)
    if (
        getattr(implementation, "requires_canonical_bundle", False)
        and record.resolved_config.strategy_parameters.get("exit_date")
        or record.resolved_config.strategy_id == "binance_spot_rank"
    ):
        if compact:
            raise ValueError("本策略的独立标准包验账要求 full 工件")
        from qrs.experiment.backtest.engines.vnpy.to_bundle import publish_run_bundle

        names.extend(publish_run_bundle(directory, record, result))
    _manifest(directory, record.run_id, names, rows, mode=RunMode.BACKTEST)
    if compact:
        deferred = (
            set(frames)
            | set(factor_rows)
            | {"logs.txt", "closed-trades.parquet", "backtest-details.json"}
        ) - CORE_FILES
        write_json(
            directory / "artifact_state.json",
            {
                "schema_version": "1.0",
                "state": "warm",
                "profile": "compact",
                "readable_core": True,
                "deferred_artifacts": sorted(deferred),
            },
        )
    return metrics


def _write_research_artifacts(
    directory: Path,
    record: RunRecord,
    factor: StrategyFactorArtifacts,
    logs: list[str],
    auxiliary: pd.DataFrame | None = None,
    auxiliary_states: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """提交纯研究结果，并确保没有交易或账户占位工件。"""
    rows = _write_factor_artifacts(directory, factor)
    if auxiliary is not None:
        rows["fred_observations.parquet"] = _write_table(
            directory / "fred_observations.parquet", auxiliary
        )
    if auxiliary_states is not None:
        rows["fred_states.parquet"] = _write_table(
            directory / "fred_states.parquet", auxiliary_states
        )
    metrics = {
        "schema_version": factor.metrics.get("schema_version", "2.0"),
        "mode": "research",
        "research_outputs": factor.metrics["outputs"],
    }
    write_json(directory / "metrics.json", metrics)
    rows["metrics.json"] = None
    (directory / "logs.txt").write_text("\n".join(logs) + "\n", encoding="utf-8")
    rows["logs.txt"] = None
    write_yaml(directory / "run.yaml", record.model_dump(mode="json"))
    rows["run.yaml"] = None
    names = [
        "run.yaml",
        "metrics.json",
        *sorted(
            name
            for name in rows
            if name not in {"run.yaml", "metrics.json", "logs.txt"}
        ),
        "logs.txt",
    ]
    _manifest(directory, record.run_id, names, rows, mode=RunMode.RESEARCH)
    return metrics


def _commit_failure(
    temporary: Path, final: Path, record: RunRecord, log_lines: list[str]
) -> None:
    """提交失败事实，同时确保不存在成功 manifest。"""
    write_yaml(temporary / "run.yaml", record.model_dump(mode="json"))
    (temporary / "logs.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    manifest = temporary / "manifest.json"
    manifest.unlink(missing_ok=True)
    (temporary / "metrics.json").unlink(missing_ok=True)
    temporary.rename(final)


def _calculate_run_artifacts(
    settings: Settings, config: ResolvedRunConfig
) -> tuple[BacktestResult, pd.DataFrame, StrategyFactorArtifacts | None]:
    """按完整配置计算 VN.py、绩效、基准和因子工件。"""
    definition, implementation, _ = get_strategy(config.strategy_id)
    benchmark_frame: pd.DataFrame | None = None
    factor: StrategyFactorArtifacts | None = None
    if config.engine not in {None, "vnpy"}:
        from qrs.experiment.backtest.contracts import BacktestResult
        from qrs.plugins import plugin_entries

        result = plugin_entries("qrs.backtest_engines")[config.engine].load()(
            settings, config
        )
        if not isinstance(result, BacktestResult):
            raise TypeError("工作区引擎须返回标准 BacktestResult")
    elif hasattr(implementation, "run_sparse_backtest"):
        if config.execution is None:
            raise ValueError("稀疏回测需要冻结执行配置")
        config.execution.require_strategy_units(implementation)
        result = implementation.run_sparse_backtest(settings, config)
    else:
        if not isinstance(config.data, DatasetRef):
            raise TypeError("vnpy 引擎要求日线 DatasetRef")
        frames = load_dataset_frames(settings, config.data)
        missing_availability = [
            symbol
            for symbol in config.data.symbols
            if "available_at" not in frames[symbol]
        ]
        if missing_availability:
            raise ValueError(
                f"冻结政策 {config.data.availability_policy} 未提供日线数据可用时刻: "
                f"{missing_availability}。未实测发布时间的数据须另建收盘假设实验"
            )
        from qrs.experiment.backtest.engines.vnpy import run_portfolio_backtest

        factor = strategy_factor_artifacts(
            config.strategy_id,
            config.strategy_parameters,
            {symbol: frames[symbol] for symbol in config.data.symbols},
            config.evaluation,
            data_ref=config.data,
            settings=settings,
        )
        result = run_portfolio_backtest(config, frames, factor_inputs=factor)
        if benchmark := benchmark_reference(config.data):
            benchmark_frame = load_dataset_frames(settings, benchmark)[
                benchmark.symbols[0]
            ]
    performance = analyze_performance(
        result.metrics,
        result.equity,
        result.trades,
        benchmark_frame,
        config.evaluation,
        annualization_days=(
            config.performance.periods_per_year
            if config.performance is not None
            and config.performance.periods_per_year is not None
            else 240
        ),
        annual_risk_free_rate=(
            config.performance.annual_risk_free_rate
            if config.performance is not None
            else 0.0
        ),
    )
    result.metrics = performance.metrics
    return result, performance.benchmark, factor


def _calculate_research_artifacts(
    settings: Settings, config: ResolvedRunConfig
) -> StrategyFactorArtifacts:
    """读取冻结数据并执行 Strategy 声明的纯研究能力。"""
    if not isinstance(config.data, DatasetRef):
        raise TypeError("纯研究模式当前要求日线 DatasetRef")
    frames = (
        {} if config.strategy_id is None else load_dataset_frames(settings, config.data)
    )
    if config.strategy_id is None:
        from qrs.experiment.research.workflow import run_factor_research

        if config.research_specification is None:
            raise ValueError("因子实验缺少冻结规格")
        factor = run_factor_research(
            config.research_specification,
            frames,
            config.evaluation,
            config.data,
            settings,
            auxiliary_inputs=config.auxiliary_fred.model_dump(mode="json")
            if config.auxiliary_fred
            else None,
        )
    else:
        factor = strategy_factor_artifacts(
            config.strategy_id,
            config.strategy_parameters,
            {symbol: frames[symbol] for symbol in config.data.symbols}
            if frames
            else {},
            config.evaluation,
            data_ref=config.data,
            settings=settings,
        )
    if factor is None:
        raise RuntimeError(f"Strategy {config.strategy_id} 未声明纯研究输出")
    factor.metadata["code_revision"] = config.code_revision
    specification = config.research_specification
    if specification is not None:
        factor.metadata["output_specification"] = specification
        declared = specification.get("output_keys", [])
        if not isinstance(declared, list) or not all(
            isinstance(item, str) for item in declared
        ):
            raise RuntimeError("冻结的研究输出键列表损坏")
        actual = set(factor.values["output_key"].unique())
        if set(declared) != actual:
            raise RuntimeError("策略实际数值输出与冻结的 output_keys 不一致")
        if "outputs" in specification and isinstance(specification["outputs"], list):
            from qrs.factor.definition.specifications import (
                StrategyResearchSpecification,
            )

            parsed_specification = StrategyResearchSpecification.model_validate(
                specification
            )
            declared_stages = {
                (item.output_key, stage)
                for item in parsed_specification.outputs
                for stage in item.stages
            }
            actual_stages = set(
                factor.values[["output_key", "stage"]].itertuples(
                    index=False, name=None
                )
            )
            if declared_stages != actual_stages:
                raise RuntimeError("策略实际阶段与冻结的输出声明不一致")
        if factor.metrics.get("evaluation") != specification.get("evaluation"):
            raise RuntimeError("策略实际评价规格与冻结合同不一致")
    return factor


def _memory_headroom():
    """读取当前宿主与可见控制组中较小的可用字节数，不把文件缓存计作独占内存。"""
    info = Path("/proc/meminfo")
    if info.exists():
        available = next(
            int(line.split()[1]) * 1024
            for line in info.read_text().splitlines()
            if line.startswith("MemAvailable:")
        )
    else:
        available = os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    for root, limit, usage, inactive in (
        (Path("/sys/fs/cgroup"), "memory.max", "memory.current", "inactive_file"),
        (
            Path("/sys/fs/cgroup/memory"),
            "memory.limit_in_bytes",
            "memory.usage_in_bytes",
            "total_inactive_file",
        ),
    ):
        if not (root / limit).exists():
            continue
        ceiling = (root / limit).read_text().strip()
        if ceiling != "max":
            used = int((root / usage).read_text())
            stats = dict(
                line.split() for line in (root / "memory.stat").read_text().splitlines()
            )
            available = min(
                available, int(ceiling) - used + int(stats.get(inactive, 0))
            )
    return max(0, available)


@contextmanager
def _research_slot(settings):
    """同一存储根只允许一个实验计算进程。拒绝时尚未登记 Run。"""
    with ExitStack() as stack:
        try:
            stack.enter_context(
                file_lock(settings.registry_path.parent / "research.lock")
            )
        except BlockingIOError as exc:
            raise RuntimeError("同一存储根已有研究运行，请待其完成后重试") from exc
        required = int(os.environ.get("QRS_RESEARCH_MIN_FREE_MIB", "256"))
        if required < 1:
            raise ValueError("QRS_RESEARCH_MIN_FREE_MIB 必须为正整数")
        free = _memory_headroom() >> 20
        if free < required:
            raise MemoryError(
                f"研究启动要求至少 {required} MiB 可用内存，当前仅 {free} MiB"
            )
        with threadpool_limits(limits=1):
            yield


def execute_experiment(
    settings: Settings,
    registry: Registry,
    experiment_id: str,
    *,
    artifact_profile: str = "full",
) -> list[RunRecord]:
    """持有执行凭据，防止索引重建误将仍在计算的 Run 判为中断。"""
    from qrs.experiment.runs.frozen_plugins import execute_frozen_plugins

    frozen = execute_frozen_plugins(
        settings, registry.get_experiment_path(experiment_id), artifact_profile
    )
    if frozen is not None:
        return [
            RunRecord.model_validate(
                read_yaml(registry.get_run_path(identity) / "run.yaml")
            )
            for identity in frozen
        ]
    with _research_slot(settings), file_lock(registry.run_lock_path, shared=True):
        return _execute_experiment(settings, registry, experiment_id, artifact_profile)


def _execute_experiment(
    settings: Settings, registry: Registry, experiment_id: str, artifact_profile: str
) -> list[RunRecord]:
    """顺序执行实验的全部参数组合，并返回已提交的 Run 事实。"""
    experiment_path = registry.get_experiment_path(experiment_id)
    contract = load_contract(experiment_path)
    if artifact_profile not in {"full", "compact"}:
        raise ValueError("artifact_profile 必须为 full 或 compact")
    if artifact_profile == "compact" and contract.mode is not RunMode.BACKTEST:
        raise ValueError("compact 仅适用于确定性回测；因子研究须保留全部工件")
    current_revision = detect_code_revision(
        settings.backend_root, workspace=settings.workspace_root is not None
    )
    if current_revision != contract.code_revision:
        raise RuntimeError(
            "当前代码与冻结 Experiment 的 code_revision 不一致；请恢复代码或注册新实验"
        )
    from qrs.storage.plugin_snapshots import frozen_plugin_environment

    plugin_environment = frozen_plugin_environment(settings, experiment_path)
    if plugin_environment:
        if (
            os.environ.get("QRS_FROZEN_PLUGIN_SNAPSHOT")
            != plugin_environment["QRS_FROZEN_PLUGIN_SNAPSHOT"]
        ):
            raise RuntimeError(
                "外部插件实验须在对应冻结插件环境执行；"
                "使用 qrs experiment run 的隔离入口"
            )

    configs = expand_run_configs(contract)
    with mixed_input_batch() if len(configs) > 1 else nullcontext():
        return _run_configs(
            settings, registry, experiment_path, artifact_profile, configs
        )


def _run_configs(settings, registry, experiment_path, artifact_profile, configs):
    """每组参数独立登记与发布。已完成的运行不因同批后续失败而回滚。"""
    completed: list[RunRecord] = []
    failures: list[RunRecord] = []
    for config in configs:
        run_id = _run_id()
        runs_root = experiment_path / "runs"
        temporary = runs_root / f".{run_id}.tmp"
        final = runs_root / run_id
        temporary.mkdir()
        record = RunRecord.pending(run_id, config)
        record.artifact_profile = "compact" if artifact_profile == "compact" else "full"
        record.status = RunStatus.RUNNING
        record.started_at = datetime.now(UTC)
        write_yaml(temporary / "run.yaml", record.model_dump(mode="json"))
        registry.register_run(record, temporary)
        log_lines: list[str] = []
        factor: StrategyFactorArtifacts | None = None
        phase = "calculation"
        try:
            if config.mode is RunMode.RESEARCH:
                auxiliary = None
                auxiliary_states = None
                if config.auxiliary_fred is not None:
                    from qrs.data.sources.us.fred.fred import consume_reference

                    auxiliary = consume_reference(settings, config.auxiliary_fred)
                    if config.auxiliary_fred.state_policy is not None:
                        from qrs.data.research.fred_state import consume_states

                        auxiliary_states = consume_states(
                            settings, config.auxiliary_fred
                        )
                factor = _calculate_research_artifacts(settings, config)
                log_lines.append("纯研究模式完成，未实例化 VN.py 或生成订单")
            else:
                result, benchmark, factor = _calculate_run_artifacts(settings, config)
                record.trade_diagnostic = _trade_diagnostic(result, record.strategy_id)
                log_lines.extend(result.logs)
            record.status = RunStatus.COMPLETED
            record.finished_at = datetime.now(UTC)
            phase = "artifact_validation"
            if config.mode is RunMode.RESEARCH:
                if factor is None:
                    raise RuntimeError("纯研究没有生成 Factor 工件")
                metrics = _write_research_artifacts(
                    temporary, record, factor, log_lines, auxiliary, auxiliary_states
                )
            else:
                metrics = _write_success_artifacts(
                    temporary, record, result, benchmark, factor, settings=settings
                )
            temporary.rename(final)
            registry.finish_run(record, final, metrics)
            completed.append(record)
        except Exception as exc:
            record.status = RunStatus.FAILED
            record.finished_at = datetime.now(UTC)
            record.error = f"{type(exc).__name__}: {exc}"
            record.failure_stage = phase
            if isinstance(exc, BudgetError):
                record.trade_diagnostic = exc.diagnostic
            if isinstance(exc, ResearchSampleError):
                record.failure_stage = "evaluation_samples"
                try:
                    _write_factor_artifacts(temporary, exc.artifacts)
                except Exception:
                    log_lines.append(traceback.format_exc())
            log_lines.append(traceback.format_exc())
            if final.exists():
                shutil.rmtree(temporary, ignore_errors=True)
                raise RuntimeError(f"Run 最终目录意外存在: {final}") from exc
            _commit_failure(temporary, final, record, log_lines)
            registry.finish_run(record, final, None)
            failures.append(record)
    if failures:
        raise ExperimentFailure(failures)
    return completed
