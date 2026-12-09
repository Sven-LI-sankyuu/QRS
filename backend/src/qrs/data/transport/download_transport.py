"""为明确授权的行情更新提供有域名、期限和总字节上限的下载会话。

Yahoo 默认使用用户明确授权的工作区配置，其他无授权下载沿用子进程直连环境，
会话独立绑定现有代理，逐响应计量，重定向同样必须位于授权域名集合。
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import requests

from qrs.data.transport.provider_transport import shared_proxy_environment
from qrs.io import read_json, write_json
from qrs.storage.locking import exclusive_lock

from .transport_policy import ProviderSession, resolve_transport_policy


def validate_download_authorization(config: dict) -> None:
    """核验额度和到期边界，耗尽、到期或已关闭的授权明确停止下载。"""
    maximum, used = int(config["max_bytes"]), int(config["used_bytes"])
    if not config["allowed_domains"] or not 0 < maximum <= 10_000_000_000 or used < 0:
        raise ValueError("下载授权的域名或流量上限无效")
    if config.get("closed_at") or used >= maximum:
        raise PermissionError("下载授权已关闭或额度耗尽")
    if config.get("expires_at"):
        expires = datetime.fromisoformat(config["expires_at"])
        if expires.tzinfo is None:
            raise ValueError("下载授权到期时刻必须含时区")
        if datetime.now(UTC) >= expires:
            raise PermissionError("下载授权已到期")


class AuthorizedDownloadSession(ProviderSession):
    """逐请求核验域名，逐块扣减同一授权的累计下载额度。"""

    def __init__(
        self,
        authorization: Path,
        *,
        settings=None,
        policy=None,
        provider_id: str = "yahoo_finance",
    ) -> None:
        """读取明确授权，主进程及全局代理文件均保持原样。"""
        from qrs.config import get_settings

        settings = settings or get_settings()
        policy = policy or resolve_transport_policy(provider_id, settings)
        environment = shared_proxy_environment()
        policy = policy.model_copy(
            update={"mode": "explicit_proxy", "proxy_url": environment["HTTPS_PROXY"]}
        )
        super().__init__(provider_id, settings, policy)
        self.authorization = authorization
        config = read_json(authorization)
        self.domains = frozenset(config["allowed_domains"])
        validate_download_authorization(config)
        self.hooks["response"].append(self._consume)
        environment = shared_proxy_environment()
        self.trust_env = False
        self.proxies = {
            "http": environment["HTTP_PROXY"],
            "https": environment["HTTPS_PROXY"],
        }

    def send(self, request: requests.PreparedRequest, **kwargs):
        """发出网络请求前核对 HTTPS 域名，包括每一跳重定向。"""
        validate_download_authorization(read_json(self.authorization))
        parts = urlsplit(request.url or "")
        if parts.scheme != "https" or parts.hostname not in self.domains:
            raise ValueError("下载目标不在本次授权域名内")
        return super().send(request, **kwargs)

    def _consume(self, response: requests.Response, *args, **kwargs):
        """流式累计实际收到的内容，额度耗尽时关闭响应并明确失败。"""
        chunks = []
        config = read_json(self.authorization)
        remaining = int(config["max_bytes"]) - int(config["used_bytes"])
        if (
            remaining <= 0
            or int(response.headers.get("Content-Length") or 0) > remaining
        ):
            response.close()
            raise PermissionError("本次下载授权的剩余额度不足")
        try:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                with exclusive_lock(self.authorization.with_suffix(".lock"), wait=True):
                    config = read_json(self.authorization)
                    used = int(config["used_bytes"]) + len(chunk)
                    if used > int(config["max_bytes"]):
                        raise PermissionError("本次下载授权的总流量额度已耗尽")
                    config["used_bytes"] = used
                    write_json(self.authorization, config)
                chunks.append(chunk)
        except Exception:
            response.close()
            raise
        response._content = b"".join(chunks)
        response._content_consumed = True
        return response


def download_session() -> requests.Session:
    """通过统一策略构建 Yahoo 会话，保留既有域名和总字节授权。"""
    from qrs.config import get_settings

    from .transport_policy import build_http_session

    return build_http_session("yahoo_finance", get_settings())
