"""验证代理默认关闭、命名路由、Mihomo 托管与 CLI 脱敏发现。"""

import json
import socket

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from qrs.cli.app import app
from qrs.config import Settings
from qrs.data.pipelines.doctor import data_doctor
from qrs.data.transport.proxy_registry import (
    load_proxy_config,
    managed_proxy_services,
    network_status,
)
from qrs.data.transport.transport_policy import (
    ProviderSession,
    ProviderTransportPolicy,
    resolve_transport_policy,
)


def test_absent_proxy_config_has_no_side_effects(tmp_path, monkeypatch):
    """空工作区可诊断，进程环境和全局代理值保持原样。"""
    monkeypatch.delenv("QRS_PROXY_CONFIG", raising=False)
    settings = Settings(tmp_path, tmp_path / "storage")
    assert not load_proxy_config(settings).enabled
    assert managed_proxy_services(settings) == []
    assert network_status(settings) == {
        "enabled": False,
        "status": "disabled",
        "profiles": [],
    }
    assert data_doctor(settings)["network_proxies"]["status"] == "disabled"
    assert not (tmp_path / "configs/network").exists()


def test_named_profile_routes_and_all_diagnostics_are_redacted(tmp_path, monkeypatch):
    """真实监听端口可被发现，用户名密码、控制器密钥及路径全部不输出。"""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    config_path = tmp_path / "proxy.yaml"
    url = f"http://private-user:private-password@127.0.0.1:{port}"
    config_path.write_text(
        yaml.safe_dump(
            {
                "enabled": True,
                "profiles": {
                    "local": {
                        "mode": "external",
                        "proxy_url": url,
                        "controller_url": "http://127.0.0.1:19090",
                        "controller_secret": "private-controller-key",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("QRS_PROXY_CONFIG", str(config_path))
    monkeypatch.setenv("QRS_TRANSPORT_ALPACA", json.dumps({"proxy_profile": "local"}))
    monkeypatch.setenv("HTTPS_PROXY", "http://unchanged-global-proxy:1234")
    settings = Settings(tmp_path, tmp_path / "storage")
    try:
        policy = resolve_transport_policy("alpaca", settings)
        assert policy.mode == "proxy_profile" and policy.proxy_profile == "local"
        with ProviderSession("alpaca", settings, policy) as session:
            assert not session.trust_env
            assert session.proxies == {"http": url, "https": url}
        status = network_status(settings)
        assert status["profiles"][0] == dict(
            name="local",
            mode="external",
            host="127.0.0.1",
            port=port,
            connected=True,
            providers=["alpaca"],
        )
        cli = CliRunner().invoke(app, ["network", "status", "--json"])
        doctor_cli = CliRunner().invoke(
            app,
            ["data", "doctor", "--json"],
            env={"QRS_STORAGE_ROOT": str(tmp_path / "storage")},
        )
        assert cli.exit_code == doctor_cli.exit_code == 0
        encoded = (
            json.dumps(status)
            + json.dumps(data_doctor(settings))
            + cli.stdout
            + doctor_cli.stdout
        )
        assert all(
            secret not in encoded
            for secret in (
                "private-user",
                "private-password",
                "private-controller-key",
                "controller_url",
                "proxy_url",
            )
        )
        assert (
            __import__("os").environ["HTTPS_PROXY"]
            == "http://unchanged-global-proxy:1234"
        )
    finally:
        listener.close()


def test_profile_conflicts_and_invalid_config_fail_closed(tmp_path, monkeypatch):
    """显式代理与档案引用互斥，配置错误不被解释为直连。"""
    with pytest.raises(ValidationError):
        ProviderTransportPolicy(
            mode="explicit_proxy",
            proxy_url="http://127.0.0.1:7890",
            proxy_profile="local",
            allowed_domains=("api.alpaca.markets",),
        )
    monkeypatch.setenv("QRS_PROXY_CONFIG", str(tmp_path / "missing.yaml"))
    report = network_status(Settings(tmp_path, tmp_path))
    assert report["status"] == "invalid_configuration"
    assert report["error_type"] == "FileNotFoundError"


def test_managed_mihomo_service_is_optional_and_redacted(tmp_path, monkeypatch):
    """用户自备程序和配置生成基础服务，规格只保存无凭据主机端口。"""
    binary = tmp_path / "mihomo"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o700)
    config = tmp_path / "mihomo.yaml"
    config.write_text("mixed-port: 17890\n", encoding="utf-8")
    registry = tmp_path / "proxy.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "enabled": True,
                "profiles": {
                    "managed": {
                        "mode": "managed",
                        "proxy_url": "http://user:password@127.0.0.1:17890",
                        "binary_path": "mihomo",
                        "config_path": "mihomo.yaml",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("QRS_PROXY_CONFIG", str(registry))
    specs = managed_proxy_services(Settings(tmp_path, tmp_path / "storage"))
    assert len(specs) == 1 and specs[0].service_id == "proxy_mihomo"
    assert specs[0].tier == "infra" and specs[0].healthcheck.target == "127.0.0.1:17890"
    assert "password" not in specs[0].model_dump_json()
