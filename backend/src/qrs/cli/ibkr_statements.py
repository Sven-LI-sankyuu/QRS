"""为 Paper 活动报表提供配置状态、官方只读下载和本地原文投递命令。

命令只归档报表，不写账户账本。输出仅含摘要、期间与私有归档定位，秘密从本地
0600 配置文件读取；尚未配置与真实权限核验各自保持独立状态。
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal

import typer

from qrs.brokers.adapters.ibkr.ibkr_statements import (
    deliver_statement,
    fetch_statement,
    statement_status,
)


def _output(value: dict[str, Any]) -> None:
    """防止自定义路径中的账户号码出现在公开 CLI 输出。"""
    text = json.dumps(value, ensure_ascii=False, indent=2)
    typer.echo(
        re.sub(
            r"(?<![A-Za-z0-9])(?:DU|U)[A-Za-z0-9]{5,}(?![A-Za-z0-9])", "[ACCOUNT]", text
        )
    )


def register_commands(app: typer.Typer) -> None:
    """把只读报表命令注册到broker 命名空间。"""

    @app.command("statement-updates")
    def statement_updates(
        deployment_id: str, enabled: bool = typer.Option(..., "--enable/--disable")
    ) -> None:
        """只控制指定账户的报表更新，不改变订单权限或删除历史。"""
        from qrs.config import get_settings
        from qrs.deployment.observation.statement_sync import set_statement_updates

        _invoke(
            lambda: _output(
                set_statement_updates(get_settings(), deployment_id, enabled)
            )
        )

    @app.command("statement-sync")
    def sync_statement(deployment_id: str, force: bool = False) -> None:
        """执行一次账户增量同步；--force明确重新核验最新报告日并重试阻塞。"""
        from qrs.config import get_settings
        from qrs.deployment.observation.statement_sync import sync_once

        def operation() -> None:
            """只输出同步状态与原件摘要，失败以非零退出。"""
            value = sync_once(get_settings(), deployment_id, force=force)
            _output(value)
            if value["status"] in {"blocked", "retry_wait"}:
                raise typer.Exit(1)

        _invoke(operation)

    @app.command("statement-check")
    def check_statement(xml_file: Path, account_digest: str) -> None:
        """只读核对官方报表的账户、原币现金、净值与持仓分项。"""
        from qrs.brokers.adapters.ibkr.flex_account import account_statement

        def operation() -> None:
            """只输出审核摘要，原始个人资料留在私有原件中。"""
            result = account_statement(xml_file.read_bytes(), account_digest)
            _output(
                {
                    key: result[key]
                    for key in [
                        "account_digest",
                        "environment",
                        "fromDate",
                        "toDate",
                        "currency",
                        "statement_sha256",
                        "cash_audit",
                        "recurring_count",
                    ]
                }
                | {
                    "status": "validated_statement",
                    "ledger_modified": False,
                    "orders_modified": False,
                }
            )

        _invoke(operation)

    @app.command("statement-import")
    def import_statement(deployment_id: str, xml_file: Path) -> None:
        """将已归档报表发布到明确登记的部署账户，不创建执行或交易授权。"""
        from qrs.config import get_settings
        from qrs.deployment.definition.deployment_registry import Deployments
        from qrs.deployment.observation.statement_observation import publish_statement
        from qrs.deployment.observation.statement_sources import (
            publish_statement_source,
        )

        def operation() -> None:
            """纯报表部署沿用发布入口，执行部署由既有观察写者消费原件引用。"""
            settings = get_settings()
            instance = Deployments(settings).get(deployment_id)
            publish = (
                publish_statement
                if instance.metadata.get("observation_source") == "statement"
                else publish_statement_source
            )
            _output(publish(settings, deployment_id, xml_file))

        _invoke(operation)

    @app.command("statement-status")
    def status(
        config: Path | None = None,
        environment: Literal["paper", "live"] = "paper",
        profile: str | None = None,
        account_digest: str | None = None,
    ) -> None:
        """只检查本地 Flex 字段存在性，不连接券商。"""
        _invoke(
            lambda: _output(
                statement_status(config, environment, profile, account_digest)
            )
        )

    @app.command("statement-fetch")
    def fetch(
        from_date: str,
        to_date: str,
        config: Path | None = None,
        archive_root: Path | None = None,
        max_requests: int = typer.Option(12, min=1, max=20),
        refresh: bool = False,
        environment: Literal["paper", "live"] = "paper",
        profile: str | None = None,
        account_digest: str | None = None,
    ) -> None:
        """有界下载已结束日期的官方 Activity Flex XML，默认复用已核验结果。"""

        def operation() -> object:
            """解析显式期间，只返回脱敏后的原始报表定位。"""
            value = fetch_statement(
                date.fromisoformat(from_date),
                date.fromisoformat(to_date),
                config,
                archive_root,
                max_requests=max_requests,
                refresh=refresh,
                environment=environment,
                profile_id=profile,
                expected_account_digest=account_digest,
            )
            _output({"status": "archived", "orders_enabled": False, **value})
            return None

        _invoke(operation)

    @app.command("statement-audit")
    def audit(
        xml_file: Path, snapshot_file: Path, account_digest: str, calendar: str = "XNYS"
    ) -> None:
        """将官方期末报表与同账户、同一时点的网关快照独立核对。"""
        from decimal import Decimal

        from qrs.brokers.adapters.ibkr.flex_account import audit_snapshot

        def operation() -> None:
            """核对完整持仓、原币现金及净值；差异保留非零退出码。"""
            report = audit_snapshot(
                xml_file.read_bytes(),
                json.loads(snapshot_file.read_bytes(), parse_float=Decimal),
                account_digest,
                calendar,
            )
            _output(report)
            if report["differences"]:
                raise typer.Exit(1)

        _invoke(operation)

    @app.command("statement-deliver")
    def deliver(
        xml_file: Path,
        account_digest: str,
        archive_root: Path | None = None,
        environment: Literal["paper", "live"] = "paper",
    ) -> None:
        """校验并归档本地官方 XML；不要求令牌，也不消费账户分录。"""

        def operation() -> object:
            """校验明确的 Paper 账户归属，并原子保存原始字节。"""
            _output(
                {
                    "status": "archived",
                    "orders_enabled": False,
                    **deliver_statement(
                        xml_file, account_digest, archive_root, environment=environment
                    ),
                }
            )
            return None

        _invoke(operation)


def _invoke(operation: Any) -> None:
    """统一捕获失败并省略可能包含本机敏感路径的底层异常。"""
    try:
        operation()
    except typer.Exit:
        raise
    except (ValueError, RuntimeError, OSError) as exc:
        detail = (
            str(exc)
            if isinstance(exc, (ValueError, RuntimeError, TimeoutError))
            else "本地私有配置或归档文件访问失败"
        )
        _output(
            {
                "status": "failed",
                "orders_enabled": False,
                "error_type": type(exc).__name__,
                "detail": detail,
            }
        )
        raise typer.Exit(1) from None
