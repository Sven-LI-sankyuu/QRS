"""持续部署输入的窄资源合同；不向工作区暴露发送、账户锁或内部券商连接。"""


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
