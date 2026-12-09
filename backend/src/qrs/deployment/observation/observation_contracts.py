"""定义独立观察服务、公开视图和平台共用报告的合同。

观察配置引用冻结运行或活动发布；公开结果只携带脱敏身份及结构化业务数据。
策略报告片段、前端和通知共用报告，不传递券商连接或秘密。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.io import read_json, read_yaml
from qrs.notifications.reports import TradingReport


class ObservationConfig(BaseModel):
    """配置独立观察进程的数据入口和资源上限。"""

    model_config = ConfigDict(extra="forbid")
    runner_file: Path | None = None
    active_release_file: Path | None = None
    supervisor_directory: Path | None = None
    output_directory: Path
    snapshot_directory: Path | None = None
    poll_seconds: float = Field(default=5, ge=1, le=60)
    batch_size: int = Field(default=500, ge=1, le=10000)
    batches_per_tick: int = Field(default=20, ge=1, le=100)
    producer_mode: Literal["legacy", "integrated"] = "legacy"
    runner_env_file: Path | None = None
    retain_generations: int = Field(default=12, ge=3, le=100)

    @model_validator(mode="after")
    def one_source(self) -> ObservationConfig:
        """要求唯一显式运行入口。"""
        if (self.runner_file is None) == (self.active_release_file is None):
            raise ValueError("必须且只能提供 runner_file 或 active_release_file")
        return self


class ObservationView(BaseModel):
    """限定公开查询视图的顶层字段并校验非有限数值。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    schema_version: Literal["1.0"] = "1.0"
    deployment_id: str | None = None
    trading_name: str | None = None
    instance: dict[str, Any] | None = None
    lifecycle: str | None = None
    source_watermarks: dict[str, Any] = Field(default_factory=dict)
    calendar: str = "XNYS"
    timezone: str = "America/New_York"
    session_date: str | None = None
    view_id: str
    run_id: str | None
    observation_source: Literal["execution", "statement", "broker"] = "execution"
    statement_tables: list[dict[str, Any]] = Field(default_factory=list)
    strategy_id: str | None
    environment: str
    account_key: str
    account_digest: str
    created_at: str
    generated_at: str
    as_of: str | None
    source_sequence: int
    source_digest: str | None
    health: dict[str, Any]
    account: dict[str, Any]
    strategy: dict[str, Any]
    positions: list[dict[str, Any]]
    candidates: list[dict[str, Any]]
    decisions: list[dict[str, Any]]
    orders: list[dict[str, Any]]
    executions: list[dict[str, Any]]
    report: TradingReport | None = None

    @model_validator(mode="after")
    def resolve_session_date(self) -> ObservationView:
        """由服务端按实例交易日归属提供当前日期，旧投影读取时同样计算。"""
        from qrs.data.instruments.calendar import session_date

        instance = self.instance or {}
        self.session_date = session_date(
            self.account.get("as_of") or self.as_of or self.created_at,
            instance.get("calendar", self.calendar),
            instance.get("timezone", self.timezone),
        )
        return self


def load_observation_config(path: Path) -> ObservationConfig:
    """将配置内所有路径固定为相对配置文件的位置。"""
    raw = read_yaml(path)
    for key in (
        "runner_file",
        "active_release_file",
        "supervisor_directory",
        "output_directory",
        "snapshot_directory",
        "runner_env_file",
    ):
        if raw.get(key) is not None:
            raw[key] = (path.resolve().parent / raw[key]).resolve()
    return ObservationConfig.model_validate(raw)


@contextmanager
def generation_access(directory: Path, *, write: bool = False) -> Iterator[None]:
    """协调观察代读取与发布清理，读者完成校验前保留其目录。"""
    descriptor = os.open(directory / "generation.lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def startup_producers_healthy(services: dict[str, Any]) -> bool:
    """核验有界启动观察；已核验的输入准备进度支持继续观察，数据门禁保持独立。"""
    inputs = services.get("inputs", {})
    return services.get("service", {}).get("healthy") is True and (
        services.get("service", {}).get("integrated_producer") is True
        or inputs.get("healthy") is True
        or inputs.get("preparation_verified") is True
        and inputs.get("identity_matches") is True
    )


def verified_waiting_handoff(
    handoff: dict[str, Any] | None, run_id: str, now: datetime
) -> bool:
    """统一核验未绑定新运行的盘前等待，固定期限及同代监督缺一即失败。"""
    if handoff is None or handoff.get("state") not in {
        "waiting_for_run",
        "starting_run",
    }:
        return False
    checked = datetime.fromisoformat(handoff["checked_at"])
    until = datetime.fromisoformat(handoff["until"])
    deadline = datetime.fromisoformat(handoff["startup_deadline"])
    if handoff.get("orders_enabled") is True:
        expires = datetime.fromisoformat(handoff["authorization_expires_at"])
        if expires.tzinfo is None or expires <= now:
            return False
    return bool(
        handoff.get("last_bound_run_id") == run_id
        and handoff.get("source_run_id") == run_id
        and handoff.get("active_run_id") == handoff.get("run_id")
        and handoff.get("active_run_id") != run_id
        and checked.tzinfo is not None
        and until.tzinfo is not None
        and 0 <= (now - checked).total_seconds() < 45
        and (
            (
                now < until
                or checked < until <= now < min(until + timedelta(seconds=15), deadline)
            )
            if handoff["state"] == "waiting_for_run"
            else until <= now < deadline
        )
        and startup_producers_healthy(handoff.get("services") or {})
    )


def verified_producer_failure_handoff(
    handoff: dict[str, Any] | None, fact_run_id: str, now: datetime
) -> bool:
    """历史事实仍有明确归属，当前失败必须来自新发布的同一生产者。"""
    if handoff is None or handoff.get("state") != "producer_failed":
        return False
    checked = datetime.fromisoformat(handoff["checked_at"])
    return bool(
        checked.tzinfo is not None
        and 0 <= (now - checked).total_seconds() < 45
        and handoff.get("last_bound_run_id")
        == handoff.get("source_run_id")
        == fact_run_id
        and handoff.get("active_run_id") == handoff.get("run_id") != fact_run_id
        and any(
            issue.get("run_id") == handoff.get("run_id")
            and issue.get("release_id") == handoff.get("release_id")
            and issue.get("code") == "producer_failed"
            and issue.get("cause_id")
            for issue in handoff.get("issues", [])
        )
    )


def read_generation(
    directory: Path,
    private: bool = False,
    generation: str | None = None,
) -> dict[str, Any]:
    """固定读取一代清单并核对文件摘要，查询端不需要导入交易运行器。"""
    if generation is not None and not generation.isalnum():
        raise ValueError("观察代标识无效")
    with generation_access(directory):
        manifest = read_json(
            directory / "generations" / generation / "manifest.json"
            if generation
            else directory / "latest.json"
        )
        generation = manifest["generation"]
        if not generation.isalnum():
            raise ValueError("观察代标识无效")
        name = "state.json" if private else "view.json"
        content = (directory / "generations" / generation / name).read_bytes()
        if hashlib.sha256(content).hexdigest() != manifest["files"][name]:
            raise ValueError("观察视图摘要不一致")
        value = json.loads(content)
        if not isinstance(value, dict):
            raise TypeError("观察视图 JSON 顶层必须是对象")
        return value
