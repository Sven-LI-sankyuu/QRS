"""将部署清单、平台源码与插件冻结到独立目录，启动前逐文件复核摘要。"""

import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.definition.manifest import frozen_manifest, load_deployment_manifest
from qrs.io import (
    publish_json,
    read_json,
    sha256_file,
    source_files,
    source_relative_path,
    write_json,
    write_yaml,
)
from qrs.storage.locking import exclusive_lock
from qrs.storage.plugin_snapshots import freeze_plugins, plugin_references


def _files(directory: Path) -> dict[str, str]:
    """列出所有发布内容，路径及内容共同构成发布身份。"""
    files = {}
    for path in directory.rglob("*"):
        if path.is_symlink():
            raise ValueError("发布内容不能包含符号链接")
        if path.name == "__pycache__" or path.suffix in {".pyc", ".pyo"}:
            raise ValueError("发布内容包含未冻结的 Python 字节码缓存")
        if not path.is_file():
            continue
        name = path.relative_to(directory).as_posix()
        if name != "release.json":
            files[name] = sha256_file(path)
    return files


def _check_mt5_contract(manifest):
    """原生目标与组合模板使用相同的模拟账户、合约与授权限制。"""
    from qrs.brokers.adapters.mt5.adapter import MT5Broker

    spec = MT5Broker.managed_contract(manifest.broker.parameters.get("contract"))
    if (
        manifest.environment != "paper"
        or manifest.symbols != (spec.symbol,)
        or manifest.risk_limits.allow_equity_short
        or not manifest.deployment_hook
        or not manifest.execution_policy.require_human_arm
        or not manifest.execution_policy.authorization_expires_at
    ):
        raise ValueError("MT5 要求限时受管模拟、单品种和净多头")


def _check_order_capabilities(settings, manifest):
    """仅对有静态能力声明的原生交易路径预检，运行时仍核实真实会话。"""
    if (
        manifest.observation_only
        or not manifest.strategy_id
        or manifest.broker.kind not in {"ibkr", "paper_sim", "alpaca", "mt5", "binance"}
    ):
        return
    if manifest.native_model_sha256:
        return _check_mt5_contract(manifest)
    from qrs.config import settings_scope
    from qrs.strategy.definition.registry import get_strategy

    with settings_scope(settings):
        _, implementation, parameters = get_strategy(manifest.strategy_id)
        validated = parameters.model_validate(manifest.strategy_parameters)
        factory = getattr(implementation, "vnpy_template", None)
        template = factory() if factory else implementation
    if manifest.broker.kind == "mt5":
        from qrs.brokers.adapters.mt5.adapter import MT5Broker

        MT5Broker.configured_capabilities().require_portfolio(template)
        return _check_mt5_contract(manifest)
    if manifest.broker.kind == "binance":
        from qrs.brokers.adapters.binance.adapter import BinanceBroker
        from qrs.data.instruments.binance import BinanceInstrument
        from qrs.strategy.implementations.multi_factor_rank import SpotRankParameters

        params = manifest.broker.parameters
        can_write = (
            manifest.environment == "paper"
            and params.get("testnet_authorized") is True
            and params.get("product") == "spot"
        )
        if not can_write:
            raise PermissionError("Binance 下单缺少独立测试网授权或现货产品")
        BinanceBroker.configured_capabilities(can_write).require_portfolio(template)
        rules = [
            BinanceInstrument.model_validate(row)
            for row in params.get("instruments", ())
        ]
        if (
            not isinstance(validated, SpotRankParameters)
            or not rules
            or len(rules) != len(manifest.symbols)
            or set(manifest.symbols) != {r.identity for r in rules}
            or any(r.product != "spot" for r in rules)
            or set(rules) != set(validated.instruments)
        ):
            raise ValueError("现货标的或规格与原生组合不符")
        return
    if manifest.broker.kind == "alpaca":
        from qrs.brokers.adapters.alpaca.adapter import OvernightPaper
        from qrs.brokers.contracts import BrokerCapabilities

        window = manifest.broker.parameters.get("overnight")
        if window is not None:
            scope = OvernightPaper.model_validate(window)
            if (
                manifest.environment != "paper"
                or set(scope.symbols) != set(manifest.symbols)
                or manifest.execution_policy.authorization_expires_at != scope.end
            ):
                raise ValueError("Alpaca 夜间发布范围不一致")
            check = getattr(validated, "validate_overnight", None)
            if callable(check):
                check(scope, manifest.risk_limits)
            BrokerCapabilities(order_types=("limit",)).require_portfolio(template)
        else:
            BrokerCapabilities(exit_types=("limit",)).require_portfolio(template)
        return
    if manifest.broker.kind == "ibkr":
        from qrs.brokers.adapters.ibkr.adapter import IBKRBrokerAdapter

        capabilities = IBKRBrokerAdapter.capabilities()
    else:
        from qrs.brokers.adapters.simulated.broker import PaperSimBroker
        from qrs.brokers.contracts import BrokerSymbolSpec

        specs = {
            k: BrokerSymbolSpec.model_validate(v)
            for k, v in manifest.broker.parameters["symbols"].items()
        }
        if manifest.symbols and (
            not set(manifest.symbols) <= specs.keys()
            or any(k != v.symbol for k, v in specs.items())
        ):
            raise ValueError("模拟合约未覆盖冻结标的")
        capabilities = PaperSimBroker.configured_capabilities(specs)
        if any(s.arca_segments for s in specs.values()):
            for symbol, spec in specs.items():
                if not spec.arca_segments:
                    raise ValueError(f"缺少 {symbol} 的分段路由和行情来源")
                try:
                    capabilities.require_portfolio(template)
                except ValueError as error:
                    raise ValueError(
                        f"{symbol} ARCX {','.join(spec.arca_segments)} {error}"
                    ) from error
            return
    capabilities.require_portfolio(template)


def prepare_release(
    settings: Settings,
    path: Path,
    destination: Path,
    *,
    handoff_from: str | None = None,
) -> dict:
    """核验已登记的账户和策略，将完整发布原子写入新目录。"""
    manifest = load_deployment_manifest(path)
    manifest.validate_strategy(settings)
    registry = Deployments(settings)
    deployment = registry.get(manifest.deployment_id)
    succession = {}
    if handoff_from is not None:
        from qrs.deployment.controls.strategy_handoff import successor

        succession = successor(registry, deployment, manifest, handoff_from)
    elif (
        deployment.strategy_id,
        deployment.environment,
        deployment.account_digest,
    ) != (
        manifest.strategy_id,
        manifest.environment,
        manifest.account_digest,
    ):
        raise ValueError("发布与部署登记不符")
    from qrs.brokers.registry import ADAPTERS
    from qrs.plugins import plugin_entries

    if (
        manifest.broker.kind not in ADAPTERS
        and manifest.broker.kind not in plugin_entries("qrs.broker_adapters")
    ):
        raise ValueError("部署所选券商尚未登记")
    _check_order_capabilities(settings, manifest)
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    releases = Deployments(settings).directory(manifest.deployment_id) / "releases"
    binding = releases / (manifest.release_id + ".json")
    with (
        exclusive_lock(releases / ".prepare.lock"),
        exclusive_lock(destination.parent / ".release.lock"),
    ):
        if destination.exists():
            raise FileExistsError("目标发布已存在")
        with TemporaryDirectory(dir=destination.parent) as temporary:
            stage = Path(temporary) / "release"
            for source in source_files(settings.backend_root):
                target = (
                    stage
                    / "backend"
                    / source_relative_path(source, settings.backend_root)
                )
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
            if manifest.native_model_sha256:
                from qrs.strategy.definition.mt5 import freeze_native_model

                freeze_native_model(settings, manifest, stage)
            # 无策略输入的模拟账户观察保留已核验的登记归属，运行只需要券商事实适配。
            references = plugin_references(manifest.model_dump())
            if (
                manifest.environment == "paper"
                and manifest.observation_only
                and not manifest.execution_policy.allow_order_submission
                and not manifest.strategy_parameters
                and not manifest.deployment_hook
                and not manifest.native_model_sha256
                and not manifest.reference_run_id
                and not manifest.fixed_replay_run_id
            ):
                references.discard(("qrs.strategy_plugins", manifest.strategy_id))
            plugins = freeze_plugins(
                settings,
                deployment_hook=manifest.deployment_hook,
                identities=references,
            )
            if plugins:
                checksum = plugins["sha256"]
                shutil.copytree(
                    settings.storage_root / "plugin_snapshots" / checksum,
                    stage / "backend/src/qrs/_frozen_plugins" / checksum,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
            write_yaml(stage / "deployment.yaml", frozen_manifest(manifest, settings))
            from .reference import reference_comparison

            comparison = reference_comparison(
                settings, manifest, deployment.source_experiment_id, plugins, stage
            )
            from qrs.workspace_git import freeze_evidence

            receipt = dict(
                **succession,
                sender_protocol=2,
                source=freeze_evidence(settings, path, plugins, destination=stage),
                schema_version="1",
                deployment_id=manifest.deployment_id,
                release_id=manifest.release_id,
                files=_files(stage),
            )
            write_json(stage / "release.json", receipt)
            digest = sha256_file(stage / "release.json")
            identity = {
                **succession,
                "deployment_id": manifest.deployment_id,
                "release_id": manifest.release_id,
                "sha256": digest,
            }
            if binding.exists() and any(
                read_json(binding).get(key) != value for key, value in identity.items()
            ):
                raise ValueError("同一发布身份已冻结其他内容，请分配新 release_id")
            # 先固定摘要；意外中断后可用相同内容再次发布到新目录。
            from .maturity import fingerprint

            if not binding.exists():
                publish_json(
                    binding,
                    {
                        **identity,
                        "behavior": fingerprint(manifest, receipt["files"]),
                        "workspace_commit": receipt["source"]
                        .get("workspace_git", {})
                        .get("commit"),
                        "plugin_snapshot": plugins["sha256"] if plugins else None,
                        "created_at": datetime.now(UTC).isoformat(),
                        "source_experiment_id": deployment.source_experiment_id,
                        "fixed_replay_run_id": manifest.fixed_replay_run_id,
                        "reference_run_id": manifest.reference_run_id,
                        "comparison": comparison,
                        "execution_policy": manifest.execution_policy.model_dump(
                            mode="json"
                        ),
                        "deployment_hook": manifest.deployment_hook,
                    },
                )
            stage.rename(destination)
    return dict(
        deployment_id=manifest.deployment_id,
        release_id=manifest.release_id,
        directory=str(destination),
        sha256=digest,
    )


def verify_release(directory: Path, sha256: str) -> dict:
    """使用发布时取得的外部摘要核对原件清单及每个文件。"""
    receipt = directory / "release.json"
    if receipt.is_symlink() or sha256_file(receipt) != sha256:
        raise ValueError("发布收据摘要不匹配")
    recorded = read_json(receipt)
    if recorded["schema_version"] != "1" or recorded["files"] != _files(directory):
        raise ValueError("发布文件集合或内容已改变")
    manifest = load_deployment_manifest(directory / "deployment.yaml")
    if (recorded["release_id"], recorded["deployment_id"]) != (
        manifest.release_id,
        manifest.deployment_id,
    ):
        raise ValueError("发布身份不一致")
    return recorded


def start_release(
    settings: Settings,
    directory: Path,
    sha256: str,
    *,
    once: bool = False,
    execute: bool = False,
    switch_from: str | None = None,
    continuous: bool = False,
    wait_for_authorization: bool = False,
    repair_shutdown: bool = False,
    via_account: bool = False,
) -> None:
    """核验完整副本后启动冻结代码，读取当前账户事实并发布观察。"""
    import sys

    directory = directory.resolve()
    if via_account and (not execute or repair_shutdown or switch_from):
        raise ValueError("独立账户接入只接受已授权的同版标准输入")
    if repair_shutdown and (
        not execute or continuous or switch_from or wait_for_authorization
    ):
        raise ValueError("停机修复不能附带正常运行或交接选项")
    recorded = verify_release(directory, sha256)
    if execute and recorded.get("sender_protocol") != 2:
        raise PermissionError("旧发布缺少账户所有权及检查点切换协议，请准备新发布")
    registry = Deployments(settings)
    deployment = registry.get(recorded["deployment_id"])
    manifest = load_deployment_manifest(directory / "deployment.yaml")
    if via_account:
        from qrs.deployment.runtime.attached import require_account_input

        require_account_input(manifest, continuous=continuous)
    preview = (
        continuous
        and manifest.execution_policy.session_scoped
        and manifest.deployment_hook
        and not switch_from
        and not via_account
    )
    if execute and (
        manifest.observation_only
        or not (manifest.execution_policy.allow_order_submission or preview)
        or manifest.strategy_id is None
    ):
        raise PermissionError("release_order_submission_disabled")
    if not (
        deployment.account_digest == manifest.account_digest
        and deployment.strategy_id == manifest.strategy_id
    ):
        raise ValueError("发布与当前部署身份不符")
    binding = (
        registry.directory(deployment.deployment_id)
        / "releases"
        / (manifest.release_id + ".json")
    )
    registered = read_json(binding)
    if (
        registered["deployment_id"],
        registered["release_id"],
        registered["sha256"],
    ) != (deployment.deployment_id, manifest.release_id, sha256):
        raise ValueError("发布未在当前部署登记或摘要不符")
    if execute and recorded.get("strategy_handoff"):
        import sqlite3
        from contextlib import closing

        from qrs.deployment.controls.strategy_transfer import verify_transfer
        from qrs.deployment.observation.broker_observation import account_database

        if switch_from or via_account or not (continuous or repair_shutdown):
            raise PermissionError("已交接发布仅支持同版连续运行或停机修复")
        database = account_database(settings, deployment)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            active = db.execute(
                "SELECT deployment,release,journal,ledger FROM active_sender WHERE id=1"
            ).fetchone()
        verify_transfer(
            binding.parent.parent,
            manifest,
            sha256,
            recorded["strategy_handoff"],
            active,
        )
    if execute and not repair_shutdown:
        from .maturity import require_admitted

        require_admitted(settings, manifest)
    prepare_market = False
    if wait_for_authorization:
        if not execute or manifest.observation_only:
            raise ValueError("只有交易运行可等待发送授权")
        from qrs.deployment.controls.execution_policy import (
            wait_for_release_authorization,
        )

        if preview and manifest.execution_policy.cycle_sessions:
            from qrs.deployment.controls.session_inputs import _cycle_path

            cycle = _cycle_path(registry, manifest)
            prepare_market = (
                cycle.with_name("prepared.json").is_file()
                and not cycle.with_name("activated.json").exists()
            )
        if not prepare_market:
            wait_for_release_authorization(settings, manifest, registry)
    source = directory / "backend/src"
    if repair_shutdown:
        source = settings.backend_root / "src"
    env = dict(
        os.environ,
        PYTHONPATH=str(source),
        PYTHONDONTWRITEBYTECODE="1",
        QRS_STORAGE_ROOT=str(settings.storage_root),
        QRS_PLUGIN_PATHS="",
        QRS_RELEASE_ROOT=str(directory),
    )
    if settings.workspace_root:
        env["QRS_WORKSPACE"] = str(settings.workspace_root)
    env["QRS_RUNTIME_ROOT"] = str(settings.runtime_root)
    env.pop("QRS_PREPARE_MARKET", None)
    env.pop("QRS_FROZEN_PLUGIN_SNAPSHOT", None)
    if repair_shutdown:
        snapshots = list(
            (directory / "backend/src/qrs/_frozen_plugins").glob("*/manifest.json")
        )
        if len(snapshots) != 1:
            raise ValueError("停机修复要求唯一的原发布插件快照")
        env["QRS_FROZEN_PLUGIN_SNAPSHOT"] = str(snapshots[0])
    os.chdir(source)
    arguments = [
        sys.executable,
        "-m",
        "qrs.cli.app",
        "deployment",
        "observe-broker",
        str(directory / "deployment.yaml"),
    ]
    if execute:
        arguments = [
            sys.executable,
            "-m",
            "qrs.deployment.runtime.events_loop",
            str(directory),
            sha256,
            "--confirm",
        ]
        if via_account:
            arguments.append("--via-account")
        if switch_from:
            arguments.extend(["--switch-from", switch_from])
        if continuous:
            arguments.append("--continuous")
        if prepare_market:
            env["QRS_PREPARE_MARKET"] = sha256
        if repair_shutdown:
            arguments.append("--repair-shutdown")
    elif once:
        arguments.append("--once")
    os.execve(sys.executable, arguments, env)
