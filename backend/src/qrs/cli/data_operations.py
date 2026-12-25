"""注册数据流水线控制与显式历史迁移命令，网页继续只读。"""

from __future__ import annotations

import json

import typer

from qrs.config import get_settings


def register_commands(app: typer.Typer) -> None:
    """把维护入口收拢到既有 data 命令组，不增加一级导航实体。"""

    @app.command("pipelines")
    def pipelines() -> None:
        """读取四项维护任务的数据时效、调度存活和最近尝试。"""
        from qrs.data.pipelines.ops_store import DataOpsStore
        from qrs.data.pipelines.pipeline_catalog import ensure_pipelines
        from qrs.data.query.data_operations import DataOperationsQuery
        from qrs.experiment.definition.index import Registry

        settings = get_settings()
        ensure_pipelines(DataOpsStore(settings))
        typer.echo(
            json.dumps(
                DataOperationsQuery(settings, Registry(settings)).pipelines(),
                ensure_ascii=False,
                indent=2,
            )
        )

    @app.command("import-data-history")
    def import_data_history() -> None:
        """只读导入旧事实到新账本，原始行情与失败目录保持不变。"""
        from qrs.data.pipelines.ops_migration import import_history

        typer.echo(
            json.dumps(import_history(get_settings()), ensure_ascii=False, indent=2)
        )

    @app.command("run-pipeline")
    def run_pipeline_command(
        pipeline_id: str, source: str | None = None, full_rebuild: bool = False
    ) -> None:
        """立即补跑一次，指定来源仅在成功发布后生效，真实失败返回非零。"""
        from qrs.data.pipelines.scheduler import run_pipeline

        result = run_pipeline(
            get_settings(), pipeline_id, source, full_rebuild=full_rebuild
        )
        result.pop("metadata_json", None)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        if result["state"] != "succeeded" or result["worker_exit_code"] != 0:
            raise typer.Exit(1)

    @app.command("maintain-all")
    def maintain_all_command(once: bool = False, data_only: bool = False) -> None:
        """启动单一数据调度器，采集子进程单独遵守下载网络规则。"""
        from qrs.data.pipelines.scheduler import maintain_all
        from qrs.deployment.observation.statement_schedule import StatementSchedule

        settings = get_settings()
        if data_only:
            maintain_all(settings, once=once)
            return
        statements = StatementSchedule(settings)
        try:
            maintain_all(settings, once=once, maintenance_tick=statements.tick)
        finally:
            statements.close()
