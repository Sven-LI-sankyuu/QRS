"""本组测试使用独立配置、空白主机登记和隔离存储，不导入旧执行服务。"""

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """覆盖父夹具，使用本组实际启动入口解析资源。"""
    for key in os.environ.copy():
        if key == "QRS_CI_REPORT":
            continue
        if key.startswith(("QRS_", "ALPACA_", "APCA_", "IBKR_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "host"))
    monkeypatch.setenv("QRS_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setenv("QRS_RUNTIME_ROOT", str(tmp_path / ".runtime"))
