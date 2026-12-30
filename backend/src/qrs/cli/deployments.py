"""提供 Deployment 的显式创建、归属、生命周期及只读观察命令。"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import typer

from qrs.config import get_settings
from qrs.io import read_yaml


def output(value: object) -> None:
    """输出脱敏、严格 JSON。"""
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def _run_handoff(
    directory: Path,
    expected: str,
    operation: Literal["stopped_activation", "startup_recovery"],
    **payload,
) -> None:
    """仅从同一登记的完整冻结目录加载交接入口，不混用当前工作树里的策略。"""
    import getpass
    import os
    import subprocess
    import sys

    from qrs.deployment.releases.releases import verify_release
    from qrs.io import read_json

    settings = get_settings()
    release = directory.resolve()
    meta = verify_release(release, expected)
    root = settings.storage_root / "deployments" / meta["deployment_id"]
    if (
        release != root / "release_bundles" / meta["release_id"]
        or read_json(root / "releases" / (meta["release_id"] + ".json"))["sha256"]
        != expected
    ):
        raise typer.BadParameter("交接目录与原发布登记不符")
    source = release / "backend/src"
    env = dict(
        os.environ,
        PYTHONPATH=str(source),
        PYTHONDONTWRITEBYTECODE="1",
        QRS_RELEASE_ROOT=str(release),
        QRS_PLUGIN_PATHS="",
        QRS_STORAGE_ROOT=str(settings.storage_root),
        QRS_RUNTIME_ROOT=str(settings.runtime_root),
    )
    if settings.workspace_root:
        env["QRS_WORKSPACE"] = str(settings.workspace_root)
    env.pop("QRS_FROZEN_PLUGIN_SNAPSHOT", None)
    subprocess.run(
        [sys.executable, "-m", f"qrs.deployment.controls.{operation}"],
        input=json.dumps(dict(operator=getpass.getuser(), **payload)),
        check=True,
        text=True,
        cwd=source,
        env=env,
    )


def register_commands(app: typer.Typer) -> None:
    """注册实例控制面，生命周期操作始终不会调用券商。"""

    @app.command("maturity")
    def assessment(
        deployment_id: str,
        action: Literal[
            "status", "observe", "promote", "development", "withdraw"
        ] = "status",
        release: str | None = None,
        operator: str | None = None,
        criteria: Path | None = None,
        proof: Path | None = None,
    ):
        """核实自动策略的观察依据。变更只影响自动版本准入。"""
        from qrs.deployment.releases.maturity import maturity

        output(
            maturity(
                get_settings(),
                deployment_id,
                action,
                release=release,
                operator=operator,
                criteria=read_yaml(criteria) if criteria else None,
                proof=proof,
            )
        )

    @app.command("readiness")
    def readiness(deployment_id: str) -> None:
        """只读核对声明的时段、输入、执行发布及账户状态。"""
        from qrs.deployment.query.trading_status import TradingStatusQuery

        status = TradingStatusQuery(get_settings()).status(deployment_id)
        output(status.get("readiness", {"phase": "unconfigured"}))

    @app.command("shadow-diff")
    def shadow_diff(
        deployment_id: str,
        start: datetime | None = None,
        end: datetime | None = None,
        as_json: bool = typer.Option(False, "--json"),
    ) -> None:
        """读取该部署已冻结的受控重放归因；缺少反事实证据明确不可判定。"""
        from qrs.deployment.observation.shadow_diff import deployment_shadow_report

        report = deployment_shadow_report(
            get_settings(), deployment_id, start=start, end=end
        )
        if as_json:
            output(report)
        else:
            typer.echo(json.dumps(report, ensure_ascii=False, indent=2))

    @app.command("halt")
    def halt(
        deployment_id: str,
        reason: Annotated[str, typer.Option()],
        cancel_open_orders: bool = False,
        manifest: Annotated[Path | None, typer.Option()] = None,
    ) -> None:
        """先持久停单；可选撤单须显式提供同身份清单。"""
        import getpass

        from qrs.deployment.controls.kill_switch import deployment_kill_switch

        settings = get_settings()
        from datetime import UTC, timedelta
        from uuid import uuid4

        from qrs.brokers.accounts.control import call, endpoint
        from qrs.deployment.definition.deployment_registry import Deployments

        instance = Deployments(settings).get(deployment_id)
        key = instance.environment + "-" + instance.account_digest
        command = "halt-" + uuid4().hex
        if Path(endpoint(key)).is_socket():
            try:
                reply = call(
                    key,
                    dict(
                        action="halt",
                        id=command,
                        reason=reason,
                        deadline=(
                            datetime.now(UTC) + timedelta(seconds=30)
                        ).isoformat(),
                    ),
                )
            except OSError:
                reply = None
            if reply and reply.get("ok"):
                output(reply)
                return
            deployment_kill_switch(settings, deployment_id).halt(
                reason, operator=getpass.getuser(), explicit=True
            )
            raise typer.BadParameter(
                f"账户停单已登记，发送端未确认，请核实原生客户端和指令 {command}"
            )
        switch = deployment_kill_switch(settings, deployment_id)
        state = switch.halt(reason, operator=getpass.getuser(), explicit=True)
        output(state.model_dump(mode="json"))
        if cancel_open_orders:
            from qrs.deployment.definition.manifest import (
                find_deployment_manifest,
                load_deployment_manifest,
            )
            from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

            config = load_deployment_manifest(
                manifest or find_deployment_manifest(settings, deployment_id)
            )
            if config.deployment_id != deployment_id:
                raise typer.BadParameter("撤单清单与部署身份不符；停单保持锁定")
            BrokerDeploymentSession(settings, config).cancel_working_orders()

    @app.command("reconcile-cancellation")
    def reconcile_cancellation(
        manifest: Path, order_id: str, client_id: str | None = None
    ):
        """只读核对原撤单终态，结清未知记录后仍保持账户停单。"""
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

        config = load_deployment_manifest(manifest)
        if (
            not config.observation_only
            or config.execution_policy.allow_order_submission
        ):
            raise ValueError("核对撤单需要同账户的只读清单")
        session = BrokerDeploymentSession(get_settings(), config)
        try:
            session.connect()
            output(
                session.reconcile_cancellation(
                    order_id, client_id=client_id
                ).model_dump(mode="json")
            )
        finally:
            session.disconnect()

    @app.command("reconcile-submission")
    def reconcile_submission(manifest: Path, client_order_id: str):
        """用只读连接核对原订单回执，保留人工停单与当前生命周期。"""
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

        config = load_deployment_manifest(manifest)
        if (
            not config.observation_only
            or config.execution_policy.allow_order_submission
        ):
            raise ValueError("核对原单需要同账户的只读清单")
        session = BrokerDeploymentSession(get_settings(), config)
        try:
            session.connect()
            output(
                session.reconcile_submission(client_order_id).model_dump(mode="json")
            )
        finally:
            session.disconnect()

    @app.command("resume")
    def resume(
        deployment_id: str, confirm: bool = False, session_guard: Path | None = None
    ) -> None:
        """人工清除账户停单锁，运行器仍须独立授权。"""
        import getpass

        from qrs.deployment.controls.kill_switch import deployment_kill_switch

        if not confirm:
            raise typer.BadParameter("恢复账户停单锁必须指定 --confirm")
        if session_guard is not None:
            from qrs.deployment.controls.kill_switch import resume_paper_session

            output(
                resume_paper_session(
                    get_settings(), deployment_id, session_guard, getpass.getuser()
                )
            )
            return
        output(
            deployment_kill_switch(get_settings(), deployment_id)
            .resume(confirm=True, operator=getpass.getuser())
            .model_dump(mode="json")
        )

    @app.command("kill-switch-status")
    def kill_switch_status(deployment_id: str) -> None:
        """读取跨运行版本持久化的账户停单状态。"""
        from qrs.deployment.controls.kill_switch import deployment_kill_switch

        output(
            deployment_kill_switch(get_settings(), deployment_id)
            .status()
            .model_dump(mode="json")
        )

    @app.command("validate-manifest")
    def validate_manifest(path: Path) -> None:
        """校验统一清单，输出身份和券商类型，凭据参数不进入输出。"""
        from qrs.deployment.definition.manifest import load_deployment_manifest

        manifest = load_deployment_manifest(path)
        output(
            dict(
                deployment_id=manifest.deployment_id,
                strategy_id=manifest.strategy_id,
                release_id=manifest.release_id,
                broker_kind=manifest.broker.kind,
                environment=manifest.environment,
                observation_only=manifest.observation_only,
            )
        )

    @app.command("build-review-index")
    def build_review_index(
        deployment_id: str, revision: int | None = None, rebuild: bool = False
    ) -> None:
        """从固定观察显式重建只读复盘工件，不连券商、不改变观察或交易发布。"""
        from qrs.deployment.observation.observation_contracts import generation_access
        from qrs.deployment.observation.review_index import build_review_index as build
        from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

        query = DeploymentHistoryQuery(get_settings())
        directory = query.root / deployment_id
        from qrs.deployment.observation.review_index import (
            generation_name,
            index_directory,
        )
        from qrs.storage.atomic import atomic_json
        from qrs.storage.locking import exclusive_lock

        root = index_directory(query.settings, deployment_id)
        with exclusive_lock(root / "build.lock", wait=True):
            with generation_access(directory):
                published = query.published(deployment_id, revision)
                generation = generation_name(query, deployment_id, published)
                atomic_json(
                    root / "building.json",
                    dict(generation=generation),
                )
            try:
                result = build(
                    query,
                    deployment_id,
                    published,
                    rebuild=rebuild,
                    generation=generation,
                )
            finally:
                (root / "building.json").unlink(missing_ok=True)
        output(
            dict(
                deployment_id=deployment_id,
                revision=result["revision"],
                instruments=len(result["prices"]),
                observation_sha256=result["observation_sha256"],
            )
        )

    @app.command("observe-broker")
    def observe_broker(
        path: Path,
        once: bool = False,
        statement_start: Annotated[
            datetime | None,
            typer.Option(formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"]),
        ] = None,
        statement_end: Annotated[
            datetime | None,
            typer.Option(formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"]),
        ] = None,
    ) -> None:
        """在同一部署进程读取标准券商事实，轮询周期来自统一清单。"""
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

        if (statement_start is None) != (statement_end is None):
            raise typer.BadParameter("历史流水必须同时指定起止边界")
        if statement_start is not None:
            from qrs.brokers.contracts import validate_interval

            if not once:
                raise typer.BadParameter("显式历史流水核对仅支持 --once")
            validate_interval(statement_start, statement_end)
        config = load_deployment_manifest(path)
        if statement_start is not None and (
            not config.observation_only
            or config.execution_policy.allow_order_submission
        ):
            raise typer.BadParameter("历史流水核对要求关闭下单的只读清单")
        session = BrokerDeploymentSession(get_settings(), config)
        session.run_observer(
            output,
            once=once,
            statement_start=statement_start,
            statement_end=statement_end,
        )

    @app.command("register-manifest")
    def register_manifest(
        path: Path,
        name: Annotated[str, typer.Option()],
        calendar: str = "XNYS",
        timezone: str = "America/New_York",
        source_experiment_id: str | None = None,
        cash_flow_coverage: Literal[
            "unknown", "verified_no_external_flows"
        ] = "unknown",
    ) -> None:
        """只读核验券商并登记真实期初，初始暂停且禁止下单。"""

        from qrs.deployment.definition.deployment_registry import (
            Deployment,
            Deployments,
        )
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

        settings = get_settings()
        config = load_deployment_manifest(path)
        broker = config.create_broker(settings)
        session = None
        try:
            broker.connect()
            snapshot = broker.account_snapshot()
            from qrs.brokers.accounts.ownership import account_digest

            digest = account_digest(broker, snapshot)
            if digest != config.account_digest:
                raise ValueError("券商账户摘要与清单不符")
            deployment = Deployment(
                deployment_id=config.deployment_id,
                name=name,
                strategy_id=config.strategy_id,
                environment=config.environment,
                account_digest=digest,
                currency=snapshot.currency,
                started_at=snapshot.observed_at,
                baseline_at=snapshot.observed_at,
                calendar=calendar,
                timezone=timezone,
                source_experiment_id=source_experiment_id,
                cash_flow_coverage=cash_flow_coverage,
                metadata={
                    "broker_manifest": (
                        str(path.resolve().relative_to(settings.workspace_root))
                        if settings.workspace_root
                        and path.resolve().is_relative_to(settings.workspace_root)
                        else str(path.resolve())
                    ),
                    "broker_kind": config.broker.kind,
                    "observation_source": "execution",
                },
            )
            Deployments(settings).create(deployment)
            session = BrokerDeploymentSession(settings, config, broker=broker)
            session.observe(snapshot=snapshot)
            output(
                dict(
                    deployment_id=config.deployment_id,
                    lifecycle="paused",
                    baseline_at=snapshot.observed_at.isoformat(),
                    currency=snapshot.currency,
                )
            )
        finally:
            if session is not None:
                session.disconnect()
            else:
                broker.disconnect()

    @app.command("bind-strategy")
    def bind_strategy(
        deployment_id: str,
        strategy_id: str,
        account_digest: Annotated[str, typer.Option()],
        registration: Annotated[Path | None, typer.Option()] = None,
    ) -> None:
        """核验账户，为只读报表观察补绑策略并保留原登记。"""
        from qrs.deployment.definition.deployment_registry import Deployments

        output(
            Deployments(get_settings()).bind_strategy(
                deployment_id, strategy_id, account_digest, registration
            )
        )

    @app.command("create")
    def create(config: Annotated[Path, typer.Option()]) -> None:
        """显式创建暂停状态的 Deployment。"""
        from qrs.deployment.definition.deployment_registry import (
            Deployment,
            Deployments,
        )

        value = Deployments(get_settings()).create(
            Deployment.model_validate(read_yaml(config))
        )
        output(value.model_dump(mode="json"))

    @app.command("publish-inputs")
    def publish_inputs(request_file: Path, directory: Path) -> None:
        """归档外部数据流程生成的具名表，并发布顺序输入版本。"""
        from datetime import datetime

        from qrs.deployment.releases.input_revisions import (
            publish_input_revision,
        )

        raw = json.loads(request_file.read_text())
        if "publish_before" in raw:
            raw["publish_before"] = datetime.fromisoformat(raw["publish_before"])
        if set(raw) - {"publish_before"} != {
            "strategy_id",
            "source_revision",
            "available_at",
            "symbols",
            "inputs",
        }:
            raise typer.BadParameter("发布请求字段不完整或包含未知字段")
        raw["available_at"] = datetime.fromisoformat(raw["available_at"])
        raw["inputs"] = {
            name: (request_file.parent / path).resolve()
            for name, path in raw["inputs"].items()
        }
        output(
            publish_input_revision(directory.resolve(), **raw).model_dump(mode="json")
        )

    @app.command("authorize-paper-cycle")
    def authorize_paper_cycle(
        directory: Path,
        sha256: str,
        handoff: str,
        confirm: bool = False,
        preparation: Path | None = None,
    ) -> None:
        """一次核准已冻结的连续模拟交易日和到期接手安排，不解除停单。"""
        import getpass
        from datetime import UTC

        from qrs.deployment.controls.session_inputs import approve_cycle
        from qrs.deployment.definition.deployment_registry import Deployments
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.releases.releases import verify_release

        if not confirm:
            raise typer.BadParameter("周期批准需要 --confirm")
        verify_release(directory, sha256)
        manifest = load_deployment_manifest(directory / "deployment.yaml")
        from qrs.io import read_json

        approval = approve_cycle(
            Deployments(get_settings()),
            manifest,
            directory,
            operator=getpass.getuser(),
            handoff=handoff,
            now=datetime.now(UTC),
            preparation=read_json(preparation) if preparation else None,
        )
        if preparation:
            from qrs.deployment.controls.strategy_handoff import digest

            output(
                dict(
                    release=manifest.release_id,
                    approved_at=approval["approved_at"],
                    preparation_sha256=digest(approval),
                    orders_enabled=False,
                )
            )
        else:
            output(approval)

    @app.command("revoke-paper-preparation")
    def revoke_paper_preparation(
        directory: Path, sha256: str, prepared: str, reason: str, confirm: bool = False
    ) -> None:
        """撤销开盘前指定的模拟准备批准，保留旧账、停单与日包。"""
        import getpass

        from qrs.deployment.controls.strategy_transfer import revoke_preparation
        from qrs.deployment.definition.deployment_registry import Deployments
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.releases.releases import verify_release

        if not confirm:
            raise typer.BadParameter("撤销盘前批准需要 --confirm")
        verify_release(directory, sha256)
        target = load_deployment_manifest(directory / "deployment.yaml")
        registry = Deployments(get_settings())
        root = registry.directory(target.deployment_id)
        if (
            directory.resolve()
            != (root / "release_bundles" / target.release_id).resolve()
        ):
            raise typer.BadParameter("撤销目录与原发布登记不符")
        output(
            revoke_preparation(
                registry,
                target,
                sha256,
                prepared,
                operator=getpass.getuser(),
                reason=reason,
            )
        )

    @app.command("activate-prepared-cycle")
    def activate_prepared_cycle(
        directory: Path, sha256: str, review: Path, confirm: bool = False
    ) -> None:
        """交接已在盘前准备的模拟周期。原任务必须已退出，实际原票和整户结算必须已核清。"""
        from qrs.io import read_json

        if not confirm:
            raise typer.BadParameter("接管需要 --confirm 和原票核对凭证")
        _run_handoff(
            directory,
            sha256,
            "stopped_activation",
            sha256=sha256,
            review=read_json(review),
        )

    @app.command("resume-prepared-startup")
    def resume_prepared_startup(
        directory: Path,
        sha256: str,
        original: str,
        sequence: int,
        review_only: bool = False,
        waiting_pid: int | None = None,
        confirm: bool = False,
    ) -> None:
        """首个决策前客户号冲突。先核准已锁定的原进程，再单独核对受管等待进程并恢复。"""
        if (
            not confirm
            or review_only == (waiting_pid is not None)
            or sequence <= 0
            or waiting_pid is not None
            and waiting_pid <= 0
        ):
            raise typer.BadParameter(
                "须明确确认，并且只选择原故障复核或已就绪的受管等待进程"
            )
        _run_handoff(
            directory,
            sha256,
            "startup_recovery",
            sha=sha256,
            original=original,
            sequence=sequence,
            waiting_pid=waiting_pid,
            confirm=True,
        )

    @app.command("authorize-paper-session")
    def authorize_paper_session(
        directory: Path, sha256: str, day: str, digest: str, confirm: bool = False
    ) -> None:
        """绑定一个本地模拟交易日及日包，不启动进程、不解除停单。"""
        import getpass
        from datetime import UTC

        from qrs.deployment.controls.session_inputs import authorize_session
        from qrs.deployment.definition.deployment_registry import Deployments
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.releases.releases import verify_release

        if not confirm:
            raise typer.BadParameter("签发模拟时段需要 --confirm")
        verify_release(directory, sha256)
        manifest = load_deployment_manifest(directory / "deployment.yaml")
        registry = Deployments(get_settings())
        if not any(
            row["release_id"] == manifest.release_id and row["sha256"] == sha256
            for row in registry.releases(manifest.deployment_id)
        ):
            raise ValueError("发布摘要与登记不符")
        grant = authorize_session(
            registry,
            manifest,
            day,
            digest,
            now=datetime.now(UTC),
            operator=getpass.getuser(),
            release=directory,
        )
        output(dict(session=day, digest=digest, granted_at=grant["granted_at"]))

    @app.command("prepare-release")
    def prepare_release(
        path: Path, destination: Path, handoff_from: str | None = None
    ) -> None:
        """将部署清单、代码及用户插件原子冻结，返回独立校验摘要。"""
        from qrs.deployment.releases.releases import prepare_release as freeze

        output(freeze(get_settings(), path, destination, handoff_from=handoff_from))

    @app.command("handoff-paper-strategy")
    def strategy_handoff(
        directory: Path,
        sha256: str,
        session: str,
        close_feed: str,
        confirm_review: str | None = None,
        input_revision: str | None = None,
    ) -> None:
        """核验带仓换策略。观察包只能签收交接材料，交易包需另核日包，始终保持停单。"""
        from qrs.deployment.controls.strategy_handoff import handoff

        output(
            handoff(
                get_settings(),
                directory,
                sha256,
                session,
                close_feed,
                confirm_review=confirm_review,
                input_revision=input_revision,
            )
        )

    @app.command("observe-release")
    def observe_release(directory: Path, sha256: str, once: bool = False) -> None:
        """从已核验的新发布启动账户观察。"""
        from qrs.deployment.releases.releases import start_release

        start_release(get_settings(), directory, sha256, once=once)

    @app.command("account-owner-host")
    def account_owner_host():
        """显示接收节点标识，供原账户所有者定向交出发送权。"""
        from qrs.brokers.accounts.ownership import recipient_id

        output({"recipient": recipient_id()})

    @app.command("account-owner")
    def account_owner(
        path: Path,
        action: Literal["claim", "release"],
        confirm: bool = False,
        ticket: Path | None = None,
        recipient: str | None = None,
    ):
        """核对账户并认领发送权；交出时使用仅所有者可读的单次交接文件。"""
        from qrs.deployment.controls.account_owner import change_owner
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession

        if not confirm:
            raise typer.BadParameter("变更账户归属需要 --confirm")
        session = BrokerDeploymentSession(
            get_settings(), load_deployment_manifest(path)
        )
        try:
            session.connect(receiving=action == "claim" and ticket is not None)
            output(change_owner(session, action, ticket, recipient=recipient))
        finally:
            session.disconnect()

    @app.command("recover-paper-owner")
    def recover_paper_owner(
        deployment_id: str,
        destroyed_host: str,
        confirm_review: Annotated[
            str | None,
            typer.Option(
                help="确认旧节点已销毁、旧连接已失效，并提交预检摘要。仍保持停单。"
            ),
        ] = None,
    ) -> None:
        """核对盈透模拟账户的共享账本与原保护。默认只返回核对结果。"""
        from qrs.deployment.controls.owner_recovery import recover_owner

        output(
            recover_owner(get_settings(), deployment_id, destroyed_host, confirm_review)
        )

    @app.command("handoff-protected-paper")
    def handoff_protected(
        directory: Path, sha256: str, review: Path, confirm: bool = False
    ):
        """在账户保持停单时交接已核实持仓。输入仅指定预期范围，原件由平台检查。"""
        from decimal import Decimal

        from qrs.deployment.controls.protected_handoff import handoff_protected_paper
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.releases.releases import verify_release
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
        from qrs.io import read_json

        if not confirm:
            raise typer.BadParameter("需明确确认带保护交接")
        verify_release(directory, sha256)
        manifest = load_deployment_manifest(directory / "deployment.yaml")
        if manifest.environment != "paper" or manifest.broker.kind != "ibkr":
            raise ValueError("仅接受 IBKR 模拟账户")
        v = read_json(review)
        session = BrokerDeploymentSession(get_settings(), manifest)
        output(
            handoff_protected_paper(
                session,
                previous=v["previous"],
                target_sha=sha256,
                tip=v["source_tip"],
                pending_id=v["pending_id"],
                retained={k: Decimal(x) for k, x in v["retained"].items()},
                stop_event=v["stop_event"],
                revision=v["revision"],
                cash=v["cash"],
                window=v.get("window"),
                inline_review=v.get("inline_review"),
                confirm=True,
            )
        )

    @app.command("resume-protected-paper")
    def resume_protected(deployment_id: str, guard: Path, confirm: bool = False):
        """使用交接原件复核模拟持仓、当次审批和受管进程，最后启用账户。"""
        import getpass

        from qrs.deployment.controls.protected_handoff import resume_protected_paper
        from qrs.io import read_json

        if not confirm:
            raise typer.BadParameter("需明确确认带保护接续")
        output(
            resume_protected_paper(
                get_settings(), deployment_id, read_json(guard), getpass.getuser()
            )
        )

    @app.command("handoff-settled-release")
    def handoff_settled_release(
        directory: Path,
        sha256: str,
        from_release: str,
        retained_positions: Path,
        confirm: bool = False,
        abort_input: Annotated[list[str] | None, typer.Option("--abort-input")] = None,
        destroyed_host: str | None = None,
        previous_workspace: Path | None = None,
        confirm_review: str | None = None,
    ):
        """只读核对原订单及保留资产，显式交接空策略状态，账户继续暂停和停单。"""
        from qrs.deployment.controls.release_handoff import handoff_settled_release
        from qrs.deployment.definition.manifest import load_deployment_manifest
        from qrs.deployment.releases.releases import verify_release
        from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
        from qrs.io import read_json

        if not confirm:
            raise typer.BadParameter("发布交接需要 --confirm")
        verify_release(directory, sha256)
        manifest = load_deployment_manifest(directory / "deployment.yaml")
        settings = get_settings()
        broker = manifest.broker.open(settings, manifest.environment, False)
        session = BrokerDeploymentSession(settings, manifest, broker=broker)
        try:
            session.connect()
            if destroyed_host or previous_workspace or confirm_review:
                from qrs.deployment.controls.release_handoff import (
                    recover_settled_owner,
                )

                if (
                    not destroyed_host
                    or not previous_workspace
                    or abort_input
                    or read_json(retained_positions) != {}
                ):
                    raise ValueError(
                        "失联交接须明确已销毁节点及原工作区，空仓且无放弃的输入"
                    )
                output(
                    recover_settled_owner(
                        session,
                        from_release,
                        destroyed_host,
                        previous_workspace,
                        confirm_review,
                    )
                )
                return
            output(
                handoff_settled_release(
                    session,
                    from_release=from_release,
                    retained_positions=read_json(retained_positions),
                    abort_inputs=abort_input or (),
                )
            )
        finally:
            session.disconnect()

    @app.command("run-release")
    def run_release(
        directory: Path,
        sha256: str,
        confirm: bool = False,
        switch_from: str | None = None,
        continuous: bool = False,
        via_account: bool = False,
        wait_for_authorization: bool = False,
    ) -> None:
        """从标准输入或冻结行情入口运行策略，显式启用账户下单门禁。"""
        from qrs.deployment.releases.releases import start_release

        if not confirm:
            raise typer.BadParameter("实际启动策略需要 --confirm")
        start_release(
            get_settings(),
            directory,
            sha256,
            execute=True,
            switch_from=switch_from,
            continuous=continuous,
            via_account=via_account,
            wait_for_authorization=wait_for_authorization,
        )

    @app.command("repair-shutdown")
    def repair_shutdown(directory: Path, sha256: str, confirm: bool = False):
        """用已修复的平台核对原发布停机，冻结策略保持原件且账户全程停单。"""
        from qrs.deployment.releases.releases import start_release

        if not confirm:
            raise typer.BadParameter("停机核对需要 --confirm")
        start_release(
            get_settings(), directory, sha256, execute=True, repair_shutdown=True
        )

    @app.command("set-state")
    def set_state(
        deployment_id: str,
        state: Literal["active", "paused", "ended"],
        reason: Annotated[str, typer.Option()],
    ) -> None:
        """记录启停安排；active 仍需独立的券商下单授权。"""
        from qrs.deployment.definition.deployment_registry import Deployments

        output(Deployments(get_settings()).transition(deployment_id, state, reason))

    @app.command("list")
    def list_deployments() -> None:
        """列出用户创建的 Deployment。"""
        from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

        output(DeploymentHistoryQuery(get_settings()).list_deployments())

    @app.command("view")
    def view(deployment_id: str) -> None:
        """读取与网页完全相同的公开实例视图。"""
        from qrs.deployment.query.deployment_history import DeploymentHistoryQuery

        output(
            DeploymentHistoryQuery(get_settings())
            .view(deployment_id)
            .model_dump(mode="json")
        )
