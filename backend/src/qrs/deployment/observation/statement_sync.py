"""按报表可用窗口增量获取账户日报，验账后交给既有观察写者发布。

任务只处理已显式接入且配置了凭据的账户，持久保存重试、失败与等待发布状态。
网络在独立下载子进程执行；报表和策略运行、下单权限保持独立。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from qrs.brokers.adapters.ibkr.ibkr_statements import (
    FLEX_HOSTS,
    fetch_statement,
    next_release,
    statement_status,
    target_date,
)
from qrs.config import Settings
from qrs.data.transport.download_transport import AuthorizedDownloadSession
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.observation.observation_contracts import read_generation
from qrs.io import read_json
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock

from .statement_observation import publish_statement
from .statement_sources import publish_statement_source


def sync_path(settings: Settings, instance: Deployment) -> Path:
    """账户同步进度与原文使用相同环境、账户隔离目录。"""
    return (
        settings.storage_root
        / "trading_statements"
        / instance.environment
        / instance.account_digest
        / "sync.json"
    )


def published_through(
    settings: Settings, instance: Deployment
) -> tuple[date | None, set[str]]:
    """只承认已发布观察代中的原件，不把下载成功或未消费引用当成已同步。"""
    directory = settings.storage_root / "deployment_views" / instance.deployment_id
    if not (directory / "latest.json").exists():
        return None, set()
    published = read_generation(directory)
    sources = published.get("statement_sources", [])
    days, digests = [], set()
    root = sync_path(settings, instance).parent
    for source in sources:
        sha = source["sha256"]
        receipt = read_json(root / "reports" / sha / "manifest.json")
        if (
            receipt["sha256"] != sha
            or receipt["account_digest"] != instance.account_digest
        ):
            raise ValueError("已发布报表原件清单身份不符")
        days.append(datetime.strptime(receipt["toDate"], "%Y%m%d").date())
        digests.add(sha)
    return max(days) if days else None, digests


def save_state(
    settings: Settings, instance: Deployment, value: dict[str, Any], now: datetime
) -> dict[str, Any]:
    """原子保存实际检查、尝试及发布状态，失败不会提升成功日期。"""
    value = dict(
        value, deployment_id=instance.deployment_id, updated_at=now.isoformat()
    )
    atomic_json(sync_path(settings, instance), value)
    return value


def sync_request(
    settings: Settings, instance: Deployment, now: datetime, *, force: bool = False
) -> dict[str, Any] | None:
    """计算增量期间；没有新日期时只检查已有事实，不重复访问券商。"""
    registry = Deployments(settings)
    if registry.control(instance.deployment_id)["state"] == "ended":
        return None
    path = sync_path(settings, instance)
    state = read_json(path) if path.exists() else {}
    if state.get("enabled") is False:
        return None
    through, digests = published_through(settings, instance)
    if through is None:
        return None
    config = statement_status(
        environment=instance.environment, account_digest=instance.account_digest
    )
    if config["status"] != "configured_unverified":
        return None
    target = target_date(now)
    if not force and state.get("status") == "blocked":
        return None
    waiting = state.get("source_sha256")
    if waiting and waiting in digests and state.get("status") == "waiting_observer":
        state.update(
            status="succeeded",
            last_success_at=now.isoformat(),
            error=None,
            error_type=None,
            failure_count=0,
        )
    if waiting and waiting not in digests and state.get("status") == "waiting_observer":
        if (
            now - datetime.fromisoformat(state["last_attempt_at"])
        ).total_seconds() > 300:
            save_state(
                settings,
                instance,
                dict(
                    state,
                    status="blocked",
                    error="已验账报表尚未被部署观察发布",
                    error_type="TimeoutError",
                ),
                now,
            )
        return None
    if not force and (
        state.get("status") == "retry_wait"
        and state.get("target_date") == target.isoformat()
        and datetime.fromisoformat(state["next_attempt_at"]) > now
    ):
        return None
    refresh = force or (
        state.get("status") == "retry_wait"
        and state.get("refresh_requested")
        and state.get("target_date") == target.isoformat()
    )
    if through >= target and not refresh:
        save_state(
            settings,
            instance,
            dict(
                state,
                status="up_to_date",
                report_through=through.isoformat(),
                target_date=target.isoformat(),
                next_attempt_at=next_release(now),
                error=None,
                error_type=None,
                failure_count=0,
            ),
            now,
        )
        return None
    start = target if refresh else through + timedelta(days=1)
    while start.weekday() >= 5:
        start += timedelta(days=1)
    if (target - start).days >= 365:
        raise ValueError("账户报表增量超过365天，须先显式分段补齐")
    return dict(
        start=start.isoformat(),
        end=target.isoformat(),
        previous=state,
        refresh=bool(refresh),
        report_through=through.isoformat(),
    )


def set_statement_updates(
    settings: Settings, deployment_id: str, enabled: bool
) -> dict[str, Any]:
    """显式启停指定账户的日报维护，保留凭据、历史事实和同步审计。"""
    instance = Deployments(settings).get(deployment_id)
    path = sync_path(settings, instance)
    with exclusive_lock(path.with_suffix(".lock"), wait=True):
        state = read_json(path) if path.exists() else {}
        now = datetime.now(UTC)
        return save_state(
            settings,
            instance,
            dict(
                state,
                enabled=enabled,
                status="ready" if enabled else "disabled",
                next_attempt_at=next_release(now) if enabled else None,
                control_updated_at=now.isoformat(),
            ),
            now,
        )


def record_failure(
    settings: Settings,
    instance: Deployment,
    state: dict[str, Any],
    error: Exception,
    now: datetime,
) -> dict[str, Any]:
    """仅对连接和报表生成超时退避；财务、身份和权限错误保持阻塞。"""
    retryable = isinstance(error, TimeoutError) or (
        isinstance(error, RuntimeError)
        and ("HTTP连接失败" in str(error) or "HTTP失败，状态码=5" in str(error))
    )
    count = int(state.get("failure_count", 0)) + 1
    return save_state(
        settings,
        instance,
        dict(
            state,
            status="retry_wait" if retryable else "blocked",
            failure_count=count,
            target_date=state.get("target_date") or target_date(now).isoformat(),
            error=str(error),
            error_type=type(error).__name__,
            next_attempt_at=(
                now + timedelta(minutes=(15, 30, 60, 120, 240)[min(count - 1, 4)])
            ).isoformat()
            if retryable
            else None,
        ),
        now,
    )


def sync_once(
    settings: Settings, deployment_id: str, *, force: bool = False
) -> dict[str, Any]:
    """下载、完整验账并发布一个账户；不打开网关或修改执行账本。"""
    instance = Deployments(settings).get(deployment_id)
    path = sync_path(settings, instance)
    with exclusive_lock(path.with_suffix(".lock"), wait=True):
        now = datetime.now(UTC)
        request = sync_request(settings, instance, now, force=force)
        if request is None:
            return read_json(path) if path.exists() else dict(status="not_enabled")
        state = dict(
            request["previous"],
            status="running",
            # 错误描述属于前一次尝试。新尝试仍沿用连续失败次数，核验成功后再清零。
            error=None,
            error_type=None,
            last_attempt_at=now.isoformat(),
            target_date=request["end"],
            refresh_requested=request["refresh"],
            report_through=request["report_through"],
            next_attempt_at=None,
        )
        save_state(settings, instance, state, now)
        session = None
        try:
            authorization = (
                settings.runtime_root / "ibkr-flex-download-authorization.json"
            )
            if authorization.exists():
                if set(read_json(authorization)["allowed_domains"]) != FLEX_HOSTS:
                    raise ValueError("Flex下载授权必须精确限制两个官方域名")
                session = AuthorizedDownloadSession(
                    authorization, settings=settings, provider_id="ibkr_flex"
                )
            receipt = fetch_statement(
                date.fromisoformat(request["start"]),
                date.fromisoformat(request["end"]),
                environment=instance.environment,
                expected_account_digest=instance.account_digest,
                max_requests=4,
                refresh=request["refresh"],
                session=session,
            )
            publish = (
                publish_statement
                if instance.metadata.get("observation_source") == "statement"
                else publish_statement_source
            )
            imported = publish(settings, deployment_id, Path(receipt["xml_path"]))
            # 暂停执行期间可能没有常驻观察进程。复用同一观察锁与水位，只投影本地事实。
            if (
                instance.metadata.get("observation_source") == "execution"
                and Deployments(settings).control(deployment_id)["state"] == "paused"
            ):
                from .broker_observation import publish_broker_observation

                publish_broker_observation(settings, deployment_id)
            through, digests = published_through(settings, instance)
            status = "succeeded" if receipt["sha256"] in digests else "waiting_observer"
            return save_state(
                settings,
                instance,
                dict(
                    state,
                    status=status,
                    source_sha256=receipt["sha256"],
                    report_through=through.isoformat() if through else None,
                    last_download_at=datetime.now(UTC).isoformat(),
                    last_success_at=datetime.now(UTC).isoformat()
                    if status == "succeeded"
                    else state.get("last_success_at"),
                    failure_count=0,
                    import_status=imported["status"],
                ),
                datetime.now(UTC),
            )
        except (ValueError, RuntimeError, OSError) as error:
            return record_failure(settings, instance, state, error, datetime.now(UTC))
        finally:
            if session is not None:
                session.close()


if __name__ == "__main__":
    import argparse
    import json

    from qrs.config import get_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment_id")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    result = sync_once(get_settings(), args.deployment_id, force=args.force)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(1 if result["status"] in {"blocked", "retry_wait"} else 0)
