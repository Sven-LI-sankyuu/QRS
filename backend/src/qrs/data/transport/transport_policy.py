"""按供应商声明网络边界、超时、重试与共享令牌桶，不修改全局代理环境。

配置优先级为环境 JSON、单源配置、工作区默认路由、供应商默认值；每一跳重定向和重试
都核验域名并消耗同一工作区的请求额度。凭据与代理认证信息不进入诊断输出。
"""

from __future__ import annotations

import logging
import os
import re
import socket
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import requests
from pydantic import BaseModel, ConfigDict, Field, model_validator

from qrs.config import Settings
from qrs.data.pipelines.timing import stage as measure_stage
from qrs.io import read_json, read_yaml, write_json

from .provider_transport import credentials, exclusive_lock

_evidence = ContextVar("transport_evidence", default=None)
terminal_operation = ContextVar("terminal_operation", default=None)
_budget = ContextVar("request_budget", default=None)


@contextmanager
def record_requests(path):
    """每次实际调用只写来源、阶段、次数、状态和耗时，不记录 URL 或请求头。"""
    token = _evidence.set(path)
    try:
        yield
    finally:
        _evidence.reset(token)


class ProviderTransportPolicy(BaseModel):
    """一个供应商的完整传输合同，未知配置必须明确失败。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    mode: Literal["direct", "env_proxy", "explicit_proxy", "proxy_profile"] = "direct"
    proxy_url: str | None = Field(default=None, repr=False)
    proxy_profile: str | None = None
    connect_timeout_s: float = Field(default=10, gt=0)
    read_timeout_s: float = Field(default=45, gt=0)
    max_attempts: int = Field(default=3, ge=1, le=10)
    backoff_seconds: float = Field(default=1, ge=0)
    rate_limit_per_minute: float = Field(default=60, gt=0)
    allowed_domains: tuple[str, ...]

    @model_validator(mode="before")
    @classmethod
    def profile_mode(cls, values):
        """仅写档案名时选择档案模式；显式冲突保持校验失败。"""
        if (
            isinstance(values, dict)
            and values.get("proxy_profile")
            and "mode" not in values
        ):
            return {**values, "mode": "proxy_profile"}
        return values

    @model_validator(mode="after")
    def valid_route(self):
        """显式代理须包含有效地址，直连不能携带未生效的代理参数。"""
        if not self.allowed_domains or any(
            "/" in x or ":" in x for x in self.allowed_domains
        ):
            raise ValueError("供应商必须声明准确域名白名单")
        if self.mode == "proxy_profile":
            if not self.proxy_profile or self.proxy_url is not None:
                raise ValueError("proxy_profile 模式须指定唯一档案且不能提供 proxy_url")
        elif self.proxy_profile is not None:
            raise ValueError("proxy_profile 与其他路由模式互斥")
        if self.mode == "explicit_proxy":
            parts = urlsplit(self.proxy_url or "")
            if parts.scheme not in {"http", "https", "socks5h"} or not parts.hostname:
                raise ValueError("explicit_proxy 必须提供有效 proxy_url")
        elif self.proxy_url is not None:
            raise ValueError("proxy_url 仅适用于 explicit_proxy")
        return self


DEFAULTS = {
    "tdx": {"allowed_domains": ("www.tdx.com.cn",), "rate_limit_per_minute": 30},
    "sse": {"allowed_domains": ("query.sse.com.cn",), "rate_limit_per_minute": 30},
    "szse": {"allowed_domains": ("www.szse.cn",), "rate_limit_per_minute": 30},
    "csi": {"allowed_domains": ("www.csindex.com.cn",)},
    "tencent": {"allowed_domains": ("proxy.finance.qq.com",)},
    "binance": {
        "allowed_domains": (
            "api.binance.com",
            "testnet.binance.vision",
            "fapi.binance.com",
            "data-api.binance.vision",
            "data-stream.binance.vision",
            "fstream.binance.com",
            "data.binance.vision",
        ),
        "rate_limit_per_minute": 90,
    },
    "ibkr_flex": {
        "allowed_domains": (
            "ndcdyn.interactivebrokers.com",
            "gdcdyn.interactivebrokers.com",
        ),
        "connect_timeout_s": 5,
        "read_timeout_s": 20,
        "rate_limit_per_minute": 9.8,
    },
    "yahoo_finance": {
        "allowed_domains": ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
    },
    "eastmoney": {
        "allowed_domains": (
            "push2his.eastmoney.com",
            "push2.eastmoney.com",
            "quote.eastmoney.com",
        )
    },
    "massive": {
        "allowed_domains": ("api.massive.com", "api.polygon.io"),
        "rate_limit_per_minute": 4.95,
    },
    "alpaca": {
        "allowed_domains": (
            "data.alpaca.markets",
            "paper-api.alpaca.markets",
            "api.alpaca.markets",
        ),
        "rate_limit_per_minute": 190,
    },
    "sec": {
        "allowed_domains": ("www.sec.gov", "data.sec.gov"),
        "rate_limit_per_minute": 480,
    },
    "fred": {"allowed_domains": ("api.stlouisfed.org",)},
    "deribit": {"allowed_domains": ("www.deribit.com", "history.deribit.com")},
    "stooq": {"allowed_domains": ("stooq.com", "stooq.pl")},
    "universe": {"allowed_domains": ("en.wikipedia.org", "raw.githubusercontent.com")},
}


_ROUTE_FIELDS = {"mode", "proxy_url", "proxy_profile"}


def _merge_policy(values, override):
    """路由切换时移除上层遗留参数，同一层中自相矛盾的设置仍交由模型拒绝。"""
    mode = override.get("mode")
    if not mode and "proxy_profile" in override:
        mode = "proxy_profile"
    if mode and mode != values.get("mode"):
        for field in _ROUTE_FIELDS:
            values.pop(field, None)
        values["mode"] = mode
    values.update(override)


def resolve_transport_policy(
    provider_id: str, settings: Settings
) -> ProviderTransportPolicy:
    """合并显式配置；未登记供应商不能借用任意网络权限。"""
    import json

    if provider_id not in DEFAULTS:
        raise ValueError(f"未登记传输策略供应商: {provider_id}")
    values = dict(DEFAULTS[provider_id])
    path = Path(
        os.environ.get(
            "QRS_TRANSPORT_CONFIG",
            settings.config_root / "data/transport-policy.yaml",
        )
    )
    if path.exists():
        config = read_yaml(path)
        default = config.get("default", {})
        if not isinstance(default, dict) or default.keys() - _ROUTE_FIELDS:
            raise ValueError("default 只能声明供应商默认路由")
        if default:
            ProviderTransportPolicy(
                **default, allowed_domains=values["allowed_domains"]
            )
            _merge_policy(values, default)
        _merge_policy(values, config.get("providers", {}).get(provider_id, {}))
    key = "QRS_TRANSPORT_" + provider_id.upper()
    if os.environ.get(key):
        _merge_policy(values, json.loads(os.environ[key]))
    return ProviderTransportPolicy.model_validate(values)


def _connection_stage(error: BaseException) -> str:
    """沿请求库包装的异常链核实故障阶段，不用错误文本猜测域名解析结果。"""
    pending = [error]
    visited = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, socket.gaierror):
            return "域名解析失败"
        pending.extend(
            item
            for item in (
                current.__cause__ or current.__context__,
                getattr(current, "reason", None),
                *current.args,
            )
            if isinstance(item, BaseException)
        )
    if isinstance(error, requests.ConnectTimeout):
        return "连接超时"
    if isinstance(error, requests.ReadTimeout):
        return "读取超时"
    if isinstance(error, requests.Timeout):
        return "请求超时"
    if isinstance(error, requests.exceptions.SSLError):
        return "加密连接失败"
    if isinstance(error, requests.exceptions.ProxyError):
        return "代理连接失败"
    return "连接失败"


class ProviderSession(requests.Session):
    """在 requests 标准会话上约束每次真实发送，复用现有跨进程限流锁。"""

    def __init__(
        self, provider_id: str, settings: Settings, policy: ProviderTransportPolicy
    ):
        """代理仅绑定会话；直连显式关闭 requests 的环境代理继承。"""
        super().__init__()
        self.provider_id, self.settings, self.policy = provider_id, settings, policy
        self._reserved = {}
        self.used_reservation = False
        self.trust_env = policy.mode == "env_proxy"
        if policy.mode == "explicit_proxy":
            self.proxies = {"http": policy.proxy_url, "https": policy.proxy_url}
        elif policy.mode == "proxy_profile":
            from .proxy_registry import resolve_proxy_profile

            proxy = resolve_proxy_profile(policy.proxy_profile, settings)
            url = proxy.proxy_url.get_secret_value()
            self.proxies = {"http": url, "https": url}

    def request(self, method, url, *, max_attempts=None, before_write=None, **kwargs):
        """限时写操作可在限流后撤回。写入检查只适用于单次且不重定向的提交。"""
        kwargs.setdefault(
            "timeout", (self.policy.connect_timeout_s, self.policy.read_timeout_s)
        )
        if before_write is not None:
            if (
                method.upper() != "POST"
                or kwargs.get("allow_redirects", True) is not False
                or _budget.get() is not None
                or not callable(before_write)
            ):
                raise ValueError("发送前检查要求独立且禁止重定向的单次提交")
            token = _budget.set(
                dict(remaining=1, attempts=0, before_write=before_write)
            )
            try:
                return super().request(method, url, **kwargs)
            finally:
                _budget.reset(token)
        if max_attempts is None or method.upper() not in {"GET", "HEAD"}:
            return super().request(method, url, **kwargs)
        if max_attempts < 1:
            raise ValueError("请求预算必须为正数")
        token = _budget.set(
            dict(remaining=min(self.policy.max_attempts, max_attempts), attempts=0)
        )
        try:
            return super().request(method, url, **kwargs)
        finally:
            _budget.reset(token)

    def _allocate(self, duration=0.0):
        """共用一把锁。按本次请求最晚可能开始的时间计算下次许可，提前用完也不抢回间隔。"""
        root = self.settings.runtime_root / "provider-limits"
        with exclusive_lock(root / f"{self.provider_id}-policy.lock", wait=True):
            path = root / f"{self.provider_id}-policy.json"
            previous = read_json(path)["next_token_at"] if path.exists() else 0
            delay = max(0, previous - time.time())
            if delay:
                time.sleep(delay)
            start = time.time()
            end = start + duration
            write_json(
                path, {"next_token_at": end + 60 / self.policy.rate_limit_per_minute}
            )
        return start, end

    def reserve_next(self, seconds: float):
        """供独占会话短时预留下一次请求。仅同进程可消费一次，过期仍走原有共享限流。"""
        if not 0 < seconds <= 2:
            raise ValueError("请求预留窗口必须在两秒以内")
        start, end = self._allocate(seconds)
        self._reserved = {os.getpid(): (start, end)}
        return start, end

    def _take_token(self):
        """每个请求只取一次有效许可，重定向、后续请求和重试均须重新获取。"""
        slot = self._reserved.pop(os.getpid(), None)
        self.used_reservation = bool(slot and slot[0] <= time.time() < slot[1])
        if not self.used_reservation:
            self._allocate()

    def send(self, request, **kwargs):
        """域名不符、永久 HTTP 错误与解析错误保持原始失败，暂时网络故障有限重试。"""
        parts = urlsplit(request.url or "")
        if parts.scheme != "https" or parts.hostname not in self.policy.allowed_domains:
            raise ValueError(f"{self.provider_id} 请求超出 HTTPS 域名白名单")
        if self.policy.mode == "direct":
            kwargs["proxies"] = {}
        kwargs.setdefault(
            "timeout", (self.policy.connect_timeout_s, self.policy.read_timeout_s)
        )
        budget = _budget.get()
        if budget is not None:
            return self._send(request, kwargs, budget)
        limit = self.policy.max_attempts if request.method in {"GET", "HEAD"} else 1
        budget = {"remaining": limit, "attempts": 0}
        token = _budget.set(budget)
        try:
            return self._send(request, kwargs, budget)
        finally:
            _budget.reset(token)

    def _send(self, request, kwargs, budget):
        """重定向共用本次请求预算，每次实际调用均重新限速。"""
        import json

        while budget["remaining"]:
            from qrs.data.assets.access import check_current_acquisition

            check_current_acquisition()
            waiting = time.monotonic()
            with measure_stage("rate_limit"):
                self._take_token()
            check_current_acquisition()
            budget["remaining"] -= 1
            budget["attempts"] += 1
            if gate := budget.pop("before_write", None):
                gate()
            attempt = budget["attempts"]
            start = time.monotonic()
            status = None
            stage = "request"
            delay = 0
            try:
                with measure_stage("http"):
                    response = super().send(request, **kwargs)
                status = response.status_code
                stage = "response"
                if status not in {429, 500, 502, 503, 504} or not budget["remaining"]:
                    return response
                retry = response.headers.get("Retry-After", "")
                if retry.isdecimal():
                    delay = min(60, int(retry))
                response.close()
            except (requests.ConnectionError, requests.Timeout) as exc:
                stage = "timeout" if isinstance(exc, requests.Timeout) else "disconnect"
                if not budget["remaining"] or isinstance(
                    exc, requests.exceptions.SSLError
                ):
                    if getattr(exc, "transport_diagnostic", False):
                        raise
                    target = urlsplit(request.url).hostname
                    mode = self.policy.mode
                    if not requests.utils.select_proxy(
                        request.url, kwargs.get("proxies")
                    ):
                        mode = "direct"
                    # 保留请求异常类型和原始上下文，避免默认回溯展开含凭据的地址。
                    failure = type(exc)(
                        f"来源 {self.provider_id} 目标域名 {target} 传输模式 {mode} "
                        f"{_connection_stage(exc)}（{type(exc).__name__}）。"
                        "请先运行 qrs data doctor --json 核对该来源配置"
                    )
                    failure.transport_diagnostic = True
                    raise failure from None
            finally:
                if operation := terminal_operation.get():
                    logging.getLogger("uvicorn.error").info(
                        "terminal send source=%s op=%s attempt=%d stage=%s "
                        "status=%s rate_ms=%.1f network_ms=%.1f",
                        self.provider_id,
                        operation,
                        attempt,
                        stage,
                        status,
                        (start - waiting) * 1000,
                        (time.monotonic() - start) * 1000,
                    )
                if path := _evidence.get():
                    with path.open("a", encoding="utf-8") as stream:
                        print(
                            json.dumps(
                                dict(
                                    provider=self.provider_id,
                                    attempt=attempt,
                                    stage=stage,
                                    status=status,
                                    elapsed_ms=round((time.monotonic() - start) * 1000),
                                )
                            ),
                            file=stream,
                        )
            with measure_stage("retry_wait"):
                time.sleep(
                    max(
                        delay, min(60, self.policy.backoff_seconds * 2 ** (attempt - 1))
                    )
                )
        raise requests.TooManyRedirects("请求已用完传输预算")


def valid_sec_identity(agent: str | None) -> bool:
    """要求提供联系邮箱，拒绝换行和缺少域名的占位标识。"""
    return bool(
        agent
        and "\n" not in agent
        and "\r" not in agent
        and re.search(
            r"(?:^|[\s<])[^\s<>@]+@[^\s<>@.]+(?:\.[^\s<>@.]+)+(?=$|[\s>])", agent
        )
    )


def build_http_session(
    provider_id: str, settings: Settings, *, sec_user_agent: str | None = None
) -> ProviderSession:
    """创建实际适配器会话；Yahoo 既有有界授权仍逐响应扣减额度。"""
    policy = resolve_transport_policy(provider_id, settings)
    if provider_id == "yahoo_finance":
        path = Path(
            os.environ.get(
                "QRS_DATA_APPROVED_PROXY_AUTH",
                settings.runtime_root / "yahoo-download-authorization.json",
            )
        )
        if path.exists() and not os.environ.get("QRS_TRANSPORT_YAHOO_FINANCE"):
            from .download_transport import AuthorizedDownloadSession

            return AuthorizedDownloadSession(path, settings=settings, policy=policy)
    session = ProviderSession(provider_id, settings, policy)
    if provider_id == "sec":
        agent = credentials(settings).get("SEC_USER_AGENT") or sec_user_agent
        if not valid_sec_identity(agent):
            session.close()
            raise ValueError("SEC_USER_AGENT 必须提供含联系邮箱的请求身份")
        session.headers["User-Agent"] = agent
    return session
