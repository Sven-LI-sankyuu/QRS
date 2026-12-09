"""提供代理能力的脱敏只读发现入口。"""

import json
from typing import Annotated

import typer

from qrs.config import get_settings
from qrs.data.transport.proxy_registry import network_status


def register_commands(parent: typer.Typer):
    """挂载独立命令组，不访问代理控制器或更改系统环境。"""
    app = typer.Typer(help="可选网络代理发现")
    parent.add_typer(app, name="network")

    @app.command("status")
    def status(json_output: Annotated[bool, typer.Option("--json")] = False):
        """报告档案、端口连通性与供应商绑定。"""
        report = network_status(get_settings())
        typer.echo(
            json.dumps(report, ensure_ascii=False, indent=2)
            if json_output
            else f"代理状态：{report['status']}；档案 {len(report['profiles'])}"
        )
        if report["status"] == "invalid_configuration":
            raise typer.Exit(2)
