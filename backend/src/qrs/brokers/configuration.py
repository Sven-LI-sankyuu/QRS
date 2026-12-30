"""绑定券商协议、凭据引用及接入路径，在建立会话时装配适配器。"""

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.config import Settings

from .adapters.mt5.terminal import MT5HeadlessConfig
from .registry import create_broker


class BrokerConfiguration(BaseModel):
    """普通参数与环境变量凭据引用分开，清单中不保存秘密。"""

    model_config = ConfigDict(extra="forbid")
    kind: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    parameters: dict[str, Any] = Field(default_factory=dict)
    environment_variables: dict[str, str] = Field(default_factory=dict)
    headless: MT5HeadlessConfig | None = None

    @model_validator(mode="after")
    def valid_binding(self):
        """拒绝重复参数来源及无效终端归属。"""
        confidential = {
            "token",
            "password",
            "api_key",
            "api_secret",
            "secret_key",
            "access_token",
            "bridge_token",
        }
        if any(key.lower() in confidential for key in self.parameters):
            raise ValueError("券商凭据须通过 environment_variables 引用")
        if set(self.parameters) & set(self.environment_variables):
            raise ValueError("券商参数与环境引用不能重名")
        if self.headless is not None and self.kind != "mt5":
            raise ValueError("headless 仅适用于 MT5")
        if any(not name.isidentifier() for name in self.environment_variables.values()):
            raise ValueError("凭据环境变量名无效")
        return self

    def validate_environment(self, environment: str) -> None:
        """核对接入端的模拟或真实账户环境。"""
        if self.kind == "binance":
            if (
                self.parameters.get("environment") != environment
                or self.parameters.get("product") != "spot"
                or set(self.environment_variables) != {"api_key", "api_secret"}
                or len(set(self.environment_variables.values())) != 2
                or any(
                    not var.startswith(f"BINANCE_SPOT_{environment.upper()}_")
                    for var in self.environment_variables.values()
                )
            ):
                raise ValueError(
                    "现货凭据必须明确区分 BINANCE_SPOT_PAPER_ 与 BINANCE_SPOT_LIVE_"
                )
            if set(self.parameters) - {
                "environment",
                "product",
                "account_id",
                "instruments",
                "testnet_authorized",
            }:
                raise ValueError("Binance 不允许覆盖端点或发送权限")
        if self.kind == "paper_sim" and environment != "paper":
            raise ValueError("部署身份或券商环境无效")
        if (
            self.kind == "alpaca"
            and self.parameters.get("environment", "paper") != environment
        ):
            raise ValueError("Alpaca 环境与部署环境不符")

    def open(
        self, settings: Settings, environment: str, allow_orders: bool, **injected
    ):
        """从清单构建已登记的券商，仅读取显式绑定的环境凭据。"""
        self.validate_environment(environment)
        parameters = dict(self.parameters)
        if self.kind == "binance":
            if allow_orders and (
                environment != "paper"
                or parameters.get("testnet_authorized") is not True
            ):
                raise PermissionError("Binance 下单缺少独立测试网授权或环境错误")
            parameters.update(settings=settings, allow_orders=allow_orders)
        for name, variable in self.environment_variables.items():
            if not os.environ.get(variable):
                raise ValueError(f"缺少券商凭据环境变量: {variable}")
            parameters[name] = os.environ[variable]
        if self.kind == "alpaca":
            parameters["settings"] = settings
            parameters["allow_orders"] = allow_orders
        if self.kind == "ibkr":
            if parameters.get("environment", environment) != environment:
                raise ValueError("IBKR 券商与部署环境不符")
            parameters["environment"] = environment
            parameters["allow_orders"] = allow_orders
        if self.kind == "mt5":
            if parameters.get("environment", environment) != environment:
                raise ValueError("MT5 券商与部署环境不符")
            parameters["environment"] = environment
            if "login" in self.environment_variables:
                raw_login = parameters["login"]
                if not raw_login.isascii() or not raw_login.isdecimal():
                    raise ValueError("MT5 登录身份必须为十进制正整数")
                parameters["login"] = int(raw_login)
            headless = self.headless
            if headless:
                expected = {
                    "bridge_url": f"http://127.0.0.1:{headless.bridge_port}",
                    "magic": headless.magic,
                    "login": headless.login,
                    "expected_server": headless.expected_server,
                }
                if any(
                    k in parameters and parameters[k] != v for k, v in expected.items()
                ):
                    raise ValueError("MT5 连接与无头终端身份不符")
                parameters.update(expected)
            parameters["allow_orders"] = allow_orders
        from .registry import ADAPTERS

        if self.kind not in ADAPTERS:
            if {"allow_orders", "environment"} & parameters.keys():
                raise ValueError("工作区券商的环境和发送权由部署授予")
            parameters.update(environment=environment, allow_orders=allow_orders)
        if set(parameters) & set(injected):
            raise ValueError("券商注入参数与清单重名")
        return create_broker(self.kind, **parameters, **injected)

    def resolve_paths(self, directory: Path):
        """将终端和模拟账户路径固定到声明文件的位置。"""
        parameters = dict(self.parameters)
        if self.kind == "paper_sim" and "database" in parameters:
            parameters["database"] = str((directory / parameters["database"]).resolve())
        if self.kind == "ibkr" and parameters.get("execution_reports"):
            parameters["execution_reports"] = str(
                (directory / parameters["execution_reports"]).resolve()
            )
        headless = self.headless
        if headless is not None:
            headless = headless.model_copy(
                update={
                    key: (directory / getattr(headless, key)).resolve()
                    for key in (
                        "terminal_exe",
                        "windows_python",
                        "wine_prefix",
                        "runtime_ini",
                        "env_file",
                    )
                }
            )
        return self.model_copy(update={"parameters": parameters, "headless": headless})
