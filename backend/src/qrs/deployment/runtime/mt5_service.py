"""生成无凭据 MT5 INI 与 ops 服务，在单进程组管理 Xvfb、终端和桥接进程。"""

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from qrs.brokers.adapters.mt5 import bridge_server
from qrs.brokers.adapters.mt5.terminal import MT5HeadlessConfig
from qrs.deployment.controls.execution_policy import ExecutionPolicy
from qrs.ops.contracts import HealthCheckSpec, RestartPolicy, ServiceSpec


def render_mt5_runtime_ini(
    policy: ExecutionPolicy, *, observation_only: bool = True, login: int | None = None
) -> str:
    """采用官方正式 INI 键；只读模式同时关闭 EA 和自动交易。"""
    enabled = int(policy.allow_order_submission and not observation_only)
    if login is not None and (type(login) is not int or login <= 0):
        raise ValueError("MT5 登录账号必须为正整数")
    return (
        "[Common]\nKeepPrivate=0\nNewsEnable=0\n"
        + (f"Login={login}\n" if login else "")
        + f"[Experts]\nEnabled={enabled}\nAllowLiveTrading={enabled}\n"
        + "AllowDllImport=0\nAccount=1\nProfile=1\n[StartUp]\nExpert=\nScript=\n"
    )


def mt5_service_spec(
    deployment_id: str,
    manifest_path: Path,
    config: MT5HeadlessConfig,
    backend_root: Path,
) -> ServiceSpec:
    """终端属于有状态服务，退出后必须先执行账户停单钩子。"""
    import re

    identity = re.sub("[^a-z0-9_]", "_", deployment_id.lower())
    return ServiceSpec(
        service_id=f"mt5_terminal_{identity}",
        display_name=f"MT5 无头终端 {deployment_id}",
        deployment_id=deployment_id,
        tier="trading_stateful",
        command=[
            sys.executable,
            "-m",
            "qrs.deployment.runtime.mt5_service",
            str(manifest_path),
        ],
        cwd=str(backend_root),
        env_file=str(config.env_file),
        healthcheck=HealthCheckSpec(
            type="bridge_http",
            target=f"http://127.0.0.1:{config.bridge_port}/health",
            token_env="QRS_MT5_BRIDGE_TOKEN",
            startup_seconds=120,
        ),
        restart_policy=RestartPolicy(
            mode="never_auto_restart_armed",
            disarm_command=[
                sys.executable,
                "-m",
                "qrs.cli.app",
                "deployment",
                "halt",
                deployment_id,
                "--reason",
                "ops_mt5_restart",
            ],
        ),
    )


def run_headless(
    config: MT5HeadlessConfig,
    policy: ExecutionPolicy,
    observation_only: bool,
    environment="paper",
    allow_live=False,
):
    """检查用户安装后拉起子进程，任一退出都会终止整组并真实失败。"""
    from qrs.storage.locking import exclusive_lock

    if environment not in {"paper", "live"} or (
        environment == "live" and not allow_live
    ):
        raise ValueError("MT5 无头实盘未授权或环境无效")
    if (
        not config.wine_prefix.is_dir()
        or not config.terminal_exe.is_file()
        or not config.windows_python.is_file()
    ):
        raise FileNotFoundError("MT5、Windows Python 或独立 Wine 前缀不存在")
    if not shutil.which(config.wine_binary) or not shutil.which(config.xvfb_binary):
        raise FileNotFoundError("Wine 或 Xvfb 不可用")
    if len(os.environ.get("QRS_MT5_BRIDGE_TOKEN", "")) < 24:
        raise ValueError("MT5 bridge 令牌缺失或过短")
    process_env = {
        **os.environ,
        "WINEPREFIX": str(config.wine_prefix),
        "DISPLAY": f":{config.display}",
    }
    children, stopping = [], False

    def stop(signum, frame):
        """由 ops 停机信号驱动同一包装进程退出。"""
        nonlocal stopping
        stopping = True

    def winpath(path):
        """通过相同前缀的 winepath 转换宿主路径。"""
        binary = (
            str(Path(config.wine_binary).with_name("winepath"))
            if "/" in config.wine_binary
            else "winepath"
        )
        return subprocess.check_output(
            [binary, "-w", str(path.resolve())], env=process_env, text=True, timeout=30
        ).strip()

    arm_file = config.wine_prefix / "qrs-human-arm.json"
    with exclusive_lock(config.wine_prefix / "qrs-terminal.lock", wait=False):
        previous = {
            sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)
        }
        try:
            config.runtime_ini.parent.mkdir(parents=True, exist_ok=True)
            config.runtime_ini.write_text(
                render_mt5_runtime_ini(
                    policy, observation_only=observation_only, login=config.login
                ),
                encoding="utf-8",
            )
            arm_file.unlink(missing_ok=True)
            if Path(f"/tmp/.X11-unix/X{config.display}").exists():
                raise RuntimeError("MT5 虚拟显示已被使用")
            children.append(
                subprocess.Popen(
                    [
                        config.xvfb_binary,
                        f":{config.display}",
                        "-screen",
                        "0",
                        "1280x800x24",
                        "-nolisten",
                        "tcp",
                    ],
                    env=process_env,
                )
            )
            deadline = time.monotonic() + 10
            while not Path(f"/tmp/.X11-unix/X{config.display}").exists():
                if children[0].poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Xvfb 启动失败")
                time.sleep(0.1)
            children.append(
                subprocess.Popen(
                    [
                        config.wine_binary,
                        str(config.terminal_exe),
                        "/portable",
                        "/config:" + winpath(config.runtime_ini),
                    ],
                    env=process_env,
                )
            )
            command = [
                config.wine_binary,
                str(config.windows_python),
                winpath(Path(bridge_server.__file__)),
                "--port",
                str(config.bridge_port),
                "--magic",
                str(config.magic),
                "--login",
                str(config.login),
                "--server",
                config.expected_server,
                "--terminal",
                winpath(config.terminal_exe),
                "--environment",
                environment,
            ]
            if config.server_clock:
                command.extend(
                    ["--server-clock", config.server_clock.model_dump_json()]
                )
            if allow_live:
                command.append("--allow-live")
            if policy.allow_order_submission and not observation_only:
                command.append("--allow-orders")
            if policy.require_human_arm:
                command.extend(["--arm-file", winpath(arm_file)])
            children.append(subprocess.Popen(command, env=process_env))
            while not stopping:
                if any(child.poll() is not None for child in children):
                    raise RuntimeError("MT5 无头子进程退出")
                time.sleep(0.25)
        finally:
            for child in reversed(children):
                if child.poll() is None:
                    child.terminate()
            for child in reversed(children):
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def main():
    """ops 只传单一部署清单路径，秘密从私有 env_file 继承。"""
    from qrs.deployment.definition.manifest import load_deployment_manifest

    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    manifest = load_deployment_manifest(args.manifest)
    if manifest.broker.kind != "mt5" or manifest.broker.headless is None:
        raise ValueError("清单未声明 MT5 无头配置")
    run_headless(
        manifest.broker.headless,
        manifest.execution_policy,
        manifest.observation_only,
        manifest.environment,
        manifest.broker.parameters.get("allow_live", False),
    )


if __name__ == "__main__":
    main()
