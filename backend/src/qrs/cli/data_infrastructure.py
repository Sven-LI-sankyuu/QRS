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

    @demo.command("stage3")
    def stage3(with_lightgbm: bool = True):
        """先登记再执行滚动预测和PIT组合，保存正式Run及派生Factor。"""
        from qrs.experiment.research.portfolio_cases import run_stage3_cases

        typer.echo(
            json.dumps(
                run_stage3_cases(get_settings(), include_lightgbm=with_lightgbm),
                ensure_ascii=False,
                indent=2,
            )
        )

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
