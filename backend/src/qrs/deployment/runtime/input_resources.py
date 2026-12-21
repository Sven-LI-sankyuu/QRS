"""持续部署输入的窄资源合同；不向工作区暴露发送、账户锁或内部券商连接。"""

from collections import deque
from queue import Queue
from time import monotonic


class MarketInputResources:
    """仅允许通过券商公开接口核验合约并建立只读行情流。"""

    def __init__(self, broker, symbols):
        """限制为已冻结标的，所需能力缺失时在绑定阶段明确失败。"""
        self._broker, self.symbols = broker, tuple(symbols)

    def instruments(self):
        """返回券商公开合同核验的完整证券映射。"""
        if not callable(getattr(self._broker, "subscription_instruments", None)):
            raise ValueError("券商未实现订阅证券核验合同")
        return self._broker.subscription_instruments(self.symbols)

    def open_stream(self, config, output):
        """委托适配器装配行情；连接及订阅所属资源仍由适配器关闭。"""
        if not callable(getattr(self._broker, "open_market_stream", None)):
            raise ValueError("券商未实现只读行情资源合同")
        return self._broker.open_market_stream(config, output)


class MarketInbox(Queue):
    """沿用行情队列的条件锁，合并唤醒，保留每条原始消息及账户变更序号。"""

    def __init__(self, maxsize):
        """注册进程内单调时钟，不持有券商或订单对象。"""
        super().__init__(maxsize)
        self.sequence = self.account = 0
        self.arrivals = deque()

    def _put(self, item):
        """与入队原子推进唤醒序号。"""
        super()._put(item)
        self.arrivals.append(monotonic())
        self.sequence += 1

    def _get(self):
        """同步移除已处理的时间戳。"""
        self.arrivals.popleft()
        return super()._get()

    def wake(self, *, account=False):
        """无行情载荷的回执同样唤醒到期检查。"""
        with self.not_empty:
            self.sequence += 1
            self.account += int(account)
            self.not_empty.notify_all()

    def snapshot(self):
        """返回等待凭证、账户变化和最老队列年龄。"""
        with self.not_empty:
            return (
                self.sequence,
                self.account,
                monotonic() - self.arrivals[0] if self.arrivals else 0,
            )

    def wait(self, sequence, seconds):
        """检查和休眠共用一把锁，处理期间新消息直接返回。"""
        with self.not_empty:
            self.not_empty.wait_for(
                lambda: self.sequence != sequence or self._qsize(), seconds
            )
