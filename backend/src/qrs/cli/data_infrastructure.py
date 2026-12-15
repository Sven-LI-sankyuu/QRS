"""注册离线演示、数据诊断与历史成员命令，沿用已有领域命名空间。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import typer

from qrs.config import Settings, get_settings


def register_commands(
    app: typer.Typer, data_app: typer.Typer, universe_app: typer.Typer
) -> None:
    """保持控制入口集中，所有读写均调用数据与标的池领域服务。"""
    demo = typer.Typer(help="无需密钥的离线研究样本")
    app.add_typer(demo, name="demo")

    @demo.command("seed")
    def demo_seed(
        storage_root: Path | None = None,
        force: bool = False,
        full_libraries: bool = False,
    ):
        """固定种子生成正式审计通过的合成数据，不访问网络。"""
        from qrs.data.assets.demo.demo_fixture import seed_demo

        settings = get_settings()
        if storage_root is not None:
            settings = Settings(
                settings.backend_root, storage_root.expanduser().resolve()
            )
        typer.echo(
            json.dumps(
                seed_demo(settings, force=force, full_libraries=full_libraries),
                ensure_ascii=False,
                indent=2,
            )
        )

    @data_app.command("status")
    def status(
        symbol: str | None = typer.Option(None, "--symbol"),
        json_output: bool = typer.Option(False, "--json"),
    ):
        """离线查看已发布数据、异常、准入与动态标的池，按精确代码反查所有版本。"""
        from qrs.data.query.data_status import data_status

        if symbol is not None and not symbol.strip():
            raise typer.BadParameter("标的代码不得为空", param_hint="--symbol")
        report = data_status(get_settings(), symbol)
        if json_output:
            typer.echo(
                report.model_dump_json(
                    exclude_none=True,
                    exclude={
                        "unpublished": True,
                        "access": {"catalog", "notification_url", "reviewed"},
                    },
                )
            )
            return
        typer.echo(
            f"本地已发布 {len(report.available)} 份，待处理 {len(report.issues)} 项，"
            f"动态标的池 {len(report.universes)} 个版本"
        )
        for asset in report.available:
            typer.echo(
                f"{asset.reference}  {asset.market}  {asset.frequency}  "
                f"{asset.price_adjustment}  [{asset.start}, {asset.end_exclusive})  "
                f"{asset.subject_count} 个标的  {asset.status}"
            )
        if symbol is not None:
            typer.echo(f"{symbol} 匹配 {len(report.symbol_matches)} 个版本")
            for row in report.symbol_matches:
                typer.echo(
                    f"{row.reference}  [{row.start}, {row.end_exclusive})  {row.status}"
                )
        for issue in report.issues:
            typer.echo(f"{issue.feed_id}  {issue.code}  {issue.action}")
        for version in report.universes:
            typer.echo(
                f"{version.universe_id}@{version.revision}  "
                f"{version.symbol_count} 个标的"
            )
        typer.echo("接入配置（未联网）")
        for name, check in report.access.checks.items():
            typer.echo(
                f"{name}  {check.configuration}"
                + (
                    "  缺少依赖 " + ", ".join(check.missing_packages)
                    if check.missing_packages
                    else ""
                )
            )

    @data_app.command("doctor")
    def doctor(json_output: bool = typer.Option(False, "--json"), online: bool = False):
        """只读诊断索引、凭据配置和调度；在线 HEAD 探测须显式启用。"""
        from qrs.data.pipelines.doctor import data_doctor

        report = data_doctor(get_settings(), online=online)
        typer.echo(
            json.dumps(report, ensure_ascii=False, indent=2)
            if json_output
            else (
                f"数据状态：{report['status']}；源 {len(report['feeds'])}；"
                f"需处理 {len(report['issues'])}；耗时 {report['elapsed_s']} 秒"
            )
        )

    @universe_app.command("build-pit")
    def build_pit(
        universe_id: str,
        table: Path | None = None,
        security_master_revision: str | None = None,
    ):
        """从版本化 CSV、Parquet 或已审计证券主档建立有效成员区间。"""
        from qrs.data.universe.pit import (
            build_pit_universe_from_security_master,
            build_pit_universe_from_table,
        )
        from qrs.io import sha256_file

        if (table is None) == (security_master_revision is None):
            raise typer.BadParameter("table 与 security-master-revision 恰选一项")
        settings = get_settings()
        if table is not None:
            frame = (
                pd.read_parquet(table)
                if table.suffix == ".parquet"
                else pd.read_csv(table)
            )
            path, manifest = build_pit_universe_from_table(
                settings,
                universe_id,
                frame,
                source_refs=[
                    {"path": str(table.resolve()), "sha256": sha256_file(table)}
                ],
            )
        else:
            path, manifest = build_pit_universe_from_security_master(
                settings, security_master_revision, universe_id
            )
        typer.echo(
            json.dumps({"path": str(path), **manifest}, ensure_ascii=False, indent=2)
        )

    @universe_app.command("inspect")
    def inspect(reference: str, as_of: str | None = typer.Option(None, "--as-of")):
        """核验精确标的池身份并按指定日期显示当时成员。"""
        from qrs.data.universe.pit import load_universe, members_as_of

        if reference.count("@") != 1:
            raise typer.BadParameter("需要 universe_id@revision")
        universe = load_universe(get_settings(), *reference.split("@"))
        result = {"manifest": universe.manifest}
        if as_of is not None:
            result["as_of"] = as_of
            result["members"] = members_as_of(universe, as_of)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
