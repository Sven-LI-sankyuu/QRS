"""数据基础设施验收共享离线样本，阻断 TCP 以保证生成器没有隐藏下载。"""

from unittest.mock import patch

import pytest

from qrs.config import Settings
from qrs.data.assets.demo.demo_fixture import seed_demo
from qrs.data.research.pit_panel import PITDataPanel, PITPanelRequest


@pytest.fixture(scope="session")
def demo_settings(tmp_path_factory):
    """使用一次正式 seed 发布的只读样本，测试不得改写源文件。"""
    root = tmp_path_factory.mktemp("demo-infrastructure")
    settings = Settings(backend_root=root, storage_root=root / "storage")
    with patch("socket.socket.connect", side_effect=AssertionError("离线验收禁止 TCP")):
        metadata = seed_demo(settings)
    return settings, metadata


def panel_request(metadata, **overrides):
    """从已发布的精确 revision 建立完整研究请求。"""
    feeds = metadata["feeds"]
    values = {
        "price_feed": "demo.us_equity.1d.raw@" + feeds["demo.us_equity.1d.raw"],
        "universe": metadata["universe"],
        "financial_feed": "demo.us_financial_facts@" + feeds["demo.us_financial_facts"],
        "industry_feed": "demo.us_industry@" + feeds["demo.us_industry"],
        "benchmark_feed": "demo.us_benchmark.1d@" + feeds["demo.us_benchmark.1d"],
        "start": "2023-01-03",
        "end_exclusive": "2026-01-01",
    }
    values.update(overrides)
    return PITPanelRequest(**values)


def make_panel(demo_settings, **overrides):
    """返回已冻结输入的面板，视图仍由正式公共读取器产生。"""
    settings, metadata = demo_settings
    return PITDataPanel(settings, panel_request(metadata, **overrides))
