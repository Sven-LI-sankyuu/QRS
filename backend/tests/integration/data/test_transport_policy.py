"""验证供应商网络权限、配置优先级和真实发送次数，禁止继承未经声明的代理。"""

import pytest
import requests

from qrs.config import Settings
from qrs.data.pipelines.scheduler import download_launcher
from qrs.data.transport.transport_policy import (
    ProviderTransportPolicy,
    build_http_session,
    resolve_transport_policy,
)
from qrs.io import write_yaml


def test_policy_precedence_and_direct_isolation(tmp_path, monkeypatch):
    """环境覆盖 YAML，东财直连不受父进程代理环境影响。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    write_yaml(
        tmp_path / "configs/data/transport-policy.yaml",
        {"providers": {"eastmoney": {"read_timeout_s": 19}}},
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://secret:password@127.0.0.1:1")
    monkeypatch.setenv("QRS_TRANSPORT_EASTMONEY", '{"connect_timeout_s":4}')
    policy = resolve_transport_policy("eastmoney", settings)
    assert policy.connect_timeout_s == 4 and policy.read_timeout_s == 19
    with build_http_session("eastmoney", settings) as session:
        assert not session.trust_env and not session.proxies
    monkeypatch.delenv("QRS_DOWNLOAD_LAUNCHER", raising=False)
    assert download_launcher() == []


def test_fresh_benchmark_session_uses_only_declared_transport(tmp_path, monkeypatch):
    """独立安装能直连，显式限额代理缺配置时不能借用外层环境或改走直连。"""
    import os

    from qrs.io import write_json

    settings = Settings(tmp_path, tmp_path / "storage")
    for name in (
        "QRS_DATA_APPROVED_PROXY_AUTH",
        "QRS_TRANSPORT_YAHOO_FINANCE",
        "QRS_DATA_PROXY_ENV",
        "CODEX_INFRA_RUNTIME_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost:1234")
    with build_http_session("yahoo_finance", settings) as session:
        assert not session.trust_env and not session.proxies
    write_json(
        settings.runtime_root / "yahoo-download-authorization.json",
        {
            "allowed_domains": ["query1.finance.yahoo.com"],
            "max_bytes": 1024,
            "used_bytes": 0,
        },
    )
    with pytest.raises(ValueError, match="QRS_DATA_PROXY_ENV"):
        build_http_session("yahoo_finance", settings)
    config = tmp_path / "proxy.env"
    proxy = "http://local:sample@127.0.0.1:18080"
    values = {
        name: proxy
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "WS_PROXY", "WSS_PROXY")
    }
    values["NO_PROXY"] = "localhost,127.0.0.1,::1"
    config.write_text(
        "".join(
            f"export {key}={value}\n"
            for key, value in values.items()
            for key in (key, key.lower())
        )
    )
    monkeypatch.setenv("QRS_DATA_PROXY_ENV", str(config))
    with build_http_session("yahoo_finance", settings) as session:
        assert not session.trust_env and session.proxies["https"] == proxy
    assert os.environ["HTTPS_PROXY"] == "http://localhost:1234"


def test_domain_guard_retry_and_timeout_are_effective(tmp_path, monkeypatch):
    """每次发送均消耗请求额度，暂时服务错误只重试到显式上限。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    monkeypatch.setenv("QRS_TRANSPORT_STOOQ", '{"max_attempts":2,"backoff_seconds":0}')
    sent = []
    tokens = []

    def send(self, request, **kwargs):
        """记录实际发送参数，返回一次暂时故障后成功。"""
        sent.append(kwargs)
        result = requests.Response()
        result.status_code = 503 if len(sent) == 1 else 200
        result._content = b"ok"
        result._content_consumed = True
        result.request = request
        return result

    monkeypatch.setattr(requests.Session, "send", send)
    with build_http_session("stooq", settings) as session:
        monkeypatch.setattr(session, "_take_token", lambda: tokens.append(True))
        assert session.get("https://stooq.com/q/d/l/").status_code == 200
        assert len(sent) == len(tokens) == 2
        assert sent[0]["timeout"] == (10, 45) and sent[0]["proxies"] == {}
        with pytest.raises(ValueError, match="白名单"):
            session.get("https://evil.invalid/")
    assert len(sent) == 2


def test_sec_identity_and_explicit_proxy_validation(tmp_path, monkeypatch):
    """SEC 缺失联系身份须失败，显式代理配置不能成为无效参数。"""
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    settings = Settings(tmp_path, tmp_path / "storage")
    with pytest.raises(ValueError, match="SEC_USER_AGENT"):
        build_http_session("sec", settings)
    monkeypatch.setenv("SEC_USER_AGENT", "Research research@example.org")
    with build_http_session("sec", settings) as session:
        assert session.headers["User-Agent"] == "Research research@example.org"
        assert session.policy.rate_limit_per_minute == 480
    with pytest.raises(ValueError):
        ProviderTransportPolicy(mode="explicit_proxy", allowed_domains=("stooq.com",))


@pytest.mark.parametrize("stage", ["域名解析失败", "读取超时", "连接失败"])
def test_final_connection_failure_is_safe(tmp_path, monkeypatch, stage):
    """只报告本次路由和可信阶段，异常栈及消息均不暴露参数或代理地址。"""
    import socket
    import traceback

    from qrs.data.sources.multi.yahoo.daily import request_json

    settings = Settings(tmp_path, tmp_path / "storage")
    monkeypatch.setenv(
        "QRS_TRANSPORT_YAHOO_FINANCE",
        '{"mode":"explicit_proxy","proxy_url":"http://user:secret@hidden.invalid","backoff_seconds":0}',
    )
    sent = []

    def send(self, request, **kwargs):
        """记录两次实际路由，模拟请求库嵌套异常。"""
        sent.append(kwargs["proxies"])
        if stage == "读取超时":
            raise requests.ReadTimeout(request.url)
        if stage == "域名解析失败":
            failure = socket.gaierror(-2, "secret")
            raise requests.ConnectionError(OSError(failure)) from failure
        raise requests.ConnectionError("DNS? secret " + request.url)

    monkeypatch.setattr(requests.Session, "send", send)
    with build_http_session("yahoo_finance", settings) as session:
        monkeypatch.setattr(session, "_take_token", lambda: None)
        with pytest.raises((requests.ConnectionError, requests.Timeout)) as caught:
            request_json(
                session,
                ["https://query1.finance.yahoo.com/private"],
                {"token": "secret"},
                max_attempts=2,
                timeout=1,
            )
    assert len(sent) == 2 and all("hidden.invalid" in p["https"] for p in sent)
    message = str(caught.value)
    assert all(
        word in message
        for word in (
            stage,
            "yahoo_finance",
            "query1.finance.yahoo.com",
            "explicit_proxy",
            "qrs data doctor --json",
        )
    )
    trace = "".join(traceback.format_exception_only(caught.value))
    assert all(
        word not in trace for word in ("secret", "hidden.invalid", "/private", "token=")
    )
    assert "secret" in str(caught.value.__context__) or stage == "域名解析失败"
    with build_http_session("binance", settings) as session:
        assert session.policy.mode == "direct" and not session.proxies


def test_effective_direct_route(tmp_path, monkeypatch):
    """环境模式被绕过时报告实际直连，成功请求不附加探测。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    monkeypatch.setenv("QRS_TRANSPORT_BINANCE", '{"mode":"env_proxy","max_attempts":1}')
    monkeypatch.setenv("NO_PROXY", "api.binance.com")
    monkeypatch.delenv("no_proxy", raising=False)
    sent = []

    def send(self, request, **kwargs):
        """先超时，再由调用者独立发出一次正常请求。"""
        sent.append(request.url)
        if len(sent) == 1:
            raise requests.ConnectTimeout("secret")
        response = requests.Response()
        response.status_code = 200
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with build_http_session("binance", settings) as session:
        monkeypatch.setattr(session, "_take_token", lambda: None)
        url = "https://api.binance.com/api/v3/time"
        with pytest.raises(
            requests.ConnectTimeout,
            match="binance .*api.binance.com .*direct .*连接超时",
        ):
            session.get(url)
        assert session.get(url).status_code == 200
    assert sent == [url, url]


def test_workspace_route_preserves_provider_guards(tmp_path, monkeypatch):
    """默认值限于路由，环境和单源切换时互斥参数不泄漏。"""
    settings = Settings(tmp_path, tmp_path / "storage")
    path = settings.config_root / "data/transport-policy.yaml"
    baseline = resolve_transport_policy("binance", settings)
    write_yaml(
        path,
        {
            "default": {"proxy_profile": "desk"},
            "providers": {
                "eastmoney": {"mode": "direct"},
                "binance": {"read_timeout_s": 13},
            },
        },
    )
    policy = resolve_transport_policy("binance", settings)
    assert policy.mode == "proxy_profile" and policy.proxy_profile == "desk"
    assert policy.allowed_domains == baseline.allowed_domains
    assert policy.rate_limit_per_minute == baseline.rate_limit_per_minute
    assert policy.read_timeout_s == 13
    assert resolve_transport_policy("eastmoney", settings).proxy_profile is None
    monkeypatch.setenv("QRS_TRANSPORT_BINANCE", '{"mode":"direct"}')
    assert resolve_transport_policy("binance", settings).mode == "direct"
    write_yaml(path, {"default": {"allowed_domains": ["invalid.example"]}})
    with pytest.raises(ValueError, match="default"):
        resolve_transport_policy("binance", settings)
