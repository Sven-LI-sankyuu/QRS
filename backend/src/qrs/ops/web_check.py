"""网页切换前在回环端口装配候选服务，核验真实资源、概览和只读边界。

沿用清单的命令、工作目录及依赖。临时接口禁用启动任务，检查完成后回收子进程。
"""

import json
import os
import re
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack
from http.client import HTTPConnection
from pathlib import Path

from dotenv import dotenv_values

from .contracts import ServiceSpec


def _port():
    """向系统申请一个未被占用的回环端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(
    port,
    path,
    status=200,
    method="GET",
    headers=None,
    *,
    expected_headers=None,
    timeout=30,
):
    """只访问候选进程，不跟随重定向或继承代理。"""
    client = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        client.request(method, path, headers=headers or {})
        response = client.getresponse()
        if response.status != status:
            raise ValueError(f"候选网页核验失败，预期 {status}，实际 {response.status}")
        for key, value in (expected_headers or {}).items():
            if response.getheader(key) != value:
                raise ValueError(f"本机网页实例不匹配（{key}）")
        return response.read()
    finally:
        client.close()


def _stop(process):
    """正常结束候选进程，超时后只清理该子进程。"""
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _start(stack, spec, command, port, **overrides):
    """要求候选进程持续存活并返回真实健康响应。"""
    env = dict(os.environ)
    if spec.env_file:
        env.update(
            {
                k: v
                for k, v in dotenv_values(spec.env_file, interpolate=False).items()
                if v is not None
            }
        )
    process = subprocess.Popen(
        command, cwd=spec.cwd, env={**env, **overrides}, stdout=subprocess.DEVNULL
    )
    stack.callback(_stop, process)
    deadline = time.monotonic() + spec.healthcheck.startup_seconds
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if json.loads(_get(port, "/health")).get("status") == "ok":
                return process
        except ConnectionRefusedError:
            time.sleep(0.1)
    raise ValueError(f"候选服务未就绪，保留原进程 {spec.service_id}")


def check_web_release(specs: list[ServiceSpec], service_id: str | None):
    """仅当实际网页服务进入重启范围时，在发送控制请求之前验证两端。"""
    services = {spec.service_id: spec for spec in specs}
    web = services.get("web_frontend")
    if not web or service_id not in {None, "web_frontend", "web_api"}:
        return
    api = services.get("web_api")
    if api is None or "qrs.api.app:create_app" not in api.command:
        raise ValueError("缺少配套的网页接口候选命令")
    backend, local, public = _port(), _port(), _port()
    if len({backend, local, public}) != 3:
        raise ValueError("候选端口冲突")
    with ExitStack() as stack:
        command = api.command.copy()
        command[command.index("--host") + 1] = "127.0.0.1"
        command[command.index("--port") + 1] = str(backend)
        command.extend(["--lifespan", "off", "--no-access-log"])
        server = _start(stack, api, command, backend)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        auth = root / "auth.json"
        auth.write_text(
            json.dumps(
                dict(
                    schema_version=2,
                    username_salt="0" * 64,
                    username_hash="0" * 128,
                    password_salt="0" * 64,
                    password_hash="0" * 128,
                )
            )
        )
        auth.chmod(0o600)
        frontend = _start(
            stack,
            web,
            web.command,
            local,
            QRS_FRONTEND_HOST="127.0.0.1",
            QRS_BACKEND_HOST="127.0.0.1",
            QRS_BACKEND_PORT=str(backend),
            QRS_FRONTEND_PORT=str(local),
            QRS_PUBLIC_FRONTEND_PORT=str(public),
            QRS_PUBLIC_AUTH_FILE=str(auth),
            QRS_SERVE_MODE="both",
        )
        html = _get(local, "/").decode()
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+\.(?:js|css))"', html)
        if not assets or not any(path.endswith(".js") for path in assets):
            raise ValueError("候选首页缺少构建资源")
        for path in assets:
            content = _get(local, path)
            if not content or content.lstrip().startswith(b"<"):
                raise ValueError("候选静态资源不可用")
        from qrs.api.queries.overview_models import OverviewSummary

        overview = OverviewSummary.model_validate_json(_get(local, "/api/overview"))
        if overview.errors:
            raise ValueError("候选概览区域读取失败：" + ",".join(overview.errors))
        config = json.loads(_get(public, "/api/runtime-config"))
        if config["allow_writes"] or config["access_mode"] != "public_readonly":
            raise ValueError("候选公网入口权限异常")
        _get(public, "/api/overview", 401)
        _get(public, "/api/preferences", 403, "POST")
        _get(backend, "/api/preferences", 403, "POST", {"x-quant-reader": "public"})
        if server.poll() is not None or frontend.poll() is not None:
            raise ValueError("候选服务意外退出")
