"""提供来源凭据、进程锁和有限重试的 HTTP 获取。

凭据仅在获取边界读取；Massive 的每页与重试请求共享后端工作区的限流状态，
保证同一工作区多个存储目录的下载进程也不会各自消耗完整免费额度。
"""

from __future__ import annotations

import logging
import os
import shlex
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from dotenv import dotenv_values

from qrs.config import Settings
from qrs.data.pipelines.timing import stage as measure_stage
from qrs.io import read_json, write_json
from qrs.storage.locking import exclusive_lock

MASSIVE_REQUEST_INTERVAL_SECONDS = 12.1


class AlpacaUnavailable(RuntimeError):
    """仅表示限流、短时服务错误或网络重试耗尽，认证和格式不属于此类。"""


def shared_proxy_environment(env_path: Path | None = None) -> dict[str, str]:
    """只读核验既有共享代理，供授权会话使用，不修改进程环境。"""
    if env_path is None:
        runtime = os.environ.get("CODEX_INFRA_RUNTIME_DIR")
        if runtime:
            runtime_path = Path(runtime)
            if not runtime_path.is_absolute():
                raise ValueError("共享代理当前环境目录必须是绝对路径")
            env_path = runtime_path / "codex-share-network-auth/proxy.env"
        else:
            entry = (Path.home() / "bin/codex-official-auth.sh").resolve(strict=True)
            env_path = entry.parent / ".runtime/codex-share-network-auth/proxy.env"
    values: dict[str, str] = {}
    for line in env_path.read_text().splitlines():
        tokens = shlex.split(line, comments=True)
        if not tokens:
            continue
        if tokens[0] != "export":
            raise ValueError("共享代理文件必须使用 export 声明")
        for token in tokens[1:]:
            name, separator, value = token.partition("=")
            if not separator or name in values:
                raise ValueError("共享代理变量格式错误或重复")
            values[name] = value
    proxy = values.get("HTTPS_PROXY", "")
    parts = urlsplit(proxy)
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or not parts.port
        or not parts.username
        or not parts.password
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise ValueError("共享代理必须是带认证的本机 HTTP 地址")
    expected: dict[str, str] = {}
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "WS_PROXY", "WSS_PROXY"):
        expected.update({name: proxy, name.lower(): proxy})
    for name in ("NO_PROXY", "no_proxy"):
        expected[name] = "localhost,127.0.0.1,::1"
    if any(values.get(name) != value for name, value in expected.items()):
        raise ValueError("共享代理变量不一致或直连范围不符合本机限制")
    return expected


def install_shared_proxy(env_path: Path | None = None) -> None:
    """尊重下载包装器的显式直连；其余请求严格读取共享认证代理。"""
    if os.environ.get("NO_PROXY") == os.environ.get("no_proxy") == "*":
        if any(
            value
            for key, value in os.environ.items()
            if key.lower().endswith("_proxy") and key.lower() != "no_proxy"
        ):
            raise ValueError("显式直连与代理变量同时存在，拒绝改变下载路径")
        return
    expected = shared_proxy_environment(env_path)
    for key in tuple(os.environ):
        if key.lower().endswith("_proxy"):
            del os.environ[key]
    os.environ.update(expected)


def credentials(settings: Settings) -> dict[str, str]:
    """读取环境及 工作区 .env 的所需键，环境变量优先且不打印值。"""
    local = dotenv_values(settings.env_path)
    result = {}
    for key in (
        "SEC_USER_AGENT",
        "MASSIVE_API_KEY",
        "FRED_API_KEY",
        "ALPACA_API_ENDPOINT",
        "ALPACA_API_KEY",
        "ALPACA_API_SECRET",
    ):
        value = os.environ.get(key, local.get(key))
        if key == "SEC_USER_AGENT" and not value:
            value = local.get(key)
        if value:
            result[key] = value
    return result


def redact_provider_text(message: str, secrets: dict[str, str]) -> str:
    """脱敏已有来源错误文本，保留先前记录的错误类别和原文结构。"""
    for value in secrets.values():
        message = message.replace(value, "[redacted]")
    return message


def safe_error(exc: Exception, secrets: dict[str, str]) -> str:
    """脱敏错误文本，避免供应商异常携带认证参数。"""
    return f"{type(exc).__name__}: {redact_provider_text(str(exc), secrets)}"


@measure_stage("rate_limit")
def wait_for_slot(settings: Settings, source: str, interval: float) -> None:
    """序列化工作区内的来源请求，保守限制请求开始时间。"""
    root = settings.runtime_root / "provider-limits"
    with exclusive_lock(root / f"{source}.lock", wait=True):
        path = root / f"{source}.json"
        previous = float(read_json(path)["started_at"]) if path.exists() else 0.0
        delay = previous + interval - time.time()
        if delay > 0:
            time.sleep(delay)
        write_json(path, {"started_at": time.time()})


class MassiveHttp:
    """获取 Massive JSON，显式处理权限、分页请求额度和暂时性错误。"""

    def __init__(
        self, settings: Settings, api_key: str, timeout: float, max_attempts: int
    ) -> None:
        """为一个获取任务保存连接与有界重试设置。"""
        self.settings = settings
        self.timeout = timeout
        self.max_attempts = max_attempts
        from .transport_policy import build_http_session

        self.session = build_http_session("massive", settings)
        self.session.headers["Authorization"] = f"Bearer {api_key}"

    def close(self) -> None:
        """释放底层 HTTP 连接。"""
        self.session.close()

    def get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """每次实际请求先限流，仅对网络及暂时性服务错误重试。"""
        for attempt in range(self.max_attempts):
            wait_for_slot(self.settings, "massive", MASSIVE_REQUEST_INTERVAL_SECONDS)
            try:
                with measure_stage("http"):
                    response = self.session.get(
                        url, params=params, timeout=self.timeout, allow_redirects=False
                    )
            except (requests.Timeout, requests.ConnectionError):
                if attempt + 1 == self.max_attempts:
                    raise RuntimeError("Massive 网络请求达到重试上限") from None
                with measure_stage("retry_wait"):
                    time.sleep(min(2**attempt, 30))
                continue
            if response.status_code == 429 or response.status_code in (
                500,
                502,
                503,
                504,
            ):
                if attempt + 1 == self.max_attempts:
                    raise RuntimeError(
                        f"Massive HTTP {response.status_code} 达到重试上限"
                    )
                retry_after = response.headers.get("Retry-After", "")
                delay = min(2**attempt, 30)
                if retry_after:
                    if retry_after.isdigit():
                        delay = max(delay, int(retry_after))
                    else:
                        moment = parsedate_to_datetime(retry_after)
                        delay = max(delay, (moment - datetime.now(UTC)).total_seconds())
                if delay > 300:
                    raise RuntimeError(
                        "Massive 要求等待超过 300 秒，请稍后显式恢复任务"
                    )
                with measure_stage("retry_wait"):
                    time.sleep(delay)
                continue
            if response.status_code != 200:
                raise RuntimeError(
                    f"Massive HTTP {response.status_code}，检查权限或请求"
                )
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("status") not in (
                "OK",
                "DELAYED",
            ):
                raise ValueError("Massive 返回非成功状态或非法 JSON 对象")
            logging.getLogger(__name__).info(
                "Massive 请求成功 基础记录=%s 返回记录=%s 后续分页=%s",
                payload.get("queryCount", len(payload.get("results", []))),
                len(payload.get("results", [])),
                bool(payload.get("next_url")),
            )
            return payload
        raise RuntimeError("Massive 请求未完成")


def alpaca_asset_url(endpoint: str) -> str:
    """只允许把 Alpaca 凭据发送到官方交易 API 的资产目录。"""
    parts = urlsplit(endpoint.rstrip("/"))
    if (
        parts.scheme != "https"
        or parts.netloc not in {"paper-api.alpaca.markets", "api.alpaca.markets"}
        or parts.path != "/v2"
        or parts.query
        or parts.fragment
    ):
        raise ValueError("ALPACA_API_ENDPOINT 不是允许的官方 v2 端点")
    return f"{endpoint.rstrip('/')}/assets"


class AlpacaHttp:
    """调用 Alpaca 历史行情接口，并执行工作区共享限流和有限重试。"""

    def __init__(
        self,
        settings: Settings,
        api_key: str,
        secret: str,
        timeout: float,
        max_attempts: int,
        *,
        session: requests.Session | None = None,
    ) -> None:
        """建立认证会话，可显式传入有界下载会话；凭据只进入请求 Header。"""
        self.settings = settings
        self.timeout = timeout
        self.max_attempts = max_attempts
        from .transport_policy import ProviderSession, build_http_session

        if session is not None and (
            not isinstance(session, ProviderSession)
            or session.provider_id != "alpaca"
            or session.settings != settings
        ):
            raise ValueError("Alpaca 注入会话必须属于同一工作区的 alpaca 供应商传输")
        self.session = (
            session if session is not None else build_http_session("alpaca", settings)
        )
        self.session.headers.update(
            {
                "APCA-API-KEY-ID": api_key,
                "APCA-API-SECRET-KEY": secret,
            }
        )

    def close(self) -> None:
        """释放底层 HTTP 连接。"""
        self.session.close()

    def get_json(self, url: str, params: dict[str, Any]) -> Any:
        """获取任意 JSON；仅对网络、限流和服务端暂时错误重试。"""
        target = urlsplit(url)
        if (
            target.scheme != "https"
            or target.hostname != "data.alpaca.markets"
            or target.port not in {None, 443}
            or target.username
            or target.password
        ):
            raise ValueError("Alpaca 行情凭据只允许发送至官方 HTTPS 行情域名")
        for attempt in range(self.max_attempts):
            wait_for_slot(self.settings, "alpaca", 0.31)
            try:
                with measure_stage("http"):
                    response = self.session.get(
                        url, params=params, timeout=self.timeout, allow_redirects=False
                    )
            except (requests.Timeout, requests.ConnectionError):
                if attempt + 1 == self.max_attempts:
                    raise AlpacaUnavailable("Alpaca 网络请求达到重试上限") from None
                with measure_stage("retry_wait"):
                    time.sleep(min(2**attempt, 30))
                continue
            if response.status_code == 429 or response.status_code in (
                500,
                502,
                503,
                504,
            ):
                if attempt + 1 == self.max_attempts:
                    raise AlpacaUnavailable(
                        f"Alpaca HTTP {response.status_code} 达到重试上限"
                    )
                retry_after = response.headers.get("Retry-After", "")
                delay = min(2**attempt, 30)
                if retry_after:
                    if retry_after.isdigit():
                        delay = max(delay, int(retry_after))
                    else:
                        moment = parsedate_to_datetime(retry_after)
                        delay = max(delay, (moment - datetime.now(UTC)).total_seconds())
                if delay > 300:
                    raise RuntimeError("Alpaca 要求等待超过 300 秒，请稍后显式恢复任务")
                with measure_stage("retry_wait"):
                    time.sleep(delay)
                continue
            if response.status_code != 200:
                raise RuntimeError(
                    f"Alpaca HTTP {response.status_code}，检查权限或冻结请求"
                )
            try:
                return response.json()
            except requests.JSONDecodeError:
                raise ValueError("Alpaca 返回非法 JSON") from None
        raise RuntimeError("Alpaca 请求未完成")

    def get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """获取一页历史行情，并验证 bars 对象结构。"""
        payload = self.get_json(url, params)
        if not isinstance(payload, dict) or not isinstance(payload.get("bars"), dict):
            raise ValueError("Alpaca 返回非法历史行情 JSON")
        return payload
