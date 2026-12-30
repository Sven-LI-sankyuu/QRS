"""共享确定性样本；供各层测试独立导入。"""

import threading

import pytest

from qrs.brokers.adapters.mt5.adapter import MT5Broker
from qrs.brokers.adapters.mt5.bridge_server import BridgeBackend, create_server
from support.broker_fixtures import FakeMT5

TOKEN = "test-local-bridge-token-123456789"


@pytest.fixture
def bridge():
    """启动真实 HTTPServer 并保证退出时回收线程和监听端口。"""
    fake = FakeMT5()
    backend = BridgeBackend(
        fake, magic=71, login=fake.login, allow_orders=True, expected_server=fake.server
    )
    server = create_server(backend, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    broker = MT5Broker(
        url,
        TOKEN,
        magic=71,
        login=fake.login,
        allow_orders=True,
        expected_server=fake.server,
    )
    broker.connect()
    try:
        yield broker, fake, url, backend
    finally:
        broker.disconnect()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()
