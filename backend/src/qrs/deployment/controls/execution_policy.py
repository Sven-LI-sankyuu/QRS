"""定义部署显式执行权限。"""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class ExecutionPolicy(BaseModel):
    """发布显式声明下单授权和交易终端的人工启用要求。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    allow_order_submission: bool = False
    require_human_arm: bool = True
    session_scoped: bool = False
    cycle_sessions: tuple[str, ...] = Field(
        default=(),
        strict=False,
        exclude_if=lambda value: not value,
        description="只批准清单列出的连续交易日。周期还须按账户和发布摘要单独签收。",
    )
    protection_recheck_seconds: int = Field(
        default=0,
        ge=0,
        le=60,
        exclude_if=lambda value: not value,
        description="从原缺口起算的总秒数。未写出保护最多重查十二次，首次止损仅可续一次。允许核实配对退出失效后的原票恢复。",
    )
    protection_expires_at: AwareDatetime | None = Field(
        default=None,
        strict=False,
        exclude_if=lambda value: value is None,
        description="原有持仓补足长期止损的独立截止时刻，不授权普通退出。",
    )
    authorization_expires_at: AwareDatetime | None = Field(
        default=None,
        strict=False,
        description="本发布普通发单的绝对截止时刻，人工确认的操作另行核实。",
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
