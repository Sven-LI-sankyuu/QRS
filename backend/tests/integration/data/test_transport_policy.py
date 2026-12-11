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
