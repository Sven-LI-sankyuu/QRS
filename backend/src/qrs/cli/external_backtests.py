"""为标准外部回测提供只读校验、导入和补录命令，向操作员输出分级回执。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer

from qrs.config import get_settings
from qrs.experiment.artifacts.external_bundle import (
    attach_external_observations,
    check_external_import,
    import_external_bundle,
)
from qrs.experiment.definition.index import Registry


def _result(action: Callable[[], dict[str, Any]]) -> None:
    """核心证据错误退出 2，非核心缺口写标准错误，标准输出保留机器可读回执。"""
    try:
        result = action()
    except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as error:
        typer.echo(f"外部回测验收失败：{error}", err=True)
        raise typer.Exit(2) from error
    for issue in result.get("warnings", []):
        typer.echo(f"警告 [{issue['code']}]：{issue['reason']}", err=True)
    typer.echo(
        json.dumps(
            result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False
        )
    )


def register_commands(run: typer.Typer, experiment: typer.Typer) -> None:
    """在实验命名空间冻结事前计划，在运行命名空间接收执行证据。"""

    @experiment.command("register-plan")
    def register(plan: Path) -> None:
        """核对已有策略，登记尚未执行的外部实验，返回正式实验编号。"""
        from qrs.experiment.artifacts.external_registration import (
            register_external_experiment,
        )

        settings = get_settings()
        _result(
            lambda: register_external_experiment(
                settings,
                Registry(settings),
                json.loads(plan.read_text(encoding="utf-8")),
                plan_path=plan,
            )
        )

    @run.command("verify-bundle")
    def verify(
        bundle: Path, experiment_id: str | None = typer.Option(None, "--experiment-id")
    ) -> None:
        """核对标准包、本地策略参数与原件，输出证据等级及缺口。"""
        _result(
            lambda: check_external_import(
                get_settings(), bundle, experiment_id=experiment_id
            )
        )

    @run.command("ingest-bundle")
    def publish(
        bundle: Path,
        experiment_id: str | None = typer.Option(
            None, "--experiment-id", help="把真实结果绑定到事前登记的实验"
        ),
        allow_trades_only: bool = typer.Option(
            False, "--allow-trades-only", help="显式保存仅成交证据，日终指标待补录"
        ),
    ) -> None:
        """默认要求核对完整日终账户，再按原生身份和摘要登记结果。"""
        settings = get_settings()
        _result(
            lambda: import_external_bundle(
                settings,
                Registry(settings),
                bundle,
                allow_trades_only=allow_trades_only,
                experiment_id=experiment_id,
            )
        )

    @run.command("attach-observations")
    def attach(run_id: str, bundle: Path) -> None:
        """核对同一运行的原始证据后，追加完整日终观测。"""
        settings = get_settings()
        _result(
            lambda: attach_external_observations(
                settings, Registry(settings), run_id, bundle
            )
        )
