"""定义 vnpy_ib 的 Paper/Live 环境合同与无下单连接检查。

配置只从环境变量读取，任何账户身份都不会写入 Experiment、Run、日志或前端。
Live 配置还要求 Paper 验收标志，避免用同一条含糊命令误连真实账户。
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import socket
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.brokers.accounts.environment import TradingEnvironment as TradingEnvironment


class IbkrConnectionConfig(BaseModel):
    """保存传给 vnpy_ib Gateway 的非秘密连接参数。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    environment: TradingEnvironment
    host: str = Field(min_length=1)
    port: int = Field(gt=0, le=65535)
    client_id: int = Field(gt=0)
    account: str = Field(min_length=1, repr=False)
    paper_accepted: bool = False
    profile_id: str | None = None
    gateway_id: str | None = None
    market_subscription_limit: int = Field(default=60, ge=1, le=60)
    market_data_line_limit: int = Field(default=100, ge=1)

    @model_validator(mode="after")
    def protect_live(self) -> IbkrConnectionConfig:
        """要求真实资金连接显式证明 Paper 验收已经完成。"""
        if self.host not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("IB Gateway 必须与交易程序同节点，通过回环地址连接")
        if self.account != self.account.strip() or not self.account.isalnum():
            raise ValueError("IBKR 账户格式无效")
        if self.environment is TradingEnvironment.LIVE and not self.paper_accepted:
            raise ValueError("Live 环境要求 QRS_IBKR_PAPER_ACCEPTED=true")
        return self

    @property
    def account_digest(self) -> str:
        """提供目录隔离与诊断所需的账户摘要。"""
        return hashlib.sha256(self.account.encode()).hexdigest()[:20]

    def verify_identity(
        self, environment: TradingEnvironment, account_digest: str
    ) -> None:
        """在接入边界核对冻结账户、环境和 IBKR Paper 账户前缀。"""
        if self.environment != environment or self.account_digest != account_digest:
            raise ValueError("冻结账户或环境与当前连接配置不同")
        if (environment is TradingEnvironment.PAPER) != self.account.startswith("DU"):
            raise ValueError("冻结环境与券商账户类型不一致")

    def gateway_setting(self) -> dict[str, Any]:
        """转换为官方 vnpy_ib Gateway 使用的配置键。"""
        return {
            "TWS地址": self.host,
            "TWS端口": self.port,
            "客户号": self.client_id,
            "交易账户": self.account,
        }


def _bool_env(name: str) -> bool:
    """严格解析显式布尔环境变量。"""
    value = os.environ.get(name, "false").casefold()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} 只能是 true 或 false")
    return value == "true"


def connection_config(
    environment: TradingEnvironment, profile_id: str | None = None
) -> IbkrConnectionConfig:
    """从带 Paper/Live 前缀的环境变量读取连接配置。"""
    if profile_id is not None:
        from .connection_profiles import ConnectionProfiles

        profile = ConnectionProfiles().get(profile_id)
        if profile.environment is not environment:
            raise ValueError("连接档案环境与冻结运行环境不同")
        return profile.connection()
    prefix = f"QRS_IBKR_{environment.value.upper()}_"
    required = ["HOST", "PORT", "CLIENT_ID", "ACCOUNT"]
    missing = [name for name in required if not os.environ.get(prefix + name)]
    if missing:
        raise ValueError(f"缺少 IBKR {environment.value} 配置: {missing}")
    return IbkrConnectionConfig(
        environment=environment,
        host=os.environ[prefix + "HOST"],
        port=int(os.environ[prefix + "PORT"]),
        client_id=int(os.environ[prefix + "CLIENT_ID"]),
        account=os.environ[prefix + "ACCOUNT"],
        paper_accepted=_bool_env("QRS_IBKR_PAPER_ACCEPTED"),
    )


def ibkr_environment_status() -> dict[str, str]:
    """报告依赖与 Paper/Live 配置状态，不披露账户内容。"""
    dependency_status = (
        "ready"
        if importlib.util.find_spec("ibapi") and importlib.util.find_spec("vnpy_ib")
        else "missing_dependency"
    )
    states: dict[str, str] = {"dependency": dependency_status}
    for environment in TradingEnvironment:
        try:
            connection_config(environment)
        except (ValueError, TypeError):
            states[environment.value] = "not_configured"
        else:
            states[environment.value] = "configured"
    states["status"] = (
        "ready_for_paper_check"
        if dependency_status == "ready" and states["paper"] == "configured"
        else "not_configured"
    )
    return states


def test_ibkr_socket(
    environment: TradingEnvironment, timeout: float = 3.0
) -> dict[str, object]:
    """验证 TWS 或 IB Gateway 端口可达，不登录账户也不发送委托。"""
    config = connection_config(environment)
    try:
        with socket.create_connection((config.host, config.port), timeout=timeout):
            pass
    except OSError as exc:
        raise ConnectionError(
            f"IBKR {environment.value} 端口不可达: {config.host}:{config.port}"
        ) from exc
    return {
        "status": "reachable",
        "environment": environment.value,
        "host": config.host,
        "port": config.port,
        "client_id": config.client_id,
    }


def redact_broker_accounts(message: str, configured_account: str) -> str:
    """遮盖配置账户和带数字的券商账号，保留 Unknown contract 等诊断。"""
    sanitized = (
        message.replace(configured_account, "[ACCOUNT]")
        if configured_account
        else message
    )
    # 明确的账号字段也可来自字母形式的测试账户。
    sanitized = re.sub(
        r"((?i:\baccount(?:\s+id)?\b|账户)\s*[:=]?\s*)(?:DU|U)[A-Z0-9]{5,}(?![A-Za-z0-9])",
        r"\1[ACCOUNT]",
        sanitized,
    )
    return re.sub(
        r"(?<![A-Za-z0-9])(?:DU|U)(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{5,}(?![A-Za-z0-9])",
        "[ACCOUNT]",
        sanitized,
    )
