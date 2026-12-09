"""按显式登记类型装配券商，延迟导入隔离可选依赖。"""

from importlib import import_module

from qrs.brokers.contracts import BrokerAdapter
from qrs.optional_dependencies import optional_import_error

ADAPTERS = {
    "paper_sim": ("adapters.simulated.broker", "PaperSimBroker"),
    "alpaca": ("adapters.alpaca.adapter", "AlpacaBroker"),
    "ibkr": ("adapters.ibkr.adapter", "IBKRBrokerAdapter"),
    "mt5": ("adapters.mt5.adapter", "MT5Broker"),
}


def create_broker(broker_kind: str, **parameters) -> BrokerAdapter:
    """未知类型直接拒绝，不推测券商或回退到模拟账户。"""
    if broker_kind not in ADAPTERS:
        raise ValueError(f"未登记券商类型: {broker_kind}")
    module, name = ADAPTERS[broker_kind]
    try:
        factory = getattr(import_module(f"qrs.brokers.{module}"), name)
    except ModuleNotFoundError as error:
        raise optional_import_error(
            error, "ibkr" if broker_kind == "ibkr" else None
        ) from None
    return factory(**parameters)
