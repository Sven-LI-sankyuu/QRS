"""测试使用隔离的主机账户登记与临时存储，避免连接开发者工作区。"""

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """每个场景共享自己的主机账户归属，同一场景内可创建多个工作区。"""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "host-state"))
    if not os.environ.get("QRS_WORKSPACE") and not os.environ.get("QRS_STORAGE_ROOT"):
        monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "qrs-storage"))
