"""将 IBKR 只读采集、持仓对账和离线预览挂载到既有 trade 命名空间。"""

from __future__ import annotations

import importlib.metadata
import json
import shutil
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from dotenv import load_dotenv
from pydantic import ValidationError

from qrs.brokers.accounts.environment import TradingEnvironment
from qrs.config import get_settings
from qrs.deployment.runtime.events import reconcile_positions
from qrs.io import read_json, read_yaml


def _output(value: object) -> None:
    """输出可直接审计的 JSON。"""
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _run(operation: Callable[[], object]) -> None:
    """将可预期失败转换为脱敏 JSON 和非零退出码。"""
    try:
        _output(operation())
    except (ValueError, RuntimeError, OSError, KeyError, ImportError) as exc:
        if isinstance(exc, ValidationError):
            detail: Any = exc.errors(include_input=False, include_context=False)
        elif isinstance(exc, KeyError):
            detail = "券商快照或配置缺少必需字段"
        else:
            detail = str(exc)
        _output(
            {
                "status": "failed",
                "state": "DISARMED",
                "error_type": type(exc).__name__,
                "detail": detail,
            }
        )
        raise typer.Exit(1) from None


def _environment(env_file: Path | None) -> None:
    """仅在显式指定时加载环境文件，避免无意读取研究环境秘密。"""
    if env_file is not None:
        if not env_file.is_file():
            raise ValueError("指定环境文件不存在")
        load_dotenv(env_file, override=True)


def register_commands(app: typer.Typer) -> None:
    """复用主 CLI 的 broker 对象，领域模块保持不依赖入口。"""
    from .ibkr_statements import register_commands as register_statement_commands

    register_statement_commands(app)

    @app.command("direct")
    def direct(account: str, message: str):
        """向已连接的实际账户投递 JSON 指令或查询 status、inventory。"""
        from qrs.brokers.accounts.control import call

        reply = call(
            account,
            json.loads(message) if message.startswith("{") else {"action": message},
        )
        _output(reply)
        if not reply["ok"]:
            raise typer.Exit(1)

    @app.command("serve-account")
    def serve_account(profile: Path, claim: bool = False, with_strategy: bool = False):
        """加载私有账户档案，持锁启动独立账户入口，默认停单。"""
        from qrs.brokers.accounts.control import serve

        def attach(control, header):
            """只有显式开放模拟策略且实际接入时才导入部署模块。"""
            from qrs.deployment.runtime.attached import attach as attach_release

            return attach_release(control, header)

        serve(profile, claim, attach=attach if with_strategy else None)

    @app.command("preflight")
    def preflight() -> None:
        """检查本机依赖与登录工具，不连接账户。"""
        root = get_settings().runtime_root / "ibkr"
        dependencies: dict[str, str | None] = {}
        for name in ("vnpy", "vnpy_ib", "ibapi"):
            try:
                dependencies[name] = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                dependencies[name] = None
        tools = {
            name: shutil.which(name)
            or (
                str(root / "sysroot/usr/bin" / name)
                if (root / "sysroot/usr/bin" / name).is_file()
                else None
            )
            for name in ("Xvfb", "x11vnc", "xauth", "xdpyinfo", "proot")
        }
        gateway = root / "gateway/ibgateway"
        ready = all(dependencies.values()) and all(tools.values()) and gateway.is_file()
        _output(
            {
                "status": "ready_for_login" if ready else "missing_prerequisites",
                "state": "DISARMED",
                "python": sys.executable,
                "dependencies": dependencies,
                "tools": tools,
                "gateway": str(gateway) if gateway.is_file() else None,
                "scope": "files_and_packages_only",
            }
        )
        if not ready:
            raise typer.Exit(1)

    @app.command("connection-create")
    def connection_create(config: Path) -> None:
        """登记无秘密的连接档案，不登录、不连接券商。"""

        def operation() -> object:
            """严格校验账户连接、共享资源和客户号。"""
            from qrs.brokers.adapters.ibkr.connection_profiles import (
                ConnectionProfiles,
                IbkrConnectionProfile,
            )

            return (
                ConnectionProfiles()
                .create(IbkrConnectionProfile.model_validate(read_yaml(config)))
                .model_dump(mode="json")
            )

        _run(operation)

    @app.command("connection-list")
    def connection_list() -> None:
        """只读列出连接档案，账户号码和登录凭据不进入输出。"""

        def operation() -> object:
            """读取已经提交的档案。"""
            from qrs.brokers.adapters.ibkr.connection_profiles import (
                ConnectionProfiles,
            )

            return [
                value.model_dump(mode="json") for value in ConnectionProfiles().all()
            ]

        _run(operation)

    @app.command("review-paper-quote")
    def review_quote(
        profile: str,
        connection: str,
        client_id: int,
        request: int,
        instrument_id: str,
        checked_at: str,
        evidence: Path,
        conflict_cleared: bool = False,
        entitlement_verified: bool = False,
    ) -> None:
        """为已核实的模拟行情 10197 留存一次试订依据。无网关登录和交易权限变更。"""

        def operation() -> object:
            """按登记的模拟账户和被拒的行情连接记录，只返回登记结果。"""
            from qrs.brokers.adapters.ibkr.connection_profiles import ConnectionProfiles
            from qrs.brokers.adapters.ibkr.persistence import review_paper_quote

            item = ConnectionProfiles().get(profile)
            if item.environment.value != "paper" or item.login_mode != "independent":
                raise PermissionError("仅支持独立模拟网关复核")
            return review_paper_quote(
                item,
                connection=connection,
                client_id=client_id,
                request=request,
                instrument_id=instrument_id,
                checked_at=datetime.fromisoformat(checked_at),
                evidence=evidence,
                conflict_cleared=conflict_cleared,
                entitlement_verified=entitlement_verified,
            )

        _run(operation)

    @app.command("connection-check")
    def connection_check(profile: str, env_file: Path | None = None) -> None:
        """只验证档案与账户环境身份，不建立网络连接。"""

        def operation() -> object:
            """加载显式环境文件并返回脱敏身份。"""
            from qrs.brokers.adapters.ibkr.connection_profiles import (
                ConnectionProfiles,
            )

            _environment(env_file)
            value = ConnectionProfiles().get(profile)
            value.connection()
            return {
                "status": "configuration_verified",
                "state": "DISARMED",
                "scope": "configuration_only",
                **value.model_dump(mode="json"),
            }

        _run(operation)

    @app.command("connection-identify")
    def connection_identify(
        profile: str,
        env_output: Path | None = None,
        timeout: float = typer.Option(20, min=1, max=300),
    ) -> None:
        """仅握手并核对账户摘要，可生成私有账户路由文件，不执行登录或下单。"""

        def operation() -> object:
            """核对已登录网关；未认证或摘要不符时保持失败。"""
            from qrs.brokers.adapters.ibkr.broker import identify_profile_account

            return identify_profile_account(profile, timeout, env_output)

        _run(operation)

    @app.command("snapshot")
    def snapshot(
        mode: Annotated[TradingEnvironment, typer.Option()],
        env_file: Path | None = None,
        timeout: float = typer.Option(30, min=1, max=300),
        profile: str | None = None,
    ) -> None:
        """读取并保存账户、持仓、未完成订单和成交；始终禁止下单。"""

        def operation() -> object:
            """解析环境并采集指定账户。"""
            from qrs.brokers.adapters.ibkr.broker import collect_snapshot

            _environment(env_file)
            return collect_snapshot(mode, timeout, profile)

        _run(operation)

    @app.command("reconcile")
    def reconcile(snapshot: Path, expected: Path) -> None:
        """以 conId 为键比较显式本地持仓与账户快照，不改变交易权限。"""

        def operation() -> object:
            """验证快照合同并对账，缺省持仓按零比较。"""
            fact = read_json(snapshot)
            if fact.get("schema_version") != "ibkr-snapshot-1.0":
                raise ValueError("不支持的快照 Schema")
            positions = {}
            for row in fact["positions"]:
                key = str(row["contract"]["conId"])
                if key in positions:
                    raise ValueError("快照含重复 conId")
                positions[key] = row["quantity"]
            result = reconcile_positions(read_json(expected), positions)
            return {
                "status": "reconciled",
                "state": "DISARMED",
                "positions": result,
                "snapshot": str(snapshot),
                "account_digest": fact["account_digest"],
            }

        _run(operation)

    @app.command("preview")
    def preview(config: Path, snapshot: Path) -> None:
        """从显式策略目标与券商快照产生美股现金多头预览。"""

        def operation() -> object:
            """严格解析完整请求，再按当前 UTC 时间检查所有时效。"""
            from qrs.brokers.adapters.ibkr.preview import (
                PreviewRequest,
                preview_targets,
            )

            request = PreviewRequest.model_validate(read_yaml(config))
            return preview_targets(request, read_json(snapshot), datetime.now(UTC))

        _run(operation)

    @app.command("market-probe")
    def market_probe(
        mode: Annotated[TradingEnvironment, typer.Option()],
        env_file: Path | None = None,
        data_type: int = typer.Option(1, min=1, max=4),
        seconds: float = typer.Option(10, min=1, max=30),
    ) -> None:
        """检查美股、指数和外汇代表性行情，逐项显示权限与实际报价类型。"""

        def operation() -> object:
            """加载指定环境并保存诊断结果。"""
            from qrs.brokers.adapters.ibkr.market import probe_market

            _environment(env_file)
            return probe_market(mode, data_type, seconds)

        _run(operation)
