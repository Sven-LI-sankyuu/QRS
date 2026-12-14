"""把已归档的官方日报发布到现有部署账户视图，不创建执行 Run。

单一写入者验证每份原件后追加账户历史，原子发布同一代清单。状态查询比较报表
日期和官方可用窗口，不伪造实时行情、策略心跳或交易许可。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from qrs.brokers.adapters.ibkr.flex_account import account_statement, adapt_activity
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.observation.account_summary import (
    ACCOUNT_SUMMARY_SCHEMA,
    summarize_account,
)
from qrs.deployment.observation.observation_contracts import (
    ObservationView,
    generation_access,
    read_generation,
)
from qrs.io import read_json, sha256_file
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock

from .observation_history import append_history
from .statement_sources import load_activity

STATEMENT_PROJECTION_SCHEMA = 3


def _digest(value: Any) -> str:
    """确定已解析事实的稳定身份。"""
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _snapshot_identity(row: dict[str, Any]) -> tuple[Any, ...]:
    """比较必须相同的经济事实，未知持仓可由新的正式原件补充。"""
    return row["account"]["equity"], row["account"]["currency"]


def publish_statement(
    settings: Settings, deployment_id: str, xml_file: Path
) -> dict[str, Any]:
    """从内容寻址归档导入官方报表，重复原件幂等，历史冲突明确失败。"""
    registry = Deployments(settings)
    instance = registry.get(deployment_id)
    bounded = registry.bounded(deployment_id)
    summary_scope = bounded.model_dump(mode="json")
    if instance.metadata.get("observation_source") != "statement":
        raise ValueError("部署未显式登记为官方报表观察")
    root = (
        settings.storage_root
        / "trading_statements"
        / instance.environment
        / instance.account_digest
    )
    xml_file = xml_file.resolve()
    if not xml_file.is_relative_to((root / "reports").resolve()):
        raise ValueError("报表须先归档到所属账户的官方原文目录")
    receipt_path = xml_file.parent / "manifest.json"
    receipt = read_json(receipt_path)
    if (
        receipt["sha256"] != sha256_file(xml_file)
        or receipt["account_digest"] != instance.account_digest
    ):
        raise ValueError("官方原件与所属账户归档摘要不符")
    directory = settings.storage_root / "deployment_views" / deployment_id
    with exclusive_lock(directory / "observer.lock"):
        previous = (
            read_generation(directory) if (directory / "latest.json").exists() else None
        )
        state = (
            read_generation(directory, private=True) if previous else {"statements": []}
        )
        exists = any(
            item["sha256"] == receipt["sha256"] for item in state["statements"]
        )
        if (
            exists
            and state.get("account_summary_scope") == summary_scope
            and (previous.get("account_summary") or {}).get("schema_version")
            == ACCOUNT_SUMMARY_SCHEMA
            and state.get("projection_schema") == STATEMENT_PROJECTION_SCHEMA
        ):
            return {
                "status": "reused",
                "revision": previous["revision"],
                "deployment_id": deployment_id,
            }
        sources = (
            state["statements"]
            if exists
            else [*state["statements"], {**receipt, "xml_path": str(xml_file)}]
        )
        snapshots: dict[str, dict[str, Any]] = {}
        for source in sources:
            path = Path(source["xml_path"])
            if sha256_file(path) != source["sha256"]:
                raise ValueError("已发布报表原件发生改写")
            parsed = account_statement(
                path.read_bytes(), instance.account_digest, instance.calendar
            )
            if (
                parsed["environment"] != instance.environment
                or parsed["currency"] != instance.currency
            ):
                raise ValueError("官方报表环境或基础币种与部署不符")
            for fact in parsed["snapshots"]:
                if datetime.fromisoformat(fact["at"]) < instance.baseline_at:
                    continue
                fact = {**fact, "observed_at": source["received_at"]}
                fact["source_digest"] = _digest(fact)
                old = snapshots.get(fact["at"])
                if old is not None:
                    if _snapshot_identity(old) != _snapshot_identity(fact):
                        raise ValueError("官方历史净值修订冲突，须审核后另行处理")
                    if old["account"]["positions_complete"]:
                        if (
                            fact["account"]["positions_complete"]
                            and old["positions"] != fact["positions"]
                        ):
                            raise ValueError("官方历史持仓修订冲突，须审核后另行处理")
                        continue
                snapshots[fact["at"]] = fact
        report = adapt_activity(
            load_activity(settings, instance, sources), instance.calendar
        )
        ordered = sorted(snapshots.values(), key=lambda row: row["at"])
        if (
            not ordered
            or datetime.fromisoformat(ordered[0]["at"]) != instance.baseline_at
        ):
            raise ValueError("首份实际净值与部署期初锚点不符")
        revision = previous["revision"] + 1 if previous else 1
        latest = ordered[-1]
        for snapshot in ordered:
            row = dict(
                snapshot,
                row_key="statement:" + snapshot["source_digest"],
                kind="snapshot",
                recorded_at=snapshot["observed_at"],
                source_sequence=0,
                source_run_id="account-snapshot",
                deployment_id=deployment_id,
            )
            append_history(
                directory / "history" / snapshot["at"][:10] / "snapshots.parquet", [row]
            )
        generated = datetime.now(UTC).isoformat()
        health = dict(
            status="healthy",
            phase="statement_only",
            runtime_state="not_started",
            execute=False,
            can_open=False,
            services={},
            issues=[],
            last_market_minute=None,
            last_strategy_minute=None,
            incomplete_transactions=None,
        )
        account = latest["account"]
        view = ObservationView(
            observation_source="statement",
            view_id=str(revision),
            run_id=None,
            deployment_id=deployment_id,
            trading_name=instance.name,
            instance=instance.model_dump(mode="json"),
            strategy_id=instance.strategy_id,
            environment=instance.environment,
            account_key=instance.environment + ":" + instance.account_digest,
            account_digest=instance.account_digest,
            created_at=instance.started_at.isoformat(),
            generated_at=generated,
            as_of=latest["at"],
            source_sequence=revision,
            source_digest=latest["source_digest"],
            calendar=instance.calendar,
            timezone=instance.timezone,
            health=health,
            account=account,
            positions=latest["positions"],
            strategy=dict(
                equity=None,
                cash=None,
                allocated_capital=None,
                currency=instance.currency,
                position_count=0,
                valuation_complete=False,
                fee_pending_count=0,
                market=None,
            ),
            candidates=[],
            decisions=[],
            orders=[],
            executions=[],
            statement_tables=report["tables"],
        )
        published = dict(
            deployment_id=deployment_id,
            instance=instance.model_dump(mode="json"),
            revision=revision,
            history_revision=revision,
            generated_at=generated,
            control=registry.control(deployment_id),
            bindings=[],
            # 报表覆盖整户组合，不能用最后一天持仓数推断单标的策略。
            activity_scope="portfolio",
            review_symbols=sorted(
                {p["symbol"] for row in ordered for p in row["positions"]}
            ),
            source_watermarks={},
            snapshot_digests=[row["source_digest"] for row in ordered],
            execution_view=view.model_dump(mode="json"),
            orders=[],
            manual_estimate_source=None,
            execution_handoff=None,
            statement_sources=[
                {k: v for k, v in s.items() if k != "xml_path"} for s in sources
            ],
        )
        published["account_summary"], _ = summarize_account(
            bounded,
            [
                row
                for row in ordered
                if bounded.end_exclusive is None
                or datetime.fromisoformat(row["at"]) < bounded.end_exclusive
            ],
        )
        generation = uuid4().hex
        target = directory / "generations" / generation
        atomic_json(target / "view.json", published)
        atomic_json(
            target / "state.json",
            {
                "statements": sources,
                "account_summary_scope": summary_scope,
                "projection_schema": STATEMENT_PROJECTION_SCHEMA,
            },
        )
        manifest = {
            "generation": generation,
            "files": {
                name: sha256_file(target / name) for name in ["view.json", "state.json"]
            },
        }
        atomic_json(target / "manifest.json", manifest)
        with generation_access(directory, write=True):
            atomic_json(directory / "latest.json", manifest)
        return dict(
            status="published",
            revision=revision,
            deployment_id=deployment_id,
            snapshots=len(ordered),
            source_sha256=receipt["sha256"],
            orders_enabled=False,
        )


def statement_status(settings: Settings, published: dict[str, Any]) -> dict[str, Any]:
    """按官方报表可用日判断资料时效，订单门禁始终关闭。"""
    from qrs.strategy.definition.registry import strategy_read_descriptor

    registry = Deployments(settings)
    instance = registry.get(published["deployment_id"])
    control = registry.control(instance.deployment_id)
    now = datetime.now(UTC)
    from .statement_sources import expected_report_date

    expected_day = expected_report_date(instance, now)
    if expected_day is None:
        raise ValueError("报表来源缺少可用日历")
    expected = expected_day.isoformat()
    actual = published["execution_view"]["as_of"][:10]
    stale = actual < expected
    issues = (
        [
            dict(
                source="account",
                code="account_data_lagging",
                message=f"账户数据截至 {actual}，当前应覆盖 {expected}",
            )
        ]
        if stale
        else []
    )
    from qrs.deployment.query.statement_sync import sync_status

    synchronization = sync_status(settings, instance, now)
    issues.extend(synchronization["issues"])
    return dict(
        deployment_id=instance.deployment_id,
        name=instance.name,
        strategy_id=instance.strategy_id,
        strategy_name=strategy_read_descriptor(settings, instance.strategy_id)[0].name
        if instance.strategy_id
        else "账户观察",
        environment=instance.environment,
        lifecycle=control["state"],
        execution_gate=dict(
            state="disarmed",
            block_reasons=[dict(code="orders_disabled", message="订单开关关闭")],
        ),
        health=dict(
            status="stale" if stale else "degraded" if issues else "ok",
            active_issues=issues,
            warnings=synchronization["warnings"],
            observer_updated_at=published["generated_at"],
        ),
        revision=published["revision"],
        data_revision=f"{published['revision']}:{expected}:{control['revision']}",
        view_revision=str(published["revision"]),
        as_of=published["execution_view"]["as_of"],
        generated_at=published["generated_at"],
        extensions=[synchronization["extension"]]
        if synchronization["extension"]
        else [],
        capabilities=dict(candidates=False),
    )
