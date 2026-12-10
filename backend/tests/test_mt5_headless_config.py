"""核对官方 INI 键、只读权限和 ops 有状态终端规格。"""

import configparser
from pathlib import Path

import pytest

from qrs.deployment.controls.execution_policy import ExecutionPolicy
from qrs.deployment.runtime.mt5_service import (
    MT5HeadlessConfig,
    mt5_service_spec,
    render_mt5_runtime_ini,
)


def test_observation_ini_disables_automated_trading():
    """即便发布允许下单，只读模式仍强制关闭 EA 与自动交易。"""
    policy = ExecutionPolicy(allow_order_submission=True)
    ini = configparser.ConfigParser()
    ini.read_string(render_mt5_runtime_ini(policy, observation_only=True, login=12345))
    assert ini["Experts"]["Enabled"] == "0"
    assert ini["Experts"]["AllowLiveTrading"] == "0"
    assert ini["Experts"]["AllowDllImport"] == "0"
    assert ini["StartUp"]["Expert"] == "" and ini["StartUp"]["Script"] == ""
    executable = render_mt5_runtime_ini(policy, observation_only=False)
    assert "Enabled=1" in executable and "AllowLiveTrading=1" in executable
    assert "Password" not in executable and "ExpertsEnable" not in executable


def test_mt5_ops_service_is_locked_on_crash(tmp_path):
    """终端只通过 ops 托管，带部署归属、鉴权探针及真实停单钩子。"""
    config = MT5HeadlessConfig(
        terminal_exe=tmp_path / "terminal64.exe",
        windows_python=tmp_path / "python.exe",
        wine_prefix=tmp_path / "prefix",
        runtime_ini=tmp_path / "runtime.ini",
        env_file=tmp_path / "secret.env",
        display=81,
        bridge_port=17851,
        magic=71,
        login=12345,
    )
    spec = mt5_service_spec(
        "demo-paper", Path("/tmp/deployment.yaml"), config, tmp_path
    )
    assert spec.service_id == "mt5_terminal_demo_paper"
    assert spec.deployment_id == "demo-paper"
    assert spec.tier == "trading_stateful"
    assert spec.restart_policy.mode == "never_auto_restart_armed"
    assert "halt" in spec.restart_policy.disarm_command
    assert spec.healthcheck.type == "bridge_http"
    assert spec.healthcheck.token_env == "QRS_MT5_BRIDGE_TOKEN"


def test_compiler_receipt_freezes_all_native_sources(tmp_path):
    """MetaEditor 实际读取的主程序和包含文件均须出现在原生模型的冻结副本。"""
    from qrs.strategy.definition.mt5_build import compiler_inputs

    terminal = tmp_path / "MQL5"
    source = terminal / "Experts" / "Example.mq5"
    include = terminal / "Include" / "Rule.mqh"
    for f in (source, include):
        f.parent.mkdir(parents=True)
        f.write_text("sample")
    log = tmp_path / "compile.log"
    log.write_text(
        "C:\\MQL5\\Experts\\Example.mq5 : information: compiling "
        "C:\\MQL5\\Experts\\Example.mq5\n"
        "C:\\MQL5\\Experts\\Example.mq5 : information: including "
        "C:\\MQL5\\Include\\Rule.mqh\n"
        "Result: 0 errors, 0 warnings, 12 ms elapsed\n",
        encoding="utf-16",
    )
    entry, sources = compiler_inputs(log, terminal, "Example")
    assert sources[entry] == source and set(sources.values()) == {source, include}
    include.unlink()
    with pytest.raises(ValueError, match="缺失"):
        compiler_inputs(log, terminal, "Example")
