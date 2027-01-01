"""定义 QRS 的稳定 CLI 命名空间和结构化输出。

所有状态变更通过此入口调用领域服务，查询命令与 FastAPI 复用 Query Service。
"""

from __future__ import annotations

import json
import sys
from datetime import date, time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import pandas as pd
import typer
from pydantic import ValidationError

from qrs.brokers.accounts.environment import TradingEnvironment
from qrs.cli.brokers import (
    register_commands as register_broker_commands,
)
from qrs.cli.data_feeds import register_commands as register_data_feeds
from qrs.cli.data_infrastructure import (
    register_commands as register_data_infrastructure,
)
from qrs.cli.data_operations import (
    register_commands as register_data_operations,
)
from qrs.cli.deployments import (
    register_commands as register_deployment_commands,
)
from qrs.cli.external_backtests import (
    register_commands as register_external_backtest_commands,
)
from qrs.cli.factor_research import (
    register_commands as register_factor_research,
)
from qrs.cli.market_watch import (
    register_commands as register_market_watch_commands,
)
from qrs.cli.network import register_commands as register_network
from qrs.cli.notifications import (
    register_commands as register_notification_commands,
)
from qrs.cli.ops import register_commands as register_ops
from qrs.cli.plugins import register_plugins
from qrs.config import get_settings
from qrs.data.assets.contracts import (
    DatasetDownloadRequest,
    DatasetSubsetRequest,
    DatasetUpdateRequest,
)
from qrs.execution.cli import app as execution_app
from qrs.experiment.definition.index import Registry
from qrs.io import read_json, read_yaml

if TYPE_CHECKING:
    from qrs.api.queries import QueryService

app = typer.Typer(help="QRS 研究与交易控制面", no_args_is_help=True)
app.add_typer(execution_app, name="execution")
source_app = typer.Typer(help="数据源能力")
data_app = typer.Typer(help="版本化 Dataset")
universe_app = typer.Typer(help="版本化 Universe")
strategy_app = typer.Typer(help="策略目录")
factor_app = typer.Typer(help="Factor 目录与研究能力")
experiment_app = typer.Typer(help="冻结实验合同与执行")
run_app = typer.Typer(help="Run 查询")
api_app = typer.Typer(help="查询与冷态回测受限恢复 HTTP API")
broker_app = typer.Typer(help="Paper/Live 交易状态")
registry_app = typer.Typer(help="可重建查询索引")
storage_app = typer.Typer(help="确定性结果的空间报告、冷却与恢复")
notification_app = typer.Typer(help="平台报告、飞书提醒与投递状态")
app.add_typer(notification_app, name="notifications")
register_notification_commands(notification_app)
market_watch_app = typer.Typer(help="看盘布局、指标、收盘观察与正式数据刷新")
app.add_typer(market_watch_app, name="market-watch")
register_market_watch_commands(market_watch_app)
app.add_typer(source_app, name="source")
app.add_typer(data_app, name="data")
app.add_typer(universe_app, name="universe")
app.add_typer(strategy_app, name="strategy")
app.add_typer(factor_app, name="factor")
register_factor_research(factor_app)
app.add_typer(experiment_app, name="experiment")
app.add_typer(run_app, name="run")
register_external_backtest_commands(run_app, experiment_app)
app.add_typer(api_app, name="api")
app.add_typer(broker_app, name="broker")
register_broker_commands(broker_app)
deployment_app = typer.Typer(help="Deployment 的创建、连续观察与生命周期")
app.add_typer(deployment_app, name="deployment")
register_deployment_commands(deployment_app)
app.add_typer(registry_app, name="registry")
app.add_typer(storage_app, name="storage")
register_ops(app)


def _services() -> tuple[Any, Registry, QueryService]:
    """为单次命令创建共享配置、Registry 和 Query Service。"""
    from qrs.api.queries import QueryService

    settings = get_settings()
    registry = Registry(settings)
    return settings, registry, QueryService(settings, registry)


def _print(value: object) -> None:
    """向标准输出写稳定的 UTF-8 JSON。"""
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


workspace_app = typer.Typer(help="显式登记用户工作区入口")
app.add_typer(workspace_app, name="workspace")


@workspace_app.command("resolve")
def workspace_resolve() -> None:
    """只读核对本次命令实际选择的工作区和本地目录，不读取凭据。"""
    settings = get_settings(read_only=True)
    _print(
        {
            "environment": str(Path(sys.prefix).resolve()),
            "workspace": str(settings.workspace_root)
            if settings.workspace_root
            else None,
            "storage": str(settings.storage_root.resolve()),
            "runtime": str(settings.runtime_root.resolve()),
        }
    )


web_app = typer.Typer(help="本机研究网页")
app.add_typer(web_app, name="web")


@web_app.command("open")
def web_open(
    run: str = typer.Option(..., "--run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """核对本机网页与运行归属，返回复盘或执行记录链接。"""
    from qrs.ops.research_web import open_run

    try:
        result = open_run(get_settings(read_only=True), run)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        _print({"run_id": run, "error": str(error)})
        raise typer.Exit(1) from None
    if json_output:
        _print(result)
    else:
        if result.get("reason"):
            typer.echo(result["reason"], err=True)
        typer.echo(result["url"])


@workspace_app.command("register")
def register_workspace_entry(kind: str, name: str):
    """登记或刷新单个策略、因子、数据合同或部署钩子，保留已有版本。"""
    from qrs.workspace import register

    _print(register(get_settings(), kind, name))


@workspace_app.command("retire")
def retire_workspace_entry(kind: str, name: str, version: str):
    """撤下指定版本的工作区入口，保留历史快照与所有运行事实。"""
    from qrs.workspace import retire

    _print(retire(get_settings(), kind, name, version))


@workspace_app.command("publish-view")
def workspace_publish_view(path: Path) -> None:
    """将已审阅的公开摘要和详情发布到当前工作区。"""
    from qrs.api.public_view import publish_public_view

    _print(publish_public_view(get_settings(), path))


@app.command("init")
def workspace_init(
    directory: Path | None = typer.Option(None, "--dir", help="空白工作区目录"),
    with_examples: bool = typer.Option(
        False, "--with-examples", help="复制公开研究案例"
    ),
    with_demo: bool = typer.Option(False, "--with-demo", help="发布离线合成演示"),
) -> None:
    """在空目录生成工作区和独立本地 Git，已有工作区用 workspace resolve 核对。"""
    from qrs.config import default_workspace_path
    from qrs.workspace import initialize_workspace

    target = directory or default_workspace_path()
    try:
        result = initialize_workspace(
            target, with_demo=with_demo, with_examples=with_examples
        )
    except FileExistsError as error:
        raise typer.BadParameter(
            f"{target} 已有内容。已有工作区请用 qrs workspace resolve 核对，"
            "新工作区请用 --dir 指定空目录。"
        ) from error
    _print(result)


def _load_ingest_request(config: Path, symbols_file: Path | None = None) -> Any:
    """读取来源配置，并把大型代码清单确定性展开到冻结请求。"""
    from qrs.data.sources.provider_contracts import IngestRequest

    value = read_yaml(config)
    if symbols_file is not None:
        query = value.get("query")
        if not isinstance(query, dict) or "symbols" not in query:
            raise ValueError("--symbols-file 只适用于含 symbols 字段的来源配置")
        if query["symbols"]:
            raise ValueError("使用 --symbols-file 时配置内 symbols 必须为空")
        symbols = [
            line.strip()
            for line in symbols_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if not symbols:
            raise ValueError("symbols-file 没有证券代码")
        if len(symbols) != len(set(symbols)):
            raise ValueError("symbols-file 含重复证券代码")
        query["symbols"] = symbols
    return IngestRequest.model_validate(value)


@data_app.command("sec-prepare")
def data_sec_prepare(
    output: Path,
    universe_id: str = "sp500-nasdaq100-current-union",
    universe_revision: str = "41d1dfcf1144e4ef",
    start: str = "2021-10-02",
    end_exclusive: str = "2026-10-02",
    contact_email: str = typer.Option(..., help="SEC 请求所需的公开联系邮箱"),
) -> None:
    """为既有完整股票池冻结官方发行人映射和明确缺口。"""
    from qrs.data.sources.us.sec.sec import prepare_universe

    _print(
        prepare_universe(
            get_settings(),
            universe_id,
            universe_revision,
            start,
            end_exclusive,
            contact_email,
            output,
        )
    )


@data_app.command("sec-as-of")
def data_sec_as_of(
    dataset_id: str,
    revision: str,
    decision_at: str = typer.Option(...),
    policy: str = "latest_known",
    metric: list[str] | None = typer.Option(None),
    output: Path | None = None,
    limit: int = typer.Option(10, min=1, max=1000),
) -> None:
    """按时点离线读取 SEC 财务版本，可导出完整结果。"""
    from qrs.data.assets.paths import resolve_dataset
    from qrs.data.research.sec_read import read_as_of

    path = resolve_dataset(get_settings(), "sec", dataset_id, revision)
    frame = read_as_of(path, decision_at, policy, metric)
    if output is not None:
        if output.exists():
            raise FileExistsError("输出文件已存在")
        output.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(output, index=False, compression="zstd")
    _print(
        {
            "rows": len(frame),
            "decision_at": decision_at,
            "policy": policy,
            "sample": json.loads(
                frame.head(limit).to_json(orient="records", date_format="iso")
            ),
        }
    )


@data_app.command("sec-industry-as-of")
def data_sec_industry_as_of(
    dataset_id: str,
    revision: str,
    decision_at: str = typer.Option(...),
    symbol: list[str] = typer.Option(...),
    max_age_days: int = typer.Option(400, min=1, max=730),
    output: Path | None = None,
) -> None:
    """按历史时点读取已审计SIC行业；缺失、冲突和过旧明确失败。"""
    from qrs.data.assets.paths import resolve_dataset
    from qrs.data.sources.us.sec.sec_industry import read_industry

    path = resolve_dataset(get_settings(), "sec", dataset_id, revision)
    frame = read_industry(path, decision_at, symbol, max_age_days)
    if output is not None:
        if output.exists():
            raise FileExistsError("输出文件已存在")
        output.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(output, index=False, compression="zstd")
    _print(
        {
            "rows": len(frame),
            "decision_at": decision_at,
            "classification": "SEC-SIC",
            "sample": json.loads(
                frame.head(10).to_json(orient="records", date_format="iso")
            ),
        }
    )


@source_app.command("list")
def source_list() -> None:
    """列出已注册数据源及增量更新能力。"""
    _, _, query = _services()
    _print(query.sources())


@data_app.command("download")
def data_download(
    source: str = typer.Option(..., help="稳定 source_id"),
    dataset_id: str = typer.Option(..., help="数据源内稳定 Dataset ID"),
    symbols: Path = typer.Option(..., exists=True, dir_okay=False),
    start: str = typer.Option(..., help="包含日期 YYYY-MM-DD"),
    end_exclusive: str = typer.Option(..., help="不包含日期 YYYY-MM-DD"),
    request_interval: float = typer.Option(0.8, min=0),
) -> None:
    """从指定数据源下载并发布新的完整 Dataset revision。"""
    from qrs.data.sources.registry import get_data_source

    settings, registry, _ = _services()
    adapter = get_data_source(source)
    request = DatasetDownloadRequest(
        dataset_id=dataset_id,
        symbols_path=str(symbols.resolve()),
        start=date.fromisoformat(start),
        end_exclusive=date.fromisoformat(end_exclusive),
        request_interval=request_interval,
    )
    path, manifest = adapter.download(settings, request)
    registry.register_dataset(manifest, "pending", path)
    _print({"path": str(path), "manifest": manifest})


@data_app.command("audit")
def data_audit(source: str, dataset_id: str, revision: str) -> None:
    """审计精确 Dataset revision 并更新 Registry 状态。"""
    from qrs.data.assets.paths import resolve_dataset
    from qrs.data.sources.registry import get_data_source

    settings, registry, _ = _services()
    path = resolve_dataset(settings, source, dataset_id, revision)
    manifest = read_json(path / "manifest.json")
    if manifest.get("schema_version") == "provider-snapshot-1.0":
        from qrs.data.pipelines.ingestion import audit_snapshot

        report = audit_snapshot(path)
        query = manifest["request"]["query"]
        if (
            source in {"ibkr", "alpaca"}
            and query.get("interval") == "1m"
            and report["status"] == "passed"
        ):
            from qrs.data.sources.us.massive.massive import coverage_report

            report["calendar"] = coverage_report(path)
    else:
        report = get_data_source(source).audit(path)
    registry.register_dataset(manifest, str(report["status"]), path)
    _print(report)
    if report["status"] != "passed":
        raise typer.Exit(code=2)


@data_app.command("ingest")
def data_ingest(
    config: Path = typer.Argument(..., exists=True, dir_okay=False),
    symbols_file: Path | None = typer.Option(
        None,
        exists=True,
        dir_okay=False,
        help="把大型代码清单展开到请求；配置内 symbols 必须为空",
    ),
    dry_run: bool = typer.Option(False, help="只输出分块计划，不访问来源"),
    resume: str | None = typer.Option(None, help="显式恢复未完成的 revision"),
    max_chunks: int | None = typer.Option(None, min=1, help="本次最多获取的块数"),
    reuse_downloads: str | None = typer.Option(
        None, help="按来源合同复用已校验原文，新建解析版本；行业允许完整历史前段"
    ),
    parent_revision: str | None = typer.Option(
        None, help="FRED 历史更新的已审计父版本"
    ),
) -> None:
    """按类型化配置获取来源快照；未完成退出码为 3，错误为 1。"""
    from qrs.data.pipelines.ingestion import ingest_dataset, preview_ingestion
    from qrs.data.sources.provider_contracts import IngestRequest
    from qrs.data.transport.provider_transport import credentials, safe_error

    settings = get_settings()
    try:
        request = _load_ingest_request(config, symbols_file)
        if parent_revision is not None:
            if request.parent_revision is not None:
                raise ValueError("配置与命令行不能重复指定 parent_revision")
            request = IngestRequest.model_validate(
                {
                    **request.model_dump(mode="json"),
                    "parent_revision": parent_revision,
                }
            )
        if dry_run:
            if resume or max_chunks is not None or reuse_downloads is not None:
                raise ValueError("dry-run 与 resume/max-chunks 不能同时使用")
            _print(preview_ingestion(request))
            return
        result = ingest_dataset(
            settings,
            request,
            resume=resume,
            max_chunks=max_chunks,
            reuse_downloads=reuse_downloads,
        )
        if result["status"] == "published":
            path = Path(result["path"])
            report_path = path / "quality_report.json"
            status = (
                str(read_json(report_path)["status"])
                if report_path.exists()
                else "pending"
            )
            Registry(settings).register_dataset(result["manifest"], status, path)
        _print(result)
    except Exception as exc:
        _print({"status": "failed", "error": safe_error(exc, credentials(settings))})
        raise typer.Exit(code=1) from None
    if result["status"] == "incomplete":
        raise typer.Exit(code=3)


@data_app.command("catalog-check")
def check_dataset_catalog(full: bool = typer.Option(False, "--full")) -> None:
    """只读列出已核销版本和重建障碍。全量检查另行重算所有归档文件摘要。"""
    from qrs.data.assets.index import audit_catalog

    rows, archived, errors = audit_catalog(get_settings(), full=full)
    _print(dict(scanned=len(rows), archived=archived, errors=errors, full=full))
    if errors:
        raise typer.Exit(code=1)


@data_app.command("ingest-status")
def data_ingest_status(
    config: Path,
    revision: str,
    symbols_file: Path | None = typer.Option(
        None,
        exists=True,
        dir_okay=False,
        help="与启动任务相同的大型代码清单",
    ),
    parent_revision: str | None = typer.Option(None, help="FRED 更新请求的父版本"),
) -> None:
    """查询冻结获取任务的进度和最近一次失败。"""
    from qrs.data.pipelines.ingestion import ingestion_status
    from qrs.data.sources.provider_contracts import IngestRequest

    request = _load_ingest_request(config, symbols_file)
    if parent_revision is not None:
        if request.parent_revision is not None:
            raise ValueError("配置与命令行不能重复指定 parent_revision")
        request = IngestRequest.model_validate(
            {
                **request.model_dump(mode="json"),
                "parent_revision": parent_revision,
            }
        )
    _print(ingestion_status(get_settings(), request, revision))


@data_app.command("inspect")
def data_inspect(source: str, dataset_id: str, revision: str, limit: int = 10) -> None:
    """输出已审计来源快照的有限样本和用途限制。"""
    from qrs.data.assets.paths import resolve_dataset
    from qrs.data.pipelines.ingestion import inspect_snapshot

    path = resolve_dataset(get_settings(), source, dataset_id, revision)
    _print(inspect_snapshot(path, limit))


@data_app.command("fred-as-of")
def data_fred_as_of(
    dataset_id: str,
    revision: str,
    decision_at: str = typer.Option(..., help="包含时区的历史决策时刻"),
    series: list[str] | None = typer.Option(None, help="可重复指定的 FRED 序列代码"),
    output: Path | None = typer.Option(None, help="保存完整历史观察表的 Parquet 路径"),
    limit: int = typer.Option(10, min=1, max=1000),
) -> None:
    """离线读取精确历史版本，输出有限样本，可导出全部可知观察值。"""
    from qrs.data.assets.paths import resolve_dataset
    from qrs.data.sources.us.fred.fred import read_as_of

    path = resolve_dataset(get_settings(), "fred", dataset_id, revision)
    frame = read_as_of(path, decision_at, series)
    if output is not None:
        if output.exists():
            raise ValueError("输出路径已存在，拒绝覆盖")
        output.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(output, index=False, compression="zstd")
    _print(
        {
            "source_id": "fred",
            "dataset_id": dataset_id,
            "revision": revision,
            "decision_at": decision_at,
            "rows": len(frame),
            "output": str(output) if output is not None else None,
            "sample": json.loads(
                frame.tail(limit).to_json(orient="records", date_format="iso")
            ),
        }
    )


@data_app.command("fred-state")
def data_fred_state(
    dataset_id: str,
    revision: str,
    start: str | None = typer.Option(None, help="纽约交易日收盘网格的包含起点"),
    end_exclusive: str | None = typer.Option(None, help="纽约日期的不包含终点"),
    decision_at: list[str] | None = typer.Option(
        None, help="重复指定带时区的决策时刻；与日期区间互斥"
    ),
    max_age_days: int = typer.Option(
        4, min=0, max=365, help="期限差同日输入的最大自然日年龄"
    ),
    output: Path | None = typer.Option(
        None, help="不可覆盖的研究导出目录，含配方、状态、覆盖与审计"
    ),
) -> None:
    """离线生成五序列状态与同日期限差，可按交易日收盘批量导出。"""
    from qrs.data.assets.contracts import FredResearchRef, FredStatePolicy
    from qrs.data.research.fred_state import (
        close_reference,
        consume_states,
        export_states,
    )
    from qrs.data.sources.us.fred.fred import DEFINITIONS

    if decision_at:
        if start is not None or end_exclusive is not None:
            raise ValueError("decision-at 与 start/end-exclusive 不能同时指定")
        reference = FredResearchRef.model_validate(
            {
                "dataset_id": dataset_id,
                "revision": revision,
                "series_ids": list(DEFINITIONS),
                "decision_times": decision_at,
                "state_policy": FredStatePolicy(
                    term_spread_max_age_days=max_age_days
                ).model_dump(),
            }
        )
    else:
        if start is None or end_exclusive is None:
            raise ValueError("必须指定 start/end-exclusive，或至少一个 decision-at")
        reference = close_reference(
            dataset_id,
            revision,
            date.fromisoformat(start),
            date.fromisoformat(end_exclusive),
            max_age_days,
        )
    settings = get_settings()
    if output is not None:
        result = export_states(settings, reference, output)
        frame = pd.read_parquet(Path(result["path"]) / "states.parquet")
    else:
        result = {"path": None}
        frame = consume_states(settings, reference)
    _print(
        {
            "source_id": "fred",
            "dataset_id": dataset_id,
            "revision": revision,
            "decision_count": len(reference.decision_times),
            "rows": len(frame),
            "state_policy": reference.state_policy.model_dump(mode="json")
            if reference.state_policy
            else None,
            "path": result["path"],
            "quality_report": result.get("quality_report"),
            "sample": json.loads(
                frame.tail(6).to_json(orient="records", date_format="iso")
            ),
        }
    )


@data_app.command("fred-state-audit")
def data_fred_state_audit(
    path: Path = typer.Argument(..., exists=True, file_okay=False),
) -> None:
    """从本地精确来源重算状态导出，校验文件哈希、配方和覆盖。"""
    from qrs.data.research.fred_state import audit_export

    _print(audit_export(get_settings(), path))


@data_app.command("publish-factor-values")
def data_publish_factor_values(
    run_id: str,
    output_key: str,
    dataset_id: str,
    stage: str = typer.Option("raw", help="raw、processed 或 combined"),
) -> None:
    """从已完成 Run 发布并审计指定阶段输出，返回可冻结的精确引用。"""
    from qrs.experiment.artifacts.factor_values import publish_factor_values

    settings, registry, _ = _services()
    _print(
        publish_factor_values(settings, registry, run_id, output_key, dataset_id, stage)
    )


@data_app.command("update")
def data_update(
    source: str = typer.Option(..., help="稳定 source_id"),
    dataset_id: str = typer.Option(...),
    base_revision: str | None = typer.Option(
        None, help="基础版本；平台基准库可省略以选择最新已审计版本"
    ),
    end_exclusive: str = typer.Option(..., help="新的不包含结束日期"),
    overlap_days: int = typer.Option(45, min=7, max=365),
    request_interval: float | None = typer.Option(None, min=0),
    realtime_end: str | None = typer.Option(
        None, help="FRED 版本截止日，默认结束日期前一天"
    ),
    full_reconciliation: bool = typer.Option(False, help="FRED 强制完整历史核对"),
    resume: str | None = typer.Option(None, help="FRED/Massive 恢复未完成的更新版本"),
    max_chunks: int | None = typer.Option(
        None, min=1, help="FRED/Massive 本次最多提交的逻辑块数"
    ),
    revision_policy: str | None = typer.Option(
        None, help="Massive 修订策略：replace_overlap（默认）或 fail_on_revision"
    ),
) -> None:
    """从已审计 revision 增量创建一个带 lineage 的新 revision。"""
    from qrs.data.sources.registry import get_data_source

    settings, registry, _ = _services()
    if base_revision is None:
        if source != "benchmark_library":
            raise ValueError("该来源更新必须显式指定 base-revision")
        candidates = [
            row
            for row in registry.list_datasets()
            if row["source_id"] == source
            and row["dataset_id"] == dataset_id
            and row["status"] == "passed"
        ]
        if not candidates:
            raise ValueError(
                "平台基准库没有已审计基础版本，请先 data download 并 data audit"
            )
        base_revision = str(candidates[0]["revision"])
    if source == "massive":
        from qrs.data.pipelines.ingestion import audit_snapshot
        from qrs.data.sources.us.massive.massive import coverage_report
        from qrs.data.sources.us.massive.massive_update import update_massive
        from qrs.data.transport.provider_transport import credentials, safe_error

        try:
            if (
                request_interval is not None
                or realtime_end is not None
                or full_reconciliation
            ):
                raise ValueError(
                    "Massive 使用固定账号限流，不接受 request-interval 或 FRED 专用参数"
                )
            from qrs.data.sources.us.massive.massive_update import RevisionPolicy

            policy: RevisionPolicy
            if revision_policy is None or revision_policy == "replace_overlap":
                policy = "replace_overlap"
            elif revision_policy == "fail_on_revision":
                policy = "fail_on_revision"
            else:
                raise ValueError("不支持的 Massive 修订策略")
            result = update_massive(
                settings,
                dataset_id,
                base_revision,
                date.fromisoformat(end_exclusive),
                overlap_days=overlap_days,
                revision_policy=policy,
                resume=resume,
                max_chunks=max_chunks,
            )
            if result["status"] == "published":
                path = Path(result["path"])
                registry.register_dataset(result["manifest"], "pending", path)
                report = audit_snapshot(path)
                registry.register_dataset(
                    result["manifest"], str(report["status"]), path
                )
                if report["status"] != "passed":
                    raise ValueError(f"增量来源审计失败: {report['errors']}")
                result["calendar"] = coverage_report(path)
                result["quality"] = report
            _print(result)
        except Exception as exc:
            _print(
                {"status": "failed", "error": safe_error(exc, credentials(settings))}
            )
            raise typer.Exit(code=1) from None
        if result["status"] == "incomplete":
            raise typer.Exit(code=3)
        return
    if revision_policy is not None:
        raise ValueError("revision-policy 仅适用于 Massive 更新")
    if source == "sec":
        from qrs.data.pipelines.ingestion import audit_snapshot, ingest_dataset
        from qrs.data.sources.us.sec.sec_updates import build_update_request

        if (
            request_interval is not None
            or realtime_end is not None
            or full_reconciliation
            or overlap_days != 45
        ):
            raise ValueError("SEC 统一核对完整目录与事实，不接受行情/FRED 专用参数")
        sec_request = build_update_request(
            settings, dataset_id, base_revision, date.fromisoformat(end_exclusive)
        )
        result = ingest_dataset(
            settings, sec_request, resume=resume, max_chunks=max_chunks
        )
        if result["status"] == "published":
            path = Path(result["path"])
            report = audit_snapshot(path)
            registry.register_dataset(result["manifest"], report["status"], path)
            result["quality_report"] = report
            if report["status"] != "passed":
                _print(result)
                raise typer.Exit(code=2)
        _print(result)
        if result["status"] == "incomplete":
            raise typer.Exit(code=3)
        return
    if source == "fred":
        from qrs.data.pipelines.ingestion import audit_snapshot, ingest_dataset
        from qrs.data.sources.us.fred.fred_updates import (
            build_update_request as build_fred_update_request,
        )
        from qrs.data.transport.provider_transport import credentials, safe_error

        try:
            if request_interval is not None:
                raise ValueError("FRED 使用官方共享限流，不能指定 request-interval")
            fred_request = build_fred_update_request(
                settings,
                dataset_id,
                base_revision,
                date.fromisoformat(end_exclusive),
                realtime_end=date.fromisoformat(realtime_end) if realtime_end else None,
                overlap_days=overlap_days,
                full_reconciliation=full_reconciliation,
            )
            result = ingest_dataset(
                settings, fred_request, resume=resume, max_chunks=max_chunks
            )
            if result["status"] == "published":
                path = Path(result["path"])
                report = audit_snapshot(path)
                registry.register_dataset(result["manifest"], report["status"], path)
                result["quality_report"] = report
                if report["status"] != "passed":
                    _print(result)
                    raise typer.Exit(code=1)
            _print(result)
        except typer.Exit:
            raise
        except Exception as exc:
            _print(
                {"status": "failed", "error": safe_error(exc, credentials(settings))}
            )
            raise typer.Exit(code=1) from None
        if result["status"] == "incomplete":
            raise typer.Exit(code=3)
        return
    if (
        realtime_end is not None
        or full_reconciliation
        or resume is not None
        or max_chunks is not None
    ):
        raise ValueError(
            "realtime-end/full-reconciliation/resume/max-chunks 仅用于 FRED 更新"
        )
    adapter = get_data_source(source)
    request = DatasetUpdateRequest(
        dataset_id=dataset_id,
        base_revision=base_revision,
        end_exclusive=date.fromisoformat(end_exclusive),
        overlap_days=overlap_days,
        request_interval=0.8 if request_interval is None else request_interval,
    )
    path, manifest = adapter.update(settings, request)
    if source == "benchmark_library":
        report = read_json(path / "quality_report.json")
        registry.register_dataset(manifest, str(report["status"]), path)
    else:
        registry.register_dataset(manifest, "pending", path)
    _print({"path": str(path), "manifest": manifest})


@data_app.command("maintain-benchmarks")
def data_maintain_benchmarks(
    once: bool = False,
    poll_seconds: int = typer.Option(300, min=60, max=3600),
) -> None:
    """独立维护核心五项比较基准，审计通过后发布状态。"""
    from qrs.data.pipelines.benchmark_maintenance import maintain_benchmarks

    _print(maintain_benchmarks(once=once, poll_seconds=poll_seconds))


@data_app.command("list")
def data_list() -> None:
    """列出已登记的 Dataset revisions。"""
    _, _, query = _services()
    _print(query.datasets())


@data_app.command("subset")
def data_subset(
    source: str = typer.Option(..., help="稳定 source_id"),
    dataset_id: str = typer.Option(..., help="新的 Dataset ID"),
    base_dataset_id: str = typer.Option(...),
    base_revision: str = typer.Option(...),
    exclude: list[str] = typer.Option(..., help="从父 revision 排除的标的"),
    reason: str = typer.Option(..., help="派生子集的可审计业务原因"),
) -> None:
    """从父 Dataset 派生标的子集并保留原文件哈希和 lineage。"""
    from qrs.data.sources.registry import get_data_source

    settings, registry, _ = _services()
    adapter = get_data_source(source)
    request = DatasetSubsetRequest(
        dataset_id=dataset_id,
        base_dataset_id=base_dataset_id,
        base_revision=base_revision,
        exclude_symbols=exclude,
        reason=reason,
    )
    path, manifest = adapter.subset(settings, request)
    registry.register_dataset(manifest, "pending", path)
    _print({"path": str(path), "manifest": manifest})


@universe_app.command("build-us-current-union")
def universe_build_us_current_union(
    universe_id: str = typer.Option("sp500-nasdaq100-current-union"),
) -> None:
    """冻结当前标普 500 与纳斯达克 100 成分并集。"""
    from qrs.data.universe import build_us_current_index_union

    settings, _, _ = _services()
    path, manifest = build_us_current_index_union(settings, universe_id)
    _print({"path": str(path), "manifest": manifest})


@universe_app.command("list")
def universe_list() -> None:
    """列出全部 Universe revisions。"""
    _, _, query = _services()
    _print(query.universes())


@universe_app.command("export-symbols")
def universe_export_symbols(universe_id: str, revision: str, destination: Path) -> None:
    """导出冻结 Universe 的 ticker 清单供 Dataset 下载。"""
    from qrs.data.universe import export_symbols

    settings, _, _ = _services()
    path = export_symbols(settings, universe_id, revision, destination.resolve())
    _print({"path": str(path)})


@strategy_app.command("register-mt5")
def register_mt5_build(registration: Path, installation: Path):
    """登记本机终端编译的程序、依赖源码和终端版本，供实验与部署共用。"""
    from qrs.strategy.definition.mt5_build import register_build

    _print(register_build(get_settings(), registration, installation))


@strategy_app.command("list")
def strategy_list() -> None:
    """列出可运行策略及兼容范围。"""
    _, _, query = _services()
    _print(query.strategies())


@factor_app.command("list")
def factor_list() -> None:
    """列出可复用 Factor、方向、数据需求和默认参数。"""
    from qrs.factor.query.factor_query import FactorQuery

    settings = get_settings()
    query = FactorQuery(settings, Registry(settings))
    _print(query.factors())


@factor_app.command("show")
def factor_show(factor_id: str) -> None:
    """显示一个 Factor 的当前定义、参数 Schema 和关联研究。"""
    from qrs.factor.query.factor_query import FactorQuery

    settings = get_settings()
    query = FactorQuery(settings, Registry(settings))
    _print(query.factor(factor_id))


@factor_app.command("validate")
def factor_validate(
    factor_id: str,
    sample: Path | None = typer.Option(None, help="显式 CSV 或 Parquet 样本"),
    parameters_json: str = typer.Option("{}", help="Factor 参数 JSON 对象"),
) -> None:
    """无样本时校验定义，有样本时继续校验纯计算。"""
    from qrs.factor.definition.base import FactorContext
    from qrs.factor.definition.registry import (
        compute_factor,
        validate_factor_parameters,
    )

    raw_parameters = json.loads(parameters_json)
    if not isinstance(raw_parameters, dict):
        raise typer.BadParameter("parameters-json 顶层必须是对象")
    parameters = validate_factor_parameters(factor_id, raw_parameters)
    if sample is None:
        _print(
            {
                "factor_id": factor_id,
                "validation_scope": "definition_only",
                "parameters": parameters.model_dump(mode="json"),
                "status": "passed",
            }
        )
        return
    path = sample.expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Factor 验证样本不存在: {path}")
    frame = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
    identity = "source_symbol" if "source_symbol" in frame else "instrument_id"
    if identity not in frame:
        raise ValueError("Factor 验证样本需要 source_symbol 或 instrument_id")
    frames = {
        str(symbol): group.drop(columns=[identity]).reset_index(drop=True)
        for symbol, group in frame.groupby(identity, sort=True)
    }
    result = compute_factor(
        factor_id,
        frames,
        FactorContext("America/New_York", time(16)),
        raw_parameters,
    )
    _print(
        {
            "factor_id": factor_id,
            "validation_scope": "definition_and_computation",
            "sample": str(path),
            "rows": len(result),
            "valid_rows": int((result["status"] == "valid").sum()),
            "status": "passed",
        }
    )


@factor_app.command("show-run")
def factor_show_run(
    run_id: str,
    view: str = typer.Option("summary"),
    output_key: str | None = typer.Option(None),
    stage: str | None = typer.Option(None),
    label_key: str | None = typer.Option(None),
    segment: str | None = typer.Option(None),
    method: str | None = typer.Option(None),
    start: str | None = typer.Option(None),
    end: str | None = typer.Option(None),
    instrument_id: str | None = typer.Option(None),
    offset: int = typer.Option(0, min=0),
    limit: int = typer.Option(5000, min=1, max=50_000),
) -> None:
    """读取 Run 保存的具名 Factor 研究视图。"""
    _, _, query = _services()
    _print(
        query.run_factor_view(
            run_id,
            view,
            output_key=output_key,
            stage=stage,
            label_key=label_key,
            segment=segment,
            method=method,
            start=start,
            end=end,
            instrument_id=instrument_id,
            offset=offset,
            limit=limit,
        )
    )


@experiment_app.command("register")
def experiment_register(config: Path) -> None:
    """从 YAML 输入创建不可变 Experiment。"""
    from qrs.experiment.definition.service import register_experiment

    settings, registry, _ = _services()
    try:
        contract = register_experiment(settings, registry, config)
    except ValidationError as exc:
        typer.echo("实验注册被拒绝，请补全或修正以下字段：", err=True)
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"]) or "配置"
            typer.echo(f"  {field}: {error['msg']}", err=True)
        raise typer.Exit(2) from exc
    except (ValueError, FileNotFoundError) as exc:
        typer.echo(f"实验注册被拒绝：{exc}", err=True)
        raise typer.Exit(2) from exc
    _print(contract.model_dump(mode="json"))


@experiment_app.command("register-batch")
def experiment_register_batch(
    configs: list[Path],
    group: str = typer.Option(..., help="同策略独立实验的对照分组"),
    tag: list[str] = typer.Option([], help="可重复指定标签"),
) -> None:
    """把显式配置逐项注册成独立实验，失败时列出已成功身份。"""
    from qrs.data.research.mixed import mixed_input_batch
    from qrs.experiment.definition.contracts import ExperimentInput
    from qrs.experiment.definition.service import register_experiment
    from qrs.io import read_yaml

    settings, registry, _ = _services()
    inputs = [ExperimentInput.model_validate(read_yaml(path)) for path in configs]
    if (
        not group.strip()
        or len({item.strategy_id for item in inputs}) != 1
        or any(item.parameter_space for item in inputs)
    ):
        raise typer.BadParameter("分组需非空、所有配置需属于同一策略且只含固定参数")
    created = []
    # 登记只核验版本。相同分区按文件身份共用摘要，不保留行情表。
    with mixed_input_batch(max_bytes=0):
        for config in configs:
            try:
                created.append(
                    register_experiment(
                        settings, registry, config, group=group, tags=tag
                    ).experiment_id
                )
            except (ValueError, FileNotFoundError) as exc:
                _print(
                    {
                        "created_experiment_ids": created,
                        "failed_config": str(config),
                        "error": str(exc),
                    }
                )
                raise typer.Exit(2) from exc
    _print({"group": group, "tags": tag, "experiment_ids": created})


@experiment_app.command("remove")
def experiment_remove(experiment_ids: list[str]) -> None:
    """归档指定实验原件并从活动目录删除，运行中任务明确拒绝。"""
    from qrs.experiment.artifacts.removal import remove_experiments

    settings, registry, _ = _services()
    _print(remove_experiments(settings, registry, experiment_ids))


@experiment_app.command("list")
def experiment_list(mode: str | None = None) -> None:
    """列出 Experiment 及派生状态。"""
    _, _, query = _services()
    _print(query.experiments(mode))


@experiment_app.command("show")
def experiment_show(experiment_id: str) -> None:
    """显示冻结合同和所属 Runs。"""
    _, _, query = _services()
    _print(query.experiment(experiment_id))


@experiment_app.command("run")
def experiment_run(
    experiment_id: str,
    artifact_profile: Literal["full", "compact"] = typer.Option(
        "full", help="结果产物档位"
    ),
) -> None:
    """顺序执行 Experiment 的全部参数组合。"""
    from qrs.experiment.runs.service import ExperimentFailure, execute_experiment

    settings, registry, _ = _services()
    try:
        records = execute_experiment(
            settings, registry, experiment_id, artifact_profile=artifact_profile
        )
    except ExperimentFailure as exc:
        _print([record.model_dump(mode="json") for record in exc.failures])
        raise typer.Exit(code=1) from exc
    _print([record.model_dump(mode="json") for record in records])


@experiment_app.command("run-batch")
def experiment_run_batch(
    experiment_ids: list[str],
    artifact_profile: Literal["full", "compact"] = typer.Option(
        "full", help="结果产物档位；批量研究推荐 compact"
    ),
) -> None:
    """按显式实验身份顺序执行批量对照，任一失败立即保留事实并退出。"""
    from qrs.experiment.runs.service import execute_experiment

    settings, registry, _ = _services()
    records = []
    for experiment_id in experiment_ids:
        records.extend(
            execute_experiment(
                settings, registry, experiment_id, artifact_profile=artifact_profile
            )
        )
    _print([record.model_dump(mode="json") for record in records])


@run_app.command("list")
def run_list(experiment_id: str | None = None) -> None:
    """列出 Runs，可按 Experiment 过滤。"""
    _, _, query = _services()
    _print(query.runs(experiment_id))


@run_app.command("show")
def run_show(run_id: str) -> None:
    """显示 Run 配置、指标和工件清单。"""
    _, _, query = _services()
    _print(query.run(run_id))


@run_app.command("export-diagnostics")
def run_export_diagnostics(
    run_id: str = typer.Argument(..., help="已完成且处于热态的回测 Run ID"),
    output: Path = typer.Option(
        ...,
        "--output",
        "-o",
        help="不存在的诊断证据包输出目录",
    ),
) -> None:
    """从冻结 Run 工件导出供 Agent 阅读的数值表和 PNG。"""
    from qrs.experiment.runs.diagnostics import export_run_diagnostics

    settings, registry, _ = _services()
    _print(export_run_diagnostics(settings, registry, run_id, output))


@api_app.command("serve")
def api_serve(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(18999, min=1),
    reload: bool = typer.Option(False, help="监控后端源码并自动重载查询服务。"),
) -> None:
    """启动 FastAPI 查询与冷态回测恢复服务。"""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "qrs.api.app:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=[str(settings.backend_root / "src")] if reload else None,
    )


@broker_app.command("status")
def trade_status() -> None:
    """报告 IBKR 依赖和 Paper/Live 配置状态。"""
    from qrs.brokers.adapters.ibkr.ibkr import ibkr_environment_status

    _print(ibkr_environment_status())


@broker_app.command("doctor")
def trade_doctor(
    mode: TradingEnvironment = typer.Option(..., help="paper 或 live"),
) -> None:
    """只检查指定 TWS 或 IB Gateway 端口，不登录或下单。"""
    from qrs.brokers.adapters.ibkr.ibkr import test_ibkr_socket

    _print(test_ibkr_socket(mode))


@registry_app.command("rebuild")
def registry_rebuild(previous_storage: Path | None = None) -> None:
    """从 Dataset、Experiment 与 Run 事实工件重建索引。"""
    _, registry, _ = _services()
    _print(registry.rebuild(previous_storage=previous_storage))


@storage_app.command("report")
def storage_report_command(
    older_than_days: int = typer.Option(30, min=1, help="完成时间早于多少天"),
    candidates_only: bool = typer.Option(
        False, "--candidates-only", help="跳过全域体积遍历，保留完整候选资格校验"
    ),
) -> None:
    """只读报告 Run 占用、可安全冷却候选与拒绝原因。"""
    from qrs.experiment.artifacts.maintenance import storage_report

    settings = get_settings()
    _print(storage_report(settings, older_than_days, candidates_only=candidates_only))


@storage_app.command("prune")
def storage_prune(
    tier: Literal["warm", "cold"] = typer.Option("warm", help="保留轻核心或全冷归档"),
    older_than_days: int = typer.Option(30, min=1, help="完成时间早于多少天"),
    run_id: list[str] | None = typer.Option(None, help="只冷却指定的安全候选"),
    apply: bool = typer.Option(False, "--apply", help="执行删除；省略时仅预览"),
    dry_run: bool = typer.Option(False, "--dry-run", help="显式只读预览"),
) -> None:
    """预览或显式冷却能够确定性重算的成功回测结果。"""
    from qrs.experiment.artifacts.maintenance import cool_runs, storage_report

    if apply and dry_run:
        raise typer.BadParameter("--apply 与 --dry-run 不能同时使用")
    settings = get_settings()
    if not apply:
        report = storage_report(settings, older_than_days, tier=tier)
        if run_id:
            selected = set(run_id)
            inspected = report["candidates"] + report["blocked"]
            unknown = selected - {item["run_id"] for item in inspected}
            if unknown:
                raise typer.BadParameter(f"未找到指定 Run: {sorted(unknown)}")
            report["requested_run_ids"] = sorted(selected)
            for key in ("candidates", "blocked"):
                report[key] = [
                    item for item in report[key] if item["run_id"] in selected
                ]
            report["candidate_count"] = len(report["candidates"])
            report["reclaimable_bytes"] = sum(
                item["reclaimable_bytes"] for item in report["candidates"]
            )
            report["reclaimable_bytes_by_tier"] = {
                target: sum(
                    item.get("reclaimable_bytes_by_tier", {}).get(target, 0)
                    for item in inspected
                    if item["run_id"] in selected
                )
                for target in ("warm", "cold")
            }
        _print(report)
        return
    registry = Registry(settings)
    _print(
        cool_runs(
            settings,
            registry,
            older_than_days,
            set(run_id) if run_id else None,
            tier=tier,
        )
    )


@storage_app.command("rehydrate")
def storage_rehydrate(run_id: str) -> None:
    """同步领取并完成一个持久的冷态恢复请求。"""
    from qrs.experiment.artifacts.maintenance import prepare_rehydration, rehydrate_run

    settings, registry, _ = _services()
    prepare_rehydration(settings, registry, run_id)
    rehydrate_run(settings, registry, run_id)
    _print({"run_id": run_id, "state": "hot"})


register_data_operations(data_app)
register_data_feeds(data_app)

register_plugins(
    {
        "data": data_app,
        "run": run_app,
        "experiment": experiment_app,
        "strategy": strategy_app,
    }
)


register_data_infrastructure(app, data_app, universe_app)
register_network(app)


def main() -> None:
    """运行统一 CLI，将缺少可选能力的错误转换为简明安装指引。"""
    from qrs.optional_dependencies import (
        MissingOptionalDependency,
        optional_import_error,
    )

    try:
        app()
    except MissingOptionalDependency as error:
        typer.echo(str(error), err=True)
        raise SystemExit(2) from None
    except ModuleNotFoundError as error:
        converted = optional_import_error(error)
        if converted is error:
            raise
        typer.echo(str(converted), err=True)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
