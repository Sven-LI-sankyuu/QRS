"""单循环领取到期投递，发送结果按租约写回，渠道故障互相隔离。"""

import logging
from collections.abc import Callable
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

    def tick(self) -> list[dict[str, str]]:
        """每轮每渠道最多一条，未知结果不重试，单条异常保留且继续下一渠道。"""
        results = []
        for channel in self.channels:
            claimed = self.store.claim_due(
                channel.channel_id, channel.minimum_send_interval, now=self.clock()
            )
            if claimed is None:
                continue
            try:
                result = self.adapters[channel.channel_id].send(event_from_row(claimed))
            except Exception as exc:
                LOG.error("渠道适配器异常：%s", type(exc).__name__)
                result = SendResult(
                    state="unknown_timeout",
                    error="adapter_exception:" + type(exc).__name__,
                )
            self.store.finish(claimed, result, now=self.clock())
            results.append(
                {"delivery_id": claimed["delivery_id"], "result": result.state}
            )
        return results
