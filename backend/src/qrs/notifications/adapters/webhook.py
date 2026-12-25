"""只把公开摘要发送到显式配置的 JSON 端点，不跟随重定向。"""

import hashlib
from urllib.parse import urlsplit

import requests

from ..contracts import NotificationEvent, SendResult


class WebhookAdapter:
    """通用回调使用同一投递状态合同，HTTP成功只表示端点接受。"""

    def __init__(self, target: str) -> None:
        """生产目标要求HTTPS，隔离本机测试允许环回HTTP。"""
        url = urlsplit(target)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.fragment
            or (
                url.scheme != "https"
                and not (
                    url.scheme == "http"
                    and url.hostname in {"127.0.0.1", "localhost", "::1"}
                )
            )
        ):
            raise ValueError("Webhook目标须使用HTTPS或本机测试地址")
        self.target = target

    def send(self, event: NotificationEvent) -> SendResult:
        """明确拒绝与响应丢失分别记录，异常不包含目标秘密。"""
        from .feishu_format import visible

        identity = hashlib.sha256(event.dedupe_key.encode()).hexdigest()
        public = dict(
            event_id=identity,
            source=event.source,
            category=event.category,
            severity=event.severity,
            alert_tier=event.alert_tier,
            created_at=event.created_at.isoformat(),
            title=visible(event.title),
            summary=visible(event.payload.summary or ""),
        )
        try:
            response = requests.post(
                self.target,
                json=public,
                headers={"Idempotency-Key": identity},
                timeout=(3, 10),
                allow_redirects=False,
            )
        except requests.ConnectTimeout:
            return SendResult(state="retryable_error", error="connect_timeout")
        except requests.RequestException as exc:
            return SendResult(state="unknown_timeout", error=type(exc).__name__)
        if 200 <= response.status_code < 300:
            return SendResult(
                state="sent", external_message_id=response.headers.get("X-Message-Id")
            )
        return SendResult(
            state="retryable_error"
            if response.status_code == 429
            else "unknown_timeout"
            if response.status_code >= 500
            else "permanent_error",
            error=f"http_{response.status_code}",
        )
