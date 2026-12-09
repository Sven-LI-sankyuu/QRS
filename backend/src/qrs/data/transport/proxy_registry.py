"""声明可选代理档案及 Mihomo 托管规格；诊断只输出显式白名单字段。"""

import os
import socket
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from qrs.config import Settings
from qrs.io import read_yaml
from qrs.ops.contracts import HealthCheckSpec, ServiceSpec


class ProxyProfile(BaseModel):
    """凭据字段使用秘密类型，普通序列化不暴露实际值。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    mode: Literal["external", "managed"] = "external"
    proxy_url: SecretStr
    controller_url: SecretStr | None = None
    controller_secret: SecretStr | None = None
    binary_path: Path | None = Field(default=None, repr=False)
    config_path: Path | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def valid_profile(self):
        """拒绝无效地址及未生效的托管参数。"""
        parts = urlsplit(self.proxy_url.get_secret_value())
        if (
            parts.scheme not in {"http", "https", "socks5h"}
            or not parts.hostname
            or not parts.port
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError("代理地址必须声明支持的协议、主机和端口")
        if self.mode == "managed":
            if (
                not self.binary_path
                or not self.config_path
                or parts.hostname not in {"127.0.0.1", "localhost", "::1"}
            ):
                raise ValueError("托管代理须指定二进制、配置文件及回环入口")
        elif self.binary_path is not None or self.config_path is not None:
            raise ValueError("外部代理不能声明托管参数")
        if self.controller_url is not None:
            controller = urlsplit(self.controller_url.get_secret_value())
            if (
                controller.scheme not in {"http", "https"}
                or controller.hostname not in {"127.0.0.1", "localhost", "::1"}
                or controller.query
                or controller.fragment
            ):
                raise ValueError("控制器探测只允许本机地址")
        return self


class NetworkProxyConfig(BaseModel):
    """默认关闭；启用后只允许一份受管 Mihomo 服务。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    enabled: bool = False
    profiles: dict[str, ProxyProfile] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_names(self):
        """档案标识使用简单名字，避免诊断字段成为订阅或凭据通道。"""
        import re

        if any(
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name)
            for name in self.profiles
        ):
            raise ValueError("代理档案名无效")
        if sum(p.mode == "managed" for p in self.profiles.values()) > 1:
            raise ValueError("仅允许一项 proxy_mihomo 托管服务")
        return self


def load_proxy_config(settings: Settings) -> NetworkProxyConfig:
    """从显式配置或默认可选路径读取，缺文件代表关闭。"""
    override = os.environ.get("QRS_PROXY_CONFIG")
    path = (
        Path(override).expanduser()
        if override
        else settings.config_root / "network/proxy.yaml"
    )
    if not path.is_file():
        if override:
            raise FileNotFoundError("显式代理配置不存在")
        return NetworkProxyConfig()
    config = NetworkProxyConfig.model_validate(read_yaml(path))
    profiles = {}
    for name, profile in config.profiles.items():
        values = {
            key: (path.parent / value).resolve()
            for key in ("binary_path", "config_path")
            if (value := getattr(profile, key)) is not None
        }
        profiles[name] = profile.model_copy(update=values)
    return config.model_copy(update={"profiles": profiles})


def resolve_proxy_profile(name: str, settings: Settings) -> ProxyProfile:
    """显式引用的关闭或未知档案必须失败。"""
    config = load_proxy_config(settings)
    if not config.enabled or name not in config.profiles:
        raise ValueError("代理档案未启用或未登记")
    return config.profiles[name]


def network_status(settings: Settings, *, probe: bool = True) -> dict:
    """只探测已登记端口，不输出 URL、路径、控制器或异常原文。"""
    from .transport_policy import DEFAULTS, resolve_transport_policy

    try:
        config = load_proxy_config(settings)
        providers = {name: [] for name in config.profiles}
        for provider in DEFAULTS:
            policy = resolve_transport_policy(provider, settings)
            if policy.proxy_profile in providers:
                providers[policy.proxy_profile].append(provider)
        profiles = []
        for name, profile in config.profiles.items():
            parts = urlsplit(profile.proxy_url.get_secret_value())
            local = parts.hostname in {"127.0.0.1", "localhost", "::1"}
            connected = None
            if probe and config.enabled:
                try:
                    with socket.create_connection(
                        (parts.hostname, parts.port), timeout=0.25
                    ):
                        connected = True
                except OSError:
                    connected = False
            profiles.append(
                dict(
                    name=name,
                    mode=profile.mode,
                    host=parts.hostname if local else "remote",
                    port=parts.port,
                    connected=connected,
                    providers=providers[name],
                )
            )
        return {
            "enabled": config.enabled,
            "status": "ok" if config.enabled else "disabled",
            "profiles": profiles,
        }
    except (ValueError, OSError, TypeError) as error:
        return {
            "enabled": None,
            "status": "invalid_configuration",
            "profiles": [],
            "error_type": type(error).__name__,
        }


def managed_proxy_services(settings: Settings) -> list[ServiceSpec]:
    """生成可选基础服务，用户自备程序和配置，禁止下载或改动全局代理。"""
    config = load_proxy_config(settings)
    if not config.enabled:
        return []
    result = []
    for profile in config.profiles.values():
        if profile.mode != "managed":
            continue
        if (
            not profile.binary_path.is_file()
            or not os.access(profile.binary_path, os.X_OK)
            or not profile.config_path.is_file()
        ):
            raise ValueError("Mihomo 程序或配置文件不可用")
        parts = urlsplit(profile.proxy_url.get_secret_value())
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        result.append(
            ServiceSpec(
                service_id="proxy_mihomo",
                display_name="自管网络代理",
                tier="infra",
                command=[
                    sys.executable,
                    "-m",
                    "qrs.data.transport.proxy_registry",
                    str(profile.binary_path),
                    str(profile.config_path),
                ],
                cwd=str(settings.backend_root),
                healthcheck=HealthCheckSpec(
                    type="tcp",
                    target=f"{host}:{parts.port}",
                ),
            )
        )
    return result


def main():
    """在用户配置目录启动 Mihomo，进程替换后由 ops 直接回收。"""
    binary, config = map(Path, sys.argv[1:])
    os.execv(str(binary), [str(binary), "-d", str(config.parent), "-f", str(config)])


if __name__ == "__main__":
    main()
