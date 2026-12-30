"""按正式部署登记定位持久化账户停单状态。"""

from qrs.brokers.risk.stop import KillSwitchStore, control_chain


def deployment_kill_switch(settings, deployment_id: str) -> KillSwitchStore:
    """由正式登记账户定位唯一状态库，禁止猜测账户或新建部署。"""
    from qrs.deployment.definition.deployment_registry import Deployments

    deployment = Deployments(settings).get(deployment_id)
    return KillSwitchStore(switch_database(settings, deployment))


def switch_database(settings, deployment):
    """用已核实的登记定位账户控制库。不得跨账户沿用连接或本机否决。"""
    return (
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

    class FailureReview(BaseModel):
        """明确签认本次原件，未保存专门故障类型的旧场次还须逐案说明。"""

        model_config = ConfigDict(extra="forbid", strict=True)
        operator: str = Field(min_length=1)
        reason: str = Field(min_length=1)
        evidence: dict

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
        reviewed_failure_at: AwareDatetime | None = None
        failure_review: FailureReview | None = None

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
        from qrs.brokers.accounts.ownership import snapshot_digest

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
        identity = observation.get("account", {}).get("account_id")
        reasons = {
            "strategy_session_stopping",
            "strategy_session_finished_requires_review",
        }
        expected = "strategy_session_stopping"
        if guard.reviewed_failure_at is not None or guard.failure_review is not None:
            review = guard.failure_review
            if (
                instance.metadata.get("broker_kind") != "alpaca"
                or review is None
                or not review.reason.strip()
                or review.operator != operator
                or not operator.strip()
                or operator == "system"
                or previous.triggered_at != guard.reviewed_failure_at
                or not guard.history_version
                or not guard.history_start
                or not guard.history_end
                or len(stops) < 3
                or [row.reason for row in stops[1:3]]
                != [
                    "strategy_session_stopping",
                    "strategy_session_finished_requires_review",
                ]
            ):
                raise PermissionError("未核对独立模拟异常停机及后续结清")
            from qrs.deployment.controls.release_handoff import (
                interrupted_fill_evidence,
            )

            evidence = interrupted_fill_evidence(
                registry, deployment_id, guard.release, db, last_arm + 2
            )
            if (
                review.evidence != evidence
                or datetime.fromisoformat(evidence["history_start"])
                != guard.history_start
                or datetime.fromisoformat(evidence["history_end"]) != guard.history_end
            ):
                raise PermissionError("原票、已核清逐笔、故障或目标交接与复核不符")
            expected = "strategy_runtime_failed:ValueError"
            reasons = {"unfinished_strategy_shutdown"}
        if instance.metadata.get("broker_kind") == "alpaca":
            if (
                not isinstance(identity, str)
                or not identity.strip()
                or observation.get("release_id") != guard.release
                or observation.get("positions") != []
            ):
                raise PermissionError("Alpaca 模拟接续需要目标发布的整户空仓快照")
            identity = snapshot_digest("alpaca", identity)
        if (
            len(events) != guard.stop_event
            or last_arm < 0
            or not stops
            or stops[0] != previous
            or previous.reason != expected
            or any(
                item.operator != "system" or item.trigger_source != "manual"
                for item in stops
            )
            or any(
                item.reason not in reasons
                for item in (stops[3:] if guard.reviewed_failure_at else stops)
            )
            or sender != (deployment_id, guard.release, guard.release)
            or observation.get("positions_complete") is not True
            or observation.get("open_orders") != []
            or identity != instance.account_digest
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

        if evidence.exists(db) or guard.history_version is not None:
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
