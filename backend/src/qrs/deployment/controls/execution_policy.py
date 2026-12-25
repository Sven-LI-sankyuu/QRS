"""定义部署显式执行权限。"""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class ExecutionPolicy(BaseModel):
    """发布显式声明下单授权和交易终端的人工启用要求。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    allow_order_submission: bool = False
    require_human_arm: bool = True
    session_scoped: bool = False
    authorization_expires_at: AwareDatetime | None = Field(
        default=None,
        strict=False,
        description="本发布新增风险授权的绝对到期时刻；到期后仅保留显式减仓能力。",
    )


def wait_for_release_authorization(settings, manifest, registry):
    """等待已绑定发布的生命周期与停单开关放行，截止或部署结束时明确失败。"""
    import time
    from datetime import UTC, datetime

    from qrs.deployment.controls.kill_switch import deployment_kill_switch

    expires = manifest.execution_policy.authorization_expires_at
    if expires is None:
        raise ValueError("受管等待授权必须冻结明确的授权截止时刻")
    switch = deployment_kill_switch(settings, manifest.deployment_id)
    while True:
        if datetime.now(UTC) >= expires:
            raise PermissionError("execution_authorization_expired")
        state = registry.control(manifest.deployment_id)["state"]
        if state == "ended":
            raise PermissionError("deployment_ended")
        if state == "active" and switch.status().state != "halted":
            return
        time.sleep(1)
