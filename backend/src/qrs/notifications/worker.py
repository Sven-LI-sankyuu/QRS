"""单循环领取到期投递，发送结果按租约写回，渠道故障互相隔离。"""

import logging
import time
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
        self.check_permission = lambda event, claimed: None
        self.running = {}
        self.failures = {}
        self.progress = {}
        self.still_expected = lambda event: True

    def _send_channel(self, channel: ChannelConfig) -> dict[str, str] | None:
        """每个渠道独立请求并写回实际结果，不让另一渠道等待其网络超时。"""
        claimed = self.store.claim_due(
            channel.channel_id, channel.minimum_send_interval, now=self.clock()
        )
        if claimed is None:
            return None
        try:
            event = event_from_row(claimed)
        except (ValueError, KeyError, TypeError):
            self.store.cancel_claimed(claimed, "invalid_event")
            return dict(delivery_id=claimed["delivery_id"], result="invalid_event")
        try:
            if (
                claimed["incident"]
                and event.payload.metadata.get("subtype") == "recovery"
                and not self.store.fault_received(claimed)
            ):
                self.store.cancel_claimed(claimed, "fault_not_received")
                return dict(
                    delivery_id=claimed["delivery_id"], result="fault_not_received"
                )
            if not self.still_expected(event):
                reason = (
                    "observation_stopped"
                    if event.payload.metadata.get("observation_service")
                    else "deployment_inactive"
                )
                self.store.cancel_claimed(claimed, reason)
                return {
                    "delivery_id": claimed["delivery_id"],
                    "result": reason,
                }
            reason = self.check_permission(event, claimed)
        except Exception:
            self.store.cancel_claimed(claimed, "configuration_invalid_before_send")
            raise
        if reason:
            self.store.cancel_claimed(claimed, reason)
            return {
                "delivery_id": claimed["delivery_id"],
                "result": reason,
            }
        try:
            result = self.adapters[channel.channel_id].send(event)
        except Exception as exc:
            LOG.error("渠道适配器异常：%s", type(exc).__name__)
            result = SendResult(
                state="unknown_timeout", error="adapter_exception:" + type(exc).__name__
            )
        self.store.finish(claimed, result, now=self.clock())
        return {"delivery_id": claimed["delivery_id"], "result": result.state}

    def poll(self, pool, *, drain=False):
        """只收割已完成请求，空闲渠道立即续领，切换时只收尾。"""
        results = []
        for channel in self.channels:
            name = channel.channel_id
            if name in self.running:
                future, started = self.running[name]
                if not future.done():
                    self.progress[name]["busy_seconds"] = round(
                        time.monotonic() - started, 3
                    )
                    continue
                del self.running[name]
                try:
                    result = future.result()
                    self.failures.pop(name, None)
                    if result:
                        results.append(result)
                        self.progress[name]["last_result_at"] = self.clock().isoformat()
                        self.progress[name]["result"] = result["result"]
                except Exception as error:
                    LOG.exception("渠道处理失败 %s", name)
                    self.failures[name] = type(error).__name__
            if not drain:
                self.progress.setdefault(name, {})["busy_seconds"] = 0
                self.running[name] = (
                    pool.submit(self._send_channel, channel),
                    time.monotonic(),
                )
        return results

    def _batch(self, channel):
        """单次命令最多处理一小批，慢目标不阻塞同轮快目标。"""
        results = []
        for _ in range(16):
            result = self._send_channel(channel)
            if not result:
                break
            results.append(result)
            if channel.minimum_send_interval:
                break
        return results

    def tick(self) -> list[dict[str, str]]:
        """各渠道独立处理有限批次，常驻发送使用非阻塞轮询。"""
        if not self.channels:
            return []
        with ThreadPoolExecutor(
            max_workers=min(len(self.channels), 16), thread_name_prefix="notification"
        ) as executor:
            return [
                result
                for batch in executor.map(self._batch, self.channels)
                for result in batch
            ]
