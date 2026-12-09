"""登记无秘密的 IBKR 连接档案，核对账户身份及共享网关资源。

档案显式绑定环境、账户摘要和客户号；真实账户只经环境变量注入。登记采用不可变
文件，并在同一锁内检查端口、显示和客户号冲突，供运行器及本地启动脚本共用。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.config import get_settings
from qrs.io import read_json
from qrs.storage.locking import exclusive_lock

from .ibkr import IbkrConnectionConfig, TradingEnvironment
from .persistence import publish_json

PROFILE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"


class IbkrConnectionProfile(BaseModel):
    """冻结账户连接和登录资源，敏感账户号码只保留环境变量名称。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    profile_id: str = Field(pattern=PROFILE_PATTERN, max_length=80)
    environment: TradingEnvironment
    account_digest: str = Field(pattern=r"^[0-9a-f]{20}$")
    account_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]*$")
    host: Literal["127.0.0.1", "localhost", "::1"] = "127.0.0.1"
    port: int = Field(gt=0, le=65535)
    client_id: int = Field(gt=0)
    gateway_id: str = Field(pattern=PROFILE_PATTERN, max_length=80)
    login_mode: Literal["independent", "shared"]
    display: int = Field(ge=1, le=65535)
    vnc_port: int = Field(gt=1024, le=65535)
    market_subscription_limit: int = Field(default=60, ge=1, le=60)
    market_data_line_limit: int = Field(ge=1)

    @model_validator(mode="after")
    def distinct_ports(self) -> IbkrConnectionProfile:
        """要求 API 和远程桌面使用独立端口。"""
        if self.port == self.vnc_port:
            raise ValueError("Gateway API 端口与 VNC 端口必须不同")
        return self

    def connection(self) -> IbkrConnectionConfig:
        """读取唯一账户秘密并核对登记摘要，禁止交换账户环境配置。"""
        account = os.environ.get(self.account_env)
        if not account:
            raise ValueError(f"缺少连接档案账户环境变量: {self.account_env}")
        digest = hashlib.sha256(account.encode()).hexdigest()[:20]
        if digest != self.account_digest:
            raise ValueError("连接档案的账户摘要与环境配置不同")
        if (self.environment is TradingEnvironment.PAPER) != account.startswith("DU"):
            raise ValueError("连接档案环境与账户类型不同")
        acceptance = os.environ.get("QRS_IBKR_PAPER_ACCEPTED", "false").casefold()
        if acceptance not in {"true", "false"}:
            raise ValueError("QRS_IBKR_PAPER_ACCEPTED 只能是 true 或 false")
        return IbkrConnectionConfig(
            environment=self.environment,
            host=self.host,
            port=self.port,
            client_id=self.client_id,
            account=account,
            paper_accepted=acceptance == "true",
            profile_id=self.profile_id,
            gateway_id=self.gateway_id,
            market_subscription_limit=self.market_subscription_limit,
            market_data_line_limit=self.market_data_line_limit,
        )


class ConnectionProfiles:
    """保存不可变连接档案，并以网关身份协调实际共享资源。"""

    def __init__(self, root: Path | None = None) -> None:
        """绑定存储根目录；测试可以显式传入隔离目录。"""
        self.root = (
            root
            if root is not None
            else get_settings().storage_root / "trading_connections"
        )

    def get(self, profile_id: str) -> IbkrConnectionProfile:
        """校验档案名称再读取，避免路径遍历。"""
        import re

        if not re.fullmatch(PROFILE_PATTERN, profile_id) or len(profile_id) > 80:
            raise ValueError("连接档案标识无效")
        path = self.root / f"{profile_id}.json"
        if not path.is_file():
            raise ValueError("连接档案不存在")
        value = IbkrConnectionProfile.model_validate(read_json(path))
        if value.profile_id != profile_id:
            raise ValueError("连接档案内容与文件身份不同")
        return value

    def all(self) -> list[IbkrConnectionProfile]:
        """列出已提交档案，读取不加载任何账户秘密。"""
        return [self.get(path.stem) for path in sorted(self.root.glob("*.json"))]

    def create(self, profile: IbkrConnectionProfile) -> IbkrConnectionProfile:
        """原子登记连接，拒绝客户号、登录资源及共享额度定义冲突。"""
        with exclusive_lock(self.root / "profiles.lock", wait=True):
            for other in self.all():
                if other.profile_id == profile.profile_id:
                    raise ValueError("连接档案已存在；更改连接必须使用新的档案标识")
                same_endpoint = other.port == profile.port
                same_gateway = other.gateway_id == profile.gateway_id
                if same_endpoint != same_gateway:
                    raise ValueError("API 端口与 Gateway 身份必须一一对应")
                if same_gateway:
                    if other.login_mode != "shared" or profile.login_mode != "shared":
                        raise ValueError("独立登录不能与另一档案共用 Gateway")
                    if other.client_id == profile.client_id:
                        raise ValueError("共享 Gateway 的客户号已被占用")
                    if (
                        other.environment,
                        other.display,
                        other.vnc_port,
                        other.market_subscription_limit,
                        other.market_data_line_limit,
                    ) != (
                        profile.environment,
                        profile.display,
                        profile.vnc_port,
                        profile.market_subscription_limit,
                        profile.market_data_line_limit,
                    ):
                        raise ValueError(
                            "共享 Gateway 的环境、显示、端口或额度定义冲突"
                        )
                elif (
                    other.display == profile.display
                    or other.vnc_port == profile.vnc_port
                ):
                    raise ValueError("独立 Gateway 的显示编号或 VNC 端口已被占用")
                if other.port == profile.vnc_port or other.vnc_port == profile.port:
                    raise ValueError("API 端口与另一 Gateway 的 VNC 端口冲突")
            publish_json(
                self.root / f"{profile.profile_id}.json",
                profile.model_dump(mode="json"),
            )
        return profile


def write_account_route(
    profile: IbkrConnectionProfile, account: str, path: Path
) -> None:
    """核对账户摘要后原子生成0600路由文件，已有不同内容或宽权限直接失败。"""
    import tempfile

    if (
        not account.isalnum()
        or hashlib.sha256(account.encode()).hexdigest()[:20] != profile.account_digest
        or (profile.environment is TradingEnvironment.PAPER) != account.startswith("DU")
    ):
        raise ValueError("账户路由与连接档案身份不符")
    content = f"{profile.account_env}={account}\n"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() or path.is_symlink():
        if (
            path.is_symlink()
            or path.read_text() != content
            or path.stat().st_mode & 0o077
        ):
            raise ValueError("已有路由文件内容或私有权限不符")
        return
    descriptor, name = tempfile.mkstemp(prefix=".account-route-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            write_account_route(profile, account, path)
    finally:
        temporary.unlink(missing_ok=True)
