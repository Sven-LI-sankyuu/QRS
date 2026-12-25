"""按正式部署登记定位持久化账户停单状态。"""

from qrs.brokers.risk.stop import KillSwitchStore, control_chain


def deployment_kill_switch(settings, deployment_id: str) -> KillSwitchStore:
    """由正式登记账户定位唯一状态库，禁止猜测账户或新建部署。"""
    from qrs.deployment.definition.deployment_registry import Deployments

    deployment = Deployments(settings).get(deployment_id)
    return KillSwitchStore(
        settings.storage_root
        / "broker_trading"
        / deployment.environment
        / deployment.account_digest
        / "state.sqlite3"
    )


def resume_paper_session(settings, deployment_id, path, operator):
    """在显式授权的模拟盘交接后，按未变化的暂停版本和收盘停单事件接续一次。"""
    import json
    from datetime import UTC, datetime, timedelta

    from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

    from qrs.deployment.definition.deployment_registry import Deployments

    class Guard(BaseModel):
        """封存调用方完成账户复核时的身份、版本和短时有效期。"""

        model_config = ConfigDict(extra="forbid", strict=True)
        deployment: str
        account_digest: str
        release: str = Field(min_length=1)
        revision: int = Field(gt=0)
        stop_event: int = Field(gt=0)
        observed_at: AwareDatetime
        deadline: AwareDatetime
        history_start: AwareDatetime | None = None
        history_end: AwareDatetime | None = None
        history_version: str | None = None

    guard = Guard.model_validate_json(path.read_bytes())
    registry = Deployments(settings)
    instance = registry.get(deployment_id)
    now = datetime.now(UTC)
    if (
        instance.environment != "paper"
        or deployment_id != guard.deployment
        or instance.account_digest != guard.account_digest
        or not guard.observed_at
        <= now
        < guard.deadline
        <= guard.observed_at + timedelta(seconds=60)
        or not any(
            r["release_id"] == guard.release for r in registry.releases(deployment_id)
        )
    ):
        raise PermissionError("接续需要同一模拟账户、已登记发布和有效核对时间")
    switch = deployment_kill_switch(settings, deployment_id)
    if switch.status().state != "halted":
        raise PermissionError("接续前账户必须停单")

    def activate(db, previous):
        """取得账户锁且停单序号仍有效后，按原暂停意图切换。"""
        events = control_chain(db)
        last_arm = max(
            (i for i, (_, item, _) in enumerate(events) if item.state == "armed"),
            default=-1,
        )
        stops = [item for _, item, _ in events[last_arm + 1 :]]
        sender = db.execute(
            "SELECT deployment,release,journal FROM active_sender WHERE id=1"
        ).fetchone()
        row = db.execute(
            "SELECT body FROM broker_observations ORDER BY at DESC LIMIT 1"
        ).fetchone()
        observation = json.loads(row[0]) if row else {}
        if (
            len(events) != guard.stop_event
            or last_arm < 0
            or not stops
            or stops[0] != previous
            or previous.reason != "strategy_session_stopping"
            or any(
                item.operator != "system"
                or item.trigger_source != "manual"
                or item.reason
                not in {
                    "strategy_session_stopping",
                    "strategy_session_finished_requires_review",
                }
                for item in stops
            )
            or sender != (deployment_id, guard.release, guard.release)
            or observation.get("positions_complete") is not True
            or observation.get("open_orders") != []
            or observation["account"]["account_id"] != instance.account_digest
            or datetime.fromisoformat(observation["account"]["observed_at"])
            != guard.observed_at
            or any(
                db.execute(
                    f"SELECT 1 FROM {table} WHERE result IS NULL LIMIT 1"
                ).fetchone()
                for table in ("broker_submissions", "broker_cancellations")
            )
            or datetime.now(UTC) >= guard.deadline
        ):
            raise PermissionError("停单证据、账户观察、发送者或截止时间变化，保持停单")
        from qrs.brokers.accounts import evidence

        if evidence.exists(db):
            if (
                not guard.history_start
                or not guard.history_end
                or not guard.history_version
                or not instance.baseline_at
                <= guard.history_start
                < guard.history_end
                <= guard.observed_at
                or evidence.handoff_version(db, guard.history_start, guard.history_end)
                != guard.history_version
            ):
                raise PermissionError("接续核验后原票或历史证据变化")
        active = registry.transition(
            deployment_id,
            "active",
            f"按授权接续模拟发布 {guard.release}",
            paused_revision=guard.revision,
        )
        if registry.control(deployment_id) != active or not registry.permits_submission(
            deployment_id, datetime.now(UTC)
        ):
            raise PermissionError("部署安排或业务期间已变化")

        if datetime.now(UTC) >= guard.deadline:
            raise PermissionError("核对凭证已经过期，保持停单")

    state = switch.resume(confirm=True, operator=operator, guard=activate)
    return state.model_dump(mode="json")
