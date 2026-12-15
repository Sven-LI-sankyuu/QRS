"""单循环领取到期投递，发送结果按租约写回，渠道故障互相隔离。"""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from .contracts import ChannelAdapter, ChannelConfig, SendResult
from .store import NotificationStore, event_from_row

LOG = logging.getLogger(__name__)


class NotificationWorker:
    """发送器只持有配置、渠道与发件箱，不读取任何业务状态文件。"""

    def __init__(
        self,
        store: NotificationStore,
        channels: list[ChannelConfig],
        adapters: dict[str, ChannelAdapter],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """注入渠道便于隔离故障演练，生产者无需了解实际适配器。"""
        self.store, self.channels, self.adapters = store, channels, adapters
        self.clock = clock or (lambda: datetime.now(UTC))
        self.configuration_errors: dict[str, str] = {}
        self.permit_event = lambda event: True
        self.still_expected = lambda event: True

    def _send_channel(self, channel: ChannelConfig) -> dict[str, str] | None:
        """每个渠道独立请求并写回实际结果，不让另一渠道等待其网络超时。"""
        claimed = self.store.claim_due(
            channel.channel_id, channel.minimum_send_interval, now=self.clock()
        )
        if claimed is None:
            return None
        event = event_from_row(claimed)
        try:
            if not self.still_expected(event):
                self.store.cancel_claimed(claimed, "observation_stopped")
                return {
                    "delivery_id": claimed["delivery_id"],
                    "result": "observation_stopped",
                }
            permitted = self.permit_event(event)
        except Exception:
            self.store.cancel_claimed(claimed, "configuration_invalid_before_send")
            raise
        if not permitted:
            self.store.cancel_claimed(claimed, "subscription_disabled")
            return {
                "delivery_id": claimed["delivery_id"],
                "result": "subscription_disabled",
            }
        try:
            result = self.adapters[channel.channel_id].send(event_from_row(claimed))
        except Exception as exc:
            LOG.error("渠道适配器异常：%s", type(exc).__name__)
            result = SendResult(
                state="unknown_timeout", error="adapter_exception:" + type(exc).__name__
            )
        self.store.finish(claimed, result, now=self.clock())
        return {"delivery_id": claimed["delivery_id"], "result": result.state}

    def tick(self) -> list[dict[str, str]]:
        """各渠道并行且每轮至多一条；租约和限流仍由数据库独占领取。"""
        if not self.channels:
            return []
        with ThreadPoolExecutor(
            max_workers=len(self.channels), thread_name_prefix="notification"
        ) as executor:
            return [
                result
                for result in executor.map(self._send_channel, self.channels)
                if result is not None
            ]
