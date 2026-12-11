"""测试使用隔离的主机账户登记与临时存储，避免连接开发者工作区。"""

import pytest
from support.data_fixtures import demo_settings as demo_settings
from support.replay_fixtures import full_research_cases as full_research_cases
from support.replay_fixtures import runtime_factory as runtime_factory


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """每个场景共享自己的主机账户归属，同一场景内可创建多个工作区。"""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "host-state"))
    for key in (
        "QRS_WORKSPACE",
        "QRS_PROJECT_ROOT",
        "QRS_PLUGIN_PATHS",
        "QRS_PROXY_CONFIG",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "qrs-storage"))
    monkeypatch.setenv("QRS_RUNTIME_ROOT", str(tmp_path / "runtime"))


@pytest.fixture
def replay_strategy(monkeypatch):
    """仅为受控回放验账登记合成样本的测试策略。"""
    from support.replay.multifactor import _register_multifactor_portfolio_core

    from qrs.strategy.definition.registry import STRATEGIES

    monkeypatch.setitem(
        STRATEGIES, "multifactor_portfolio_core", _register_multifactor_portfolio_core
    )
