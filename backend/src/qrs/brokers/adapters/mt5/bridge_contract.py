"""冻结本机 MT5 JSON-HTTP 协议；凭据只放请求头，所有响应声明绑定魔术号。"""

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field

from qrs.brokers.contracts import BrokerModel, BrokerOrderRequest

PROTOCOL_VERSION = "qrs-mt5-2"
TOKEN_HEADER = "X-QRS-Bridge-Token"
READ_ENDPOINTS = frozenset(
    {
        "/health",
        "/terminal_info",
        "/symbol_info",
        "/tick",
        "/account",
        "/margin",
        "/risk/inventory",
        "/positions",
        "/orders",
        "/history/deals",
        "/history/orders",
    }
)
WRITE_ENDPOINTS = frozenset({"/order/send", "/order/cancel"})


class BridgeSymbolRequest(BrokerModel):
    """品种查询参数。"""

    symbol: str = Field(min_length=1)


class BridgeHistoryRequest(BrokerModel):
    """UTC 半开历史区间，由客户端执行时区和顺序检查。"""

    start: str
    end_exclusive: str


class BridgeCancelRequest(BrokerModel):
    """撤单只能引用券商整数票号。"""

    order_id: int = Field(gt=0)


class BridgeOrderRequest(BrokerOrderRequest):
    """桥接服务接收同一标准订单，禁止任意原生字段透传。"""


class BridgeResponse(BrokerModel):
    """所有端点共用的严格响应信封；原生结果保持完整字段。"""

    version: Literal["qrs-mt5-2"]
    account_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    magic: int = Field(strict=True, gt=0)
    request_sha256: str | None = None
    phase: Literal["not_submitted", "unknown", "returned"] | None = None
    result: dict[str, Any] | list[dict[str, Any]]


def validate_bridge_url(url: str) -> str:
    """只接受 IPv4 回环 HTTP，禁用认证 URL、路径和查询字符串。"""
    parts = urlsplit(url)
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or not parts.port
        or parts.username
        or parts.password
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ValueError("MT5 bridge 必须使用 http://127.0.0.1:<port>")
    return url.rstrip("/")
