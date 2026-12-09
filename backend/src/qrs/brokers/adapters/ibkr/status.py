"""集中定义 IBKR 连接事实和协议消息类别，供探针与账户读取复用。

协议恢复消息只描述连接或订阅，不会抹除一次查询已经发生的失败。
账户身份、查询完成回调和交易授权继续由各自的消费边界核验。
"""

import ast
from enum import StrEnum
from typing import Any


class MarketDataSessionConflict(ConnectionError):
    """保留券商 10197 原文，允许已授权的观察服务执行受控恢复。"""

    def __init__(self, payload: dict[str, Any]) -> None:
        """只接受结构化 10197，其他行情或权限错误继续使用原错误边界。"""
        if payload.get("code") != 10197:
            raise ValueError("行情会话冲突必须来自 IBKR 10197")
        self.payload = dict(payload)
        super().__init__(f"运行来源故障: market_failure: {self.payload}")


def market_session_conflict(error: Exception | str) -> dict[str, Any] | None:
    """识别结构化异常或既有冻结服务的精确错误前缀，拒绝普通文本匹配。"""
    if isinstance(error, MarketDataSessionConflict):
        return dict(error.payload)
    text = str(error)
    prefix = "运行来源故障: market_failure: "
    if not text.startswith(prefix) or len(text) > 8192:
        return None
    try:
        payload = ast.literal_eval(text[len(prefix) :])
    except (ValueError, SyntaxError, TypeError, RecursionError):
        return None
    if not isinstance(payload, dict) or payload.get("code") != 10197:
        return None
    return payload


class ConnectionState(StrEnum):
    """一次连接探测的三种结论；任务需求和恢复动作单独记录。"""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    UNKNOWN = "unknown"


class MessageKind(StrEnum):
    """保留服务通知、连接中断、两类恢复和请求错误的协议区别。"""

    SERVICE_STATUS = "service_status"
    CONNECTION_LOST = "connection_lost"
    RESTORED = "restored"
    SUBSCRIPTIONS_LOST = "subscriptions_lost"
    ERROR = "error"


CONNECTION_LOST_CODES = frozenset({502, 504, 1100, 1300, 2110})
SERVICE_STATUS_CODES = frozenset({2103, 2104, 2105, 2106, 2107, 2108, 2119, 2157, 2158})


def message_kind(request_id: int, code: int) -> MessageKind:
    """按官方代码区分全局通知；带具体请求身份的错误保持失败。"""
    if code in CONNECTION_LOST_CODES:
        return MessageKind.CONNECTION_LOST
    if request_id == -1:
        if code == 1102:
            return MessageKind.RESTORED
        if code == 1101:
            return MessageKind.SUBSCRIPTIONS_LOST
        if code in SERVICE_STATUS_CODES:
            return MessageKind.SERVICE_STATUS
    return MessageKind.ERROR
