"""把结构化事件渲染为飞书JSON 2.0卡片，发送期间严格区分未知结果。"""

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Callable
from urllib.parse import urlsplit

import requests

from qrs.preferences import MarketColorConvention

from ..contracts import NotificationEvent, SendResult
from .feishu_templates import render_pages as render_pages


def validate_webhook(webhook: str) -> None:
    """离线核对飞书机器人地址，不构造发送器。"""
    target = urlsplit(webhook)
    if (
        target.scheme != "https"
        or target.hostname != "open.feishu.cn"
        or target.username
        or target.password
        or target.query
        or target.fragment
        or target.port not in (None, 443)
        or not re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9_-]+", target.path)
    ):
        raise ValueError("飞书Webhook目标无效或未配置")


class FeishuWebhookAdapter:
    """Webhook只发送并读取业务回执，永不推断群消息已读或实际消息编号。"""

    def __init__(
        self,
        webhook: str,
        secret: str | None = None,
        *,
        market_color_convention: Callable[[], MarketColorConvention] | None = None,
    ) -> None:
        """检查明确目标，凭据由配置装配边界注入。"""
        validate_webhook(webhook)
        self.webhook, self.secret = webhook, secret
        self.market_color_convention = market_color_convention

    def send(self, event: NotificationEvent) -> SendResult:
        """只发送一次完整卡片，响应丢失保留未知且禁止自动重发。"""
        convention = "green_up"
        if self.market_color_convention:
            try:
                convention = self.market_color_convention()
            except Exception:
                import logging

                logging.getLogger(__name__).warning("配色偏好不可读，采用默认配色")
        try:
            (page,) = render_pages(event, market_color_convention=convention)
        except Exception as exc:
            return SendResult(
                state="permanent_error", error="invalid_payload:" + type(exc).__name__
            )
        if self.secret:
            stamp = str(int(time.time()))
            signature = hmac.new(
                f"{stamp}\n{self.secret}".encode(), b"", hashlib.sha256
            )
            page.update(
                timestamp=stamp, sign=base64.b64encode(signature.digest()).decode()
            )
        try:
            encoded = json.dumps(page, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, TypeError) as exc:
            return SendResult(
                state="permanent_error", error="invalid_payload:" + type(exc).__name__
            )
        try:
            response = requests.post(
                self.webhook,
                data=encoded,
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=(3, 10),
                allow_redirects=False,
            )
            if response.status_code == 429:
                return SendResult(state="retryable_error", error="http_429")
            if response.status_code >= 500:
                return SendResult(state="unknown_timeout", error="http_5xx")
            if response.status_code != 200:
                return SendResult(
                    state="permanent_error", error=f"http_{response.status_code}"
                )
            body = response.json()
            code = body.get("code") if isinstance(body, dict) else None
            if type(code) is not int and not (
                isinstance(code, str) and re.fullmatch(r"-?[0-9]{1,19}", code)
            ):
                return SendResult(
                    state="unknown_timeout", error="invalid_business_response"
                )
            if int(code) == 0:
                return SendResult(state="sent")
            state = (
                "retryable_error"
                if int(code) in {11232, 11233, 11247, 230020}
                else "permanent_error"
            )
            return SendResult(state=state, error="provider_code:" + str(code))
        except requests.ConnectTimeout:
            return SendResult(state="retryable_error", error="connect_timeout")
        except (requests.RequestException, ValueError) as exc:
            return SendResult(state="unknown_timeout", error=type(exc).__name__)
