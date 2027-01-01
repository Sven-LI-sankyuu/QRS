"""装配进程管家与本机私有控制口，状态查询始终直接只读单表。"""

import asyncio
import json
import os
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import typer

from qrs.config import Settings, get_settings
from qrs.ops.client import request_control
from qrs.ops.configuration import load_config, require_paths
from qrs.ops.contracts import ServiceRuntimeRow, ServiceSpec
from qrs.ops.store import OpsStore
from qrs.ops.supervisor import Supervisor


def control_specs(request: dict[str, Any]) -> dict[str, ServiceSpec]:
    """进程清单和观察责任按服务身份一一合并，并重新执行全部验证。"""
    duties = dict(request.get("observation_releases", {}))
    specs = {}
    for raw in request.get("specs", []):
        name = raw["service_id"]
        if name in specs:
            raise ValueError("重复的服务控制请求")
        if name in duties:
            if "observation_release" in raw:
                raise ValueError("重复的观察用途声明")
            raw = raw | {"observation_release": duties.pop(name)}
        specs[name] = ServiceSpec.model_validate(raw)
    if duties:
        raise ValueError("观察用途缺少对应服务")
    return specs


async def control(
    supervisor: Supervisor, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """处理本机私有套接字命令，串行执行启停和显式熔断复位。"""
    result: dict[str, Any]
    try:
        request = json.loads(await asyncio.wait_for(reader.readline(), 5))
        action, identity = request["action"], request.get("service_id")
        if action in {"ping", "recover"}:
            from qrs.ops.query import process_identity

            result = {
                "ok": True,
                "pid": os.getpid(),
                "instance": process_identity(os.getpid()),
                "database": str(supervisor.store.path),
            }
            if action == "recover":
                if request.get("instance") != result["instance"]:
                    raise ValueError("接管前管家已变化")
                result["services"] = await supervisor.recover(
                    get_settings(read_only=True), request
                )
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
            writer.close()
            return
        if action not in {"up", "down", "restart"}:
            raise ValueError("未知操作")
        replacements = control_specs(request)
        if identity and identity not in supervisor.specs:
            if action != "up" or identity not in replacements:
                raise ValueError("未登记服务须从显式清单执行 up")
            selected = [replacements[identity]]
        else:
            selected = (
                [supervisor.specs[identity]]
                if identity
                else list(supervisor.specs.values())
            )
        if action != "down" and set(replacements) != {
            spec.service_id for spec in selected
        }:
            raise ValueError("服务配置与显式控制范围不符")
        if (
            action != "down"
            and any(
                s.tier == "trading_stateful"
                for s in [*selected, *replacements.values()]
            )
            and not request.get("confirm_disarmed")
        ):
            raise ValueError("有状态服务须显式确认门禁关闭")
        async with supervisor.control_lock:
            for spec in reversed(selected) if action == "down" else selected:
                if spec.service_id not in supervisor.rows:
                    supervisor.specs[spec.service_id] = spec
                    supervisor.rows[spec.service_id] = ServiceRuntimeRow(
                        spec.service_id, spec.tier
                    )
                row = supervisor.rows[spec.service_id]
                replacement = replacements.get(spec.service_id, spec)
                if action == "up" and row.actual_state in {
                    "running",
                    "starting",
                    "backing_off",
                }:
                    if replacement != spec:
                        raise ValueError("运行中的服务配置已变化，请显式 restart")
                    continue
                previous = row.actual_state
                await supervisor.stop(spec.service_id)
                if action != "down":
                    supervisor.specs[spec.service_id] = replacement
                    row.tier = replacement.tier
                    row.actual_state = previous
                    supervisor.failures[spec.service_id] = []
                    row.restart_count_window, row.desired_state = 0, "running"
                    supervisor.tasks[spec.service_id] = asyncio.create_task(
                        supervisor.watch(replacement)
                    )
        result = {"ok": True}
    except Exception as error:
        result = {"ok": False, "error": str(error)}
    writer.write(json.dumps(result).encode() + b"\n")
    await writer.drain()
    writer.close()


def launch_specs(
    settings: Settings, specs: list[ServiceSpec], service_id: str | None
) -> list[ServiceSpec]:
    """控制请求发出前核对当前清单及观察发布，避免先停旧进程才发现部署已退场。"""
    selected = [s for s in specs if service_id is None or s.service_id == service_id]
    if not selected:
        raise ValueError("当前清单未声明所选服务")
    if not any(s.observation_release for s in selected):
        return selected
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.observation.observation_duty import frozen_observer

    registry = Deployments(settings)
    for spec in selected:
        if not spec.observation_release:
            continue
        if not spec.deployment_id:
            raise ValueError("观察发布缺少部署标识")
        instance = registry.get(spec.deployment_id)
        digest = frozen_observer(settings, instance, spec.observation_release)
        directory = (
            registry.directory(spec.deployment_id) / "frozen" / spec.observation_release
        )
        if spec.command[-3:] != ["observe-release", str(directory), digest]:
            raise ValueError("观察启动参数与登记发布不符")
    return selected


def register_commands(parent: typer.Typer) -> None:
    """注册统一监督、只读状态与显式人工控制命令。"""
    app = typer.Typer(help="常驻进程、分级保活与故障熔断")
    parent.add_typer(app, name="ops")

    @app.command()
    def supervise(
        config: Annotated[Path | None, typer.Option("--config")] = None,
        confirm_disarmed: bool = False,
        standby: bool = False,
        only: Annotated[
            list[str] | None,
            typer.Option(
                "--only", help="仅接管指定服务，可重复传入，其他服务记录保持原样"
            ),
        ] = None,
    ) -> None:
        """启动唯一管家，有状态服务需明确确认门禁已关闭。"""
        specs, database, runtime = load_config(
            config or get_settings().config_root / "ops/services.yaml"
        )
        if only:
            selected = set(only)
            unknown = selected.difference(spec.service_id for spec in specs)
            if unknown:
                raise typer.BadParameter(
                    "清单未声明服务 " + ", ".join(sorted(unknown)), param_hint="--only"
                )
            specs = [spec for spec in specs if spec.service_id in selected]
        if standby:
            specs = []
        elif confirm_disarmed and any(spec.observation_release for spec in specs):
            launch_specs(get_settings(read_only=True), specs, None)
        supervisor = Supervisor(specs, database, runtime)
        supervisor.on_control = partial(control, supervisor)
        asyncio.run(supervisor.run(confirm_disarmed))

    @app.command()
    def availability(role: str) -> None:
        """供站外固定命令读取最小信号。"""
        from qrs.ops.query import available

        if not available(get_settings(read_only=True), role):
            raise typer.Exit(2)
        typer.echo("OK")

    @app.command()
    def recover(
        apply: bool = typer.Option(False, "--apply"),
        only: Annotated[list[str] | None, typer.Option("--only")] = None,
        authorized: Annotated[list[str] | None, typer.Option("--authorized")] = None,
        confirm_disarmed: bool = False,
    ) -> None:
        """默认只读盘点。仅在核实原授权、资源交接和禁单后逐项传入 --authorized。"""
        from qrs.ops.recovery import recover_services

        report = asyncio.run(
            recover_services(
                get_settings(read_only=True),
                only or [],
                authorized or [],
                confirm_disarmed,
                apply,
            )
        )
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
        if apply and report["partial"]:
            raise typer.Exit(3)

    @app.command()
    def status(
        json_output: bool = typer.Option(False, "--json"), config: Path | None = None
    ) -> None:
        """只读展示全部服务的存活、健康、重启次数和最近错误。"""
        from qrs.ops.query import service_rows

        active_config = config or get_settings().config_root / "ops/services.yaml"
        services, database, _ = load_config(active_config)
        specs = {spec.service_id: spec for spec in services}
        rows = service_rows(OpsStore.read(database), specs)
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
        specs, _, runtime = load_config(active_config)
        selected = (
            [] if action == "down" else launch_specs(get_settings(), specs, service_id)
        )
        for spec in selected:
            require_paths(spec)
        if action == "restart":
            from qrs.ops.web_check import check_web_release

            check_web_release(specs, service_id)
        result = asyncio.run(
            request_control(
                runtime,
                {
                    "action": action,
                    "service_id": service_id,
                    "confirm_disarmed": confirm_disarmed,
                    "specs": [
                        s.model_dump(mode="json", exclude={"observation_release"})
                        for s in selected
                    ],
                    "observation_releases": {
                        s.service_id: s.observation_release
                        for s in selected
                        if s.observation_release
                    },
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
