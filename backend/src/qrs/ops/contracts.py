"""定义纯进程编排合同，配置不包含交易策略或券商协议。"""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class HealthCheckSpec(BaseModel):
    """声明 HTTP、单列 SQLite 心跳或进程存活探针。"""

    model_config = ConfigDict(extra="forbid")
    type: Literal["http", "heartbeat", "process", "tcp", "bridge_http"] = "process"
    target: str = ""
    token_env: str | None = None
    query: str = ""
    max_age_seconds: float = Field(120, gt=0, allow_inf_nan=False)
    interval_seconds: float = Field(5, gt=0, allow_inf_nan=False)
    startup_seconds: float = Field(60, ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_target(self):
        """启动子进程之前拒绝确定不可用的探针配置。"""
        from urllib.parse import urlsplit

        if self.type != "process" and not self.target.strip():
            raise ValueError("探针缺少目标")
        if self.type == "heartbeat" and not self.query.strip():
            raise ValueError("心跳探针缺少查询")
        if self.type == "tcp":
            endpoint = urlsplit("//" + self.target)
            if not endpoint.hostname or not endpoint.port or endpoint.path:
                raise ValueError("TCP 探针需要主机和端口")
        if self.type in {"http", "bridge_http"}:
            url = urlsplit(self.target)
            if url.scheme not in {"http", "https"} or not url.hostname or url.port == 0:
                raise ValueError("HTTP 探针地址无效")
        if self.type == "bridge_http" and not self.token_env:
            raise ValueError("桥接探针缺少认证配置")
        return self


class RestartPolicy(BaseModel):
    """配置基础设施退避与有状态服务的显式停止钩子。"""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["backoff", "never_auto_restart_armed"] = "backoff"
    backoff_seconds: list[float] = Field(default_factory=lambda: [3.0, 10.0, 30.0])
    max_restarts_in_window: int = Field(default=5, ge=1)
    window_seconds: float = Field(default=600, gt=0)
    disarm_command: list[str] = Field(default_factory=list)


class ServiceSpec(BaseModel):
    """校验服务身份、显式参数及两级保活硬边界。"""

    model_config = ConfigDict(extra="forbid")
    service_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    display_name: str | None = Field(default=None, min_length=1)
    deployment_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]+$")
    observation_release: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
    )
    tier: Literal["infra", "trading_stateful"]
    command: list[str] = Field(min_length=1)
    cwd: str
    env_file: str | None = None
    healthcheck: HealthCheckSpec = Field(default_factory=HealthCheckSpec)
    restart_policy: RestartPolicy = Field(default_factory=RestartPolicy)
    log_rotation: dict[str, int] = Field(
        default_factory=lambda: {"bytes": 20_000_000, "files": 5}
    )

    @model_validator(mode="after")
    def safe_policy(self) -> "ServiceSpec":
        """有状态服务必须声明禁止自动恢复及真实停单钩子。"""
        if self.observation_release and (
            not self.deployment_id or self.tier != "trading_stateful"
        ):
            raise ValueError("持续观察必须绑定部署和有状态服务")
        policy = self.restart_policy
        if (policy.mode == "backoff") != (self.tier == "infra"):
            raise ValueError("保活模式必须与服务级别一致")
        if self.tier == "trading_stateful" and not policy.disarm_command:
            raise ValueError("有状态服务须声明停单命令")
        if not policy.backoff_seconds or min(policy.backoff_seconds) < 0:
            raise ValueError("退避间隔必须非负且不能为空")
        if (
            set(self.log_rotation) != {"bytes", "files"}
            or min(self.log_rotation.values()) < 1
        ):
            raise ValueError("日志大小和份数必须为正数")
        return self


@dataclass
class ServiceRuntimeRow:
    """保存单表运行投影，所有时间统一使用 UTC ISO 格式。"""

    service_id: str
    tier: str
    desired_state: str = "stopped"
    actual_state: str = "stopped"
    pid: int | None = None
    started_at: str | None = None
    last_health_ok_at: str | None = None
    restart_count_window: int = 0
    last_exit_code: int | None = None
    last_error_summary: str | None = None
    next_restart_at: str | None = None
    updated_at: str = ""

    supervisor_pid: int | None = None
    supervisor_instance: str | None = None
    process_instance: str | None = None
    launch_digest: str | None = None
    probe_interval: str | None = None
