"""装配进程管家与本机私有控制口，状态查询始终直接只读单表。"""

import asyncio
import json
import sys
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import typer

from qrs.config import get_settings
from qrs.io import read_yaml
from qrs.ops.client import request_control
from qrs.ops.contracts import ServiceSpec
from qrs.ops.store import OpsStore
from qrs.ops.supervisor import Supervisor


async def control(
    supervisor: Supervisor, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """处理本机私有套接字命令，串行执行启停和显式熔断复位。"""
    result: dict[str, Any]
    try:
        request = json.loads(await asyncio.wait_for(reader.readline(), 5))
        action, identity = request["action"], request.get("service_id")
        if action == "ping":
            writer.write(b'{"ok":true}\n')
            await writer.drain()
            writer.close()
            return
        if action not in {"up", "down", "restart"}:
            raise ValueError("未知操作")
        selected = (
            [supervisor.specs[identity]]
            if identity
            else list(supervisor.specs.values())
        )
        if (
            action != "down"
            and any(s.tier == "trading_stateful" for s in selected)
            and not request.get("confirm_disarmed")
        ):
            raise ValueError("有状态服务须显式确认门禁关闭")
        async with supervisor.control_lock:
            for spec in reversed(selected) if action == "down" else selected:
                row = supervisor.rows[spec.service_id]
                if action == "up" and row.actual_state in {
                    "running",
                    "starting",
                    "backing_off",
                }:
                    continue
                previous = row.actual_state
                await supervisor.stop(spec.service_id)
                if action != "down":
                    row.actual_state = previous
                    supervisor.failures[spec.service_id] = []
                    row.restart_count_window, row.desired_state = 0, "running"
                    supervisor.tasks[spec.service_id] = asyncio.create_task(
                        supervisor.watch(spec)
                    )
        result = {"ok": True}
    except Exception as error:
        result = {"ok": False, "error": str(error)}
    writer.write(json.dumps(result).encode() + b"\n")
    await writer.drain()
    writer.close()


def load_config(path: Path) -> tuple[list[ServiceSpec], Path, Path]:
    """只展开清单声明的工作区占位符，命令保持参数数组。"""
    config = read_yaml(path)
    if set(config) - {
        "root",
        "database",
        "runtime",
        "services",
        "deployment_manifests",
    }:
        raise ValueError("进程清单包含未声明字段")
    root = (path.resolve().parent / config["root"]).resolve()

    settings = get_settings()
    runtime_root = settings.runtime_root

    def expand(value: Any) -> Any:
        """递归展开两个固定路径，不执行 shell 或环境表达式。"""
        if isinstance(value, str):
            return (
                value.replace("{runtime}", str(runtime_root))
                .replace("{root}", str(root))
                .replace("{storage}", str(settings.storage_root))
                .replace("{workspace}", str(settings.workspace_root or root))
                .replace("{python}", sys.executable)
            )
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        return value

    specs = [ServiceSpec.model_validate(expand(item)) for item in config["services"]]
    from qrs.data.transport.proxy_registry import managed_proxy_services
    from qrs.deployment.definition.manifest import manifest_services

    paths = [
        (path.parent / expand(item)).resolve()
        for item in config.get("deployment_manifests", [])
    ]
    specs.extend(manifest_services(paths, settings))
    specs.extend(managed_proxy_services(settings))
    if len({spec.service_id for spec in specs}) != len(specs):
        raise ValueError("可选服务与现有服务标识冲突")
    for spec in specs:
        if not Path(spec.cwd).is_dir():
            raise ValueError(f"服务工作目录不存在：{spec.service_id}")
        if spec.env_file and not Path(spec.env_file).is_file():
            raise ValueError(f"服务环境文件不存在：{spec.service_id}")
    return specs, Path(expand(config["database"])), Path(expand(config["runtime"]))


def register_commands(parent: typer.Typer) -> None:
    """注册统一监督、只读状态与显式人工控制命令。"""
    app = typer.Typer(help="常驻进程、分级保活与故障熔断")
    parent.add_typer(app, name="ops")

    @app.command()
    def supervise(
        config: Annotated[Path | None, typer.Option("--config")] = None,
        confirm_disarmed: bool = False,
    ) -> None:
        """启动唯一管家，有状态服务需明确确认门禁已关闭。"""
        specs, database, runtime = load_config(
            config or get_settings().config_root / "ops/services.yaml"
        )
        from qrs.ops.notifications import emit_service_edge

        supervisor = Supervisor(
            specs,
            database,
            runtime,
            partial(
                emit_service_edge,
                specs={spec.service_id: spec for spec in specs},
                runtime=runtime,
            ),
        )
        supervisor.on_control = partial(control, supervisor)
        asyncio.run(supervisor.run(confirm_disarmed))

    @app.command()
    def status(
        json_output: bool = typer.Option(False, "--json"), config: Path | None = None
    ) -> None:
        """只读展示全部服务的存活、健康、重启次数和最近错误。"""
        database = (
            load_config(config)[1] if config else get_settings().storage_root / "ops.db"
        )
        active_config = config or get_settings().config_root / "ops/services.yaml"
        identities = {spec.service_id for spec in load_config(active_config)[0]}
        rows = [
            row for row in OpsStore.read(database) if row["service_id"] in identities
        ]
        if json_output:
            typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        from rich.console import Console
        from rich.table import Table

        table = Table("服务", "级别", "状态", "PID", "最近健康", "窗口故障次数", "错误")
        for row in rows:
            table.add_row(
                *[
                    str(row[key]) if row[key] is not None else "—"
                    for key in (
                        "service_id",
                        "tier",
                        "actual_state",
                        "pid",
                        "last_health_ok_at",
                        "restart_count_window",
                        "last_error_summary",
                    )
                ]
            )
        Console().print(table)

    def send_control(
        action: str, service_id: str | None, confirm_disarmed: bool, config: Path | None
    ) -> None:
        """显式控制服务；未运行管家时忠实返回连接错误。"""
        active_config = config or get_settings().config_root / "ops/services.yaml"
        runtime = load_config(active_config)[2]
        result = asyncio.run(
            request_control(
                runtime,
                {
                    "action": action,
                    "service_id": service_id,
                    "confirm_disarmed": confirm_disarmed,
                },
            )
        )
        typer.echo(json.dumps(result, ensure_ascii=False))

    @app.command()
    def up(
        service_id: str | None = typer.Argument(None),
        confirm_disarmed: bool = False,
        config: Path | None = None,
    ) -> None:
        """拉起服务，锁态须显式复位且有状态服务须确认停单。"""
        send_control("up", service_id, confirm_disarmed, config)

    @app.command()
    def down(
        service_id: str | None = typer.Argument(None), config: Path | None = None
    ) -> None:
        """按依赖逆序停止指定或全部服务。"""
        send_control("down", service_id, False, config)

    @app.command()
    def restart(
        service_id: str | None = typer.Argument(None),
        confirm_disarmed: bool = False,
        config: Path | None = None,
    ) -> None:
        """人工清除熔断并重新拉起，有状态服务先强制停单。"""
        send_control("restart", service_id, confirm_disarmed, config)
