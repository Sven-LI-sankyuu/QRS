"""盈透模拟账户的带仓换策略交接。先冻结候选，再用同一原账本和原票复验。

观察候选只签收状态与证据，保留在用观察和发送者。可执行候选须另核当天限时
输入、冻结策略和原生权限。最后一步只移交暂停状态下的归属，不启用交易。
"""

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from qrs.brokers.accounts.ownership import writer_lock
from qrs.brokers.contracts import BrokerStatementEntry
from qrs.brokers.orders.working import WorkingInstructions
from qrs.config import Settings, settings_scope
from qrs.deployment.controls.owner_recovery import reviewed_source
from qrs.deployment.controls.protected_handoff import required
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.manifest import (
    DeploymentManifest,
    load_deployment_manifest,
)
from qrs.deployment.releases.releases import verify_release
from qrs.io import publish_json, read_json
from qrs.storage.plugin_snapshots import freeze_plugins, plugin_references
from qrs.strategy.definition.registry import get_strategy


def digest(value: Any) -> str:
    """同时固定交接身份、持仓、规则、历史、原票与策略状态。"""
    raw = json.dumps(value, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def successor(
    registry: Deployments, instance: Deployment, target: DeploymentManifest, source: str
) -> dict[str, Any]:
    """候选限定为原账户的另一个模拟策略，绝不改变原登记或复用原交易授权。"""
    dep = instance.deployment_id
    control = registry.control(dep)
    required(
        target.deployment_id == dep
        and instance.environment == target.environment == "paper"
        and instance.calendar == "XNYS"
        and instance.timezone == "America/New_York"
        and instance.currency == "USD"
        and instance.metadata.get("broker_kind") == target.broker.kind == "ibkr"
        and instance.connection_profile_id == target.broker.parameters.get("profile")
        and instance.account_digest == target.account_digest
        and instance.strategy_id
        and target.strategy_id
        and instance.strategy_id != target.strategy_id
        and instance.source_experiment_id is None
        and source != target.release_id
        and control["state"] == "paused"
        and target.execution_policy.require_human_arm
        and target.strategy_parameters
        and bool(target.observation_only)
        != target.execution_policy.allow_order_submission,
        "需要同一已暂停的纽约股票模拟账户、不同策略和明确的目标用途",
    )
    row = next((r for r in registry.releases(dep) if r["release_id"] == source), None)
    if not row:
        raise ValueError("找不到原发布")
    return dict(
        strategy_handoff=dict(
            from_release=source,
            from_sha256=row["sha256"],
            from_strategy=instance.strategy_id,
            to_strategy=target.strategy_id,
            revision=control["revision"],
            account=instance.account_digest,
        )
    )


def _prices(
    settings: Settings, session: str, reference: str, symbols: list[str]
) -> tuple[datetime, datetime, dict[str, str]]:
    """仅读取前一交易日已发布的同币种原始收盘价，供持仓迁移检查。"""
    import exchange_calendars as calendars
    import pandas as pd

    from qrs.data.assets.feed_read import read_feed_frame
    from qrs.data.assets.feeds import get_feed
    from qrs.experiment.definition.index import Registry

    calendar = calendars.get_calendar("XNYS")
    opened = calendar.session_open(session).to_pydatetime()
    previous = calendar.previous_session(session)
    feed, revision = reference.split("@")
    definition = get_feed(feed, settings)
    required(
        definition.calendar == "XNYS"
        and definition.frequency == "1d"
        and definition.currency == "USD"
        and definition.data_kind == "equity_bars"
        and definition.price_adjustment == "raw"
        and opened.date().isoformat() == session
        and len(revision) > 0,
        "须指定准确的纽约股票原价日线版本",
    )
    frame = read_feed_frame(
        Registry(settings),
        feed,
        revision,
        symbols=symbols,
        start=previous.date().isoformat(),
        end_exclusive=(previous + pd.Timedelta(days=1)).date().isoformat(),
    )
    now = datetime.now(UTC)
    required(
        not frame.symbol.duplicated().any()
        and set(frame.symbol) == set(symbols)
        and pd.to_datetime(frame.available_at, utc=True).le(now).all(),
        "原仓前收重复、缺失或尚未可知",
    )
    return (
        opened,
        calendar.session_close(session).to_pydatetime(),
        {row.symbol: str(row.close) for row in frame.itertuples()},
    )


def _registered_rule(
    settings: Settings, target: DeploymentManifest, binding: dict[str, Any]
) -> Any:
    """核对登记的规则和钩子与冻结插件逐字一致，只在账户锁外装配规则。"""
    with settings_scope(settings):
        frozen = freeze_plugins(
            settings,
            identities=plugin_references(target.model_dump()),
            deployment_hook=target.deployment_hook,
        )
        required(
            frozen and frozen["sha256"] == binding["plugin_snapshot"],
            "候选策略或输入入口已变化，需要重新冻结",
        )
        if not target.strategy_id:
            raise ValueError("候选缺少策略身份")
        _, implementation, parameters = get_strategy(target.strategy_id)
        params = parameters.model_validate(target.strategy_parameters)
        return implementation(**params.model_dump())


def _convert(
    rule: Any,
    checkpoint: dict[str, Any],
    entries: list[BrokerStatementEntry],
    session: str,
    closes: dict[str, str],
    expected: dict[str, Any],
) -> dict[str, Any]:
    """转换仅触及规则状态。原票、客户引用、持仓和已消费成交由平台保留。"""
    imported = rule.accept_protected_state(
        checkpoint=deepcopy(checkpoint),
        entries=deepcopy(entries),
        session=session,
        closes=dict(closes),
    )
    encoded = json.loads(json.dumps(imported, allow_nan=False))
    if not isinstance(encoded, dict):
        raise ValueError("接收规则必须返回完整状态对象")
    rule.load_state(deepcopy(encoded))
    required(
        rule.dump_state() == encoded and set(rule.required()) == set(expected),
        "新策略回读或持仓责任不完整",
    )
    WorkingInstructions(checkpoint["instructions"])
    return encoded


def _save(path: Path, value: dict[str, Any]) -> None:
    """同一候选只能签收同一份交接内容，重试不能改写原件。"""
    if path.exists():
        if read_json(path) != value:
            raise ValueError("交接原件与当前证据冲突")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        publish_json(path, value)


def handoff(
    settings: Settings,
    directory: Path,
    sha256: str,
    session: str,
    close_feed: str,
    *,
    confirm_review: str | None = None,
    input_revision: str | None = None,
) -> dict[str, Any]:
    """预检或复验候选，按发布的真实用途签收材料或移交可执行发布。"""
    from qrs.deployment.controls.strategy_transfer import (
        commit_transfer,
        finish_registration,
        preflight_execution,
        verify_target,
    )

    record = verify_release(directory, sha256)
    target = load_deployment_manifest(directory / "deployment.yaml")
    registry = Deployments(settings)
    dep = target.deployment_id
    root = registry.directory(dep)
    if saved := finish_registration(
        registry, target, confirm_review, sha256, record["strategy_handoff"]
    ):
        return saved
    instance = registry.get(dep)
    origin = record["strategy_handoff"]["from_release"]
    link = successor(registry, instance, target, origin)["strategy_handoff"]
    binding = read_json(root / "releases" / (target.release_id + ".json"))
    required(
        record["strategy_handoff"] == binding["strategy_handoff"] == link
        and binding["release_id"] == target.release_id
        and binding["deployment_id"] == dep
        and binding["sha256"] == sha256
        and record["sender_protocol"] == 2
        and (input_revision is None) == target.observation_only,
        "换版发布、部署或交易日包与登记不一致",
    )
    rule = _registered_rule(settings, target, binding)
    symbols = sorted(
        set(target.symbols) - set(target.risk_limits.allocation_excluded_symbols)
    )
    opened, closed, closes = _prices(settings, session, close_feed, symbols)
    with reviewed_source(settings, dep) as (ledger, cp, verify):
        original = ledger.manifest
        required(
            registry.get(dep) == instance
            and successor(registry, instance, target, origin)["strategy_handoff"]
            == link
            and original.release_id == origin
            and original.risk_limits == target.risk_limits
            and original.observation.statement_start
            == target.observation.statement_start,
            "换版须保持原登记、原发布、风险边界和执行流水起点",
        )
        with closing(
            sqlite3.connect(ledger.database.as_uri() + "?mode=ro", uri=True)
        ) as db:
            db.execute("BEGIN")
            proof = verify(db)
            entries = [
                BrokerStatementEntry.model_validate_json(row[0])
                for row in db.execute(
                    "SELECT body FROM broker_statement_entries ORDER BY rowid"
                )
            ]
        required(
            set(proof["positions"]) <= closes.keys()
            and set(proof["retained"]) <= set(target.symbols),
            "候选未覆盖已有仓位",
        )
        converted = _convert(rule, cp, entries, session, closes, proof["positions"])
        if not target.observation_only:
            preflight_execution(
                root, target, rule, cp, opened, closed, input_revision, directory
            )
        receipt = dict(
            **(proof | link),
            to_release=target.release_id,
            target_sha256=sha256,
            close_feed=close_feed,
            closes=closes,
            session=session,
            input_revision=input_revision,
            rule_sha256=digest(converted),
            observations_only=target.observation_only,
            entries_sha256=digest([e.model_dump(mode="json") for e in entries]),
        )
        key = digest(receipt)
        verify_release(directory, sha256)
        with (
            writer_lock(ledger),
            closing(
                sqlite3.connect(ledger.database.as_uri() + "?mode=rw", uri=True)
            ) as db,
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            now = datetime.now(UTC)
            required(
                now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
                == session
                and now < opened
                and verify(db) == proof
                and receipt["entries_sha256"]
                == digest(
                    [
                        BrokerStatementEntry.model_validate_json(row[0]).model_dump(
                            mode="json"
                        )
                        for row in db.execute(
                            "SELECT body FROM broker_statement_entries ORDER BY rowid"
                        )
                    ]
                ),
                "交易日、资金或原票已变更",
            )
            verify_target(root, target, binding)
            if confirm_review is None:
                return dict(status="review", sha256=key, **receipt)
            required(confirm_review == key, "交接内容已变化，禁止沿用原确认")
            path = root / "strategy-handoffs" / target.release_id
            _save(
                path / "receipt.json",
                dict(sha256=key, review=receipt, rule_state=converted),
            )
            if target.observation_only:
                return dict(status="staged_halted", sha256=key, **receipt)
            commit_transfer(
                root, instance, db, cp, converted, receipt, entries, target, record, key
            )
            return dict(status="transferred_halted", sha256=key, **receipt)
