"""在部署内单独维护 IBKR 实时行情连接。历史查询和账户对账继续使用原连接。"""

import queue
from datetime import UTC, datetime
from threading import Event, Lock, Thread

from .ibkr_market_connection import run_market_connection
from .ibkr_market_data import IbkrMarketData
from .ibkr_session import MarketQuotaWait


class MarketStreamPending(ConnectionError):
    """行情连接尚未就绪，本次没有提交新的订阅名单。"""


class IsolatedIbkrMarketData(IbkrMarketData):
    """主循环提交订阅，后台只负责握手和重连，每代拥有独立的价格、请求及分钟缓存。"""

    def __init__(self, account_api, contracts, config, output):
        """保留原历史服务，为实时通道启动单独的只读客户号。"""
        client_id = config.ibkr_stream_client_id
        if client_id is None or client_id == account_api.config.client_id:
            raise ValueError("行情客户号必须与账户客户号分开")
        super().__init__(account_api, contracts, config, output, bind_callbacks=False)
        self._connection = account_api.config.model_copy(
            update={"client_id": client_id}
        )
        self._switch = Lock()
        self._live = None
        self._stop = Event()
        self._worker = Thread(target=self._run, name="ibkr-market", daemon=True)
        self._worker.start()

    def _notify(self, kind, payload):
        """接入与账户流分开的行情事件队列，调用方可直接识别连接代次。"""
        self.output.put((kind, payload), timeout=5)

    def _run(self):
        """可恢复的传输错误由连接层重试，身份等永久错误只封锁行情通道。"""
        try:
            run_market_connection(
                self._connection, self._serve, self._notify, stop=self._stop
            )
        except Exception as error:
            self._notify(
                "market_connection",
                {
                    "state": "unavailable",
                    "reason": f"{type(error).__name__}: {error}",
                    "at": datetime.now(UTC).isoformat(),
                },
            )

    def _serve(self, api):
        """归档此通道的原始消息，保证上一代清理完毕后才安装下一代。"""
        market = IbkrMarketData(api, self.contracts, self.config, self.output)
        with self._switch:
            self._live = market
        try:
            while not self._stop.is_set():
                if api.transport_lost:
                    raise ConnectionError(api.failure or "行情连接中断")
                if api.failure:
                    raise RuntimeError(api.failure)
                try:
                    kind, row = api.output.get(timeout=0.2)
                except queue.Empty:
                    continue
                # 专用客户号上的回报不进入账户或订单状态机。
                self._notify("market_source_message", {"kind": kind, "payload": row})
        finally:
            with self._switch:
                self._live = None
                if not self._stop.is_set():
                    market.disconnected(api.failure or "stream_closed")
                market.close()

    def update_subscriptions(self, instruments, *, quotes=None):
        """只确认实际发出的请求。断线时主循环保留所需名单并继续处理账户。"""
        with self._switch:
            market = self._live
            if market is None or market.api.transport_lost:
                raise MarketStreamPending("独立行情连接尚未就绪")
            try:
                market.update_subscriptions(instruments, quotes=quotes)
            except MarketQuotaWait:
                raise
            except OSError as error:
                if not (market._failed or isinstance(error, ConnectionError)):
                    raise
                market.api.transport_lost = True
                raise MarketStreamPending(str(error)) from error
            self.instruments = market.instruments.copy()

    def active_quotes(self):
        """取得当前连接实际发出的报价请求。"""
        with self._switch:
            return self._live.active_quotes() if self._live else set()

    def cooling_quotes(self):
        """取得当前连接中仍处于请求退避期的标的。"""
        with self._switch:
            return self._live.cooling_quotes() if self._live else set()

    def poll_health(self, *, quote_age, minute_age):
        """按部署时限核对当前代的有效数据年龄。"""
        with self._switch:
            if self._live:
                self._live.poll_health(quote_age=quote_age, minute_age=minute_age)

    def subscription_diagnostics(self):
        """仅暴露已握手且实际发出的行情请求。"""
        with self._switch:
            return self._live.subscription_diagnostics() if self._live else []

    def close(self):
        """等待独立客户号释放自己的请求和锁，历史与账户连接由运行器收尾。"""
        self._stop.set()
        self._worker.join(30)
        if self._worker.is_alive():
            raise RuntimeError("行情连接线程未完成清理")
