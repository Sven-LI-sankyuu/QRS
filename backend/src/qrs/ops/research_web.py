"""为独立工作区定位本机研究网页，核对同源执行事实后返回精确链接。

启动记录由当前用户保存，锁覆盖启动和就绪核对。只创建回环查询和静态网页进程。
"""

import fcntl
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from http.client import HTTPException
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import quote

from qrs.config import Settings
from qrs.experiment.artifacts.lifecycle import core_available, required_core_files
from qrs.experiment.definition.index import Registry
from qrs.io import read_json, write_json
from qrs.ops.web_check import _get, _port, _stop


def _installation(settings: Settings) -> tuple[Path, dict]:
    """解析当前解释器对应的源码安装和实际网页构建。"""
    root = Path(os.environ.get("QRS_PROJECT_ROOT") or sys.prefix).resolve()
    if not os.environ.get("QRS_PROJECT_ROOT"):
        root = (
            settings.backend_root.parent
            if (settings.backend_root / "src/qrs").is_dir()
            else root.parent
        )
    web = root / "frontend"
    index = web / "dist/index.html"
    server = web / "server/serve.mjs"
    if not index.is_file() or not server.is_file():
        raise ValueError(
            "缺少本机网页，请设置 QRS_PROJECT_ROOT 指向已完成 pnpm build 的安装根目录"
        )
    build = hashlib.sha256(index.read_bytes() + server.read_bytes()).hexdigest()[:12]
    package = distribution("qrs-sven")
    identity = package.read_text("RECORD") or package.version
    return web, {
        "workspace": str(settings.workspace_root),
        "storage": str(settings.storage_root.resolve()),
        "runtime": str(settings.runtime_root.resolve()),
        "web": str(web),
        "web_build": build,
        "python": sys.executable,
        "api": str(settings.backend_root),
        "api_build": hashlib.sha256(
            identity.encode() + (Path(__file__).parents[1] / "api/app.py").read_bytes()
        ).hexdigest(),
    }


def _request(record: dict, path: str, *, timeout: int = 30) -> dict:
    """每次只读指定网页，不接受重定向或其他实例的响应。"""
    headers = {
        "X-QRS-Web-Build": record["binding"]["web_build"],
        "X-QRS-Web-Instance": record["web_instance"],
    }
    if path == "/health":
        headers["X-QRS-API-Build"] = record["api_instance"]
    try:
        data = json.loads(
            _get(record["web_port"], path, expected_headers=headers, timeout=timeout)
        )
    except HTTPException as exc:
        raise ValueError(f"网页响应异常 {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"网页响应格式异常 {path}")
    return data


def _ready(record: dict) -> bool:
    """同时核对进程、直连后端、网页代理与实际访问范围。"""
    try:
        for pid in record["pids"]:
            os.kill(pid, 0)
        direct = _get(
            record["api_port"],
            "/health",
            timeout=2,
            expected_headers={"X-QRS-API-Build": record["api_instance"]},
        )
        return (
            json.loads(direct)["status"] == "ok"
            and _request(record, "/health", timeout=2)["status"] == "ok"
            and _request(record, "/api/runtime-config", timeout=2)["access_mode"]
            == "workspace"
        )
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        return False


def _serve(web: Path, binding: dict, directory: Path) -> dict:
    """仅启动本次需要的两个服务，就绪失败时只回收本次子进程。"""
    node = shutil.which("node")
    if not node:
        raise ValueError("启动本机网页需要 Node.js")
    api, port = _port(), _port()
    if api == port:
        raise ValueError("临时端口冲突，请重试打开网页")
    record = dict(
        binding=binding,
        api_port=api,
        web_port=port,
        pids=[],
        api_instance=secrets.token_hex(16),
        web_instance=secrets.token_hex(16),
    )
    env = {
        k: os.environ[k]
        for k in ("HOME", "PATH", "LANG", "LC_ALL", "TZ")
        if k in os.environ
    }
    env.update(
        QRS_WORKSPACE=binding["workspace"],
        QRS_STORAGE_ROOT=binding["storage"],
        QRS_RUNTIME_ROOT=binding["runtime"],
        QRS_ACCESS_MODE="workspace",
        QRS_SERVE_MODE="workspace",
        QRS_BACKEND_HOST="127.0.0.1",
        QRS_FRONTEND_HOST="127.0.0.1",
        QRS_BACKEND_PORT=str(api),
        QRS_FRONTEND_PORT=str(port),
    )
    log = directory / "web.log"
    with ExitStack() as cleanup, log.open("ab") as output:
        processes = []
        for command, identity in [
            (
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "uvicorn",
                    "qrs.api.app:create_app",
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(api),
                    "--lifespan",
                    "off",
                    "--no-access-log",
                ],
                {"QRS_BUILD_ID": record["api_instance"]},
            ),
            ([node, "server/serve.mjs"], {"QRS_WEB_INSTANCE": record["web_instance"]}),
        ]:
            process = subprocess.Popen(
                command,
                env=env | identity,
                cwd=web,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            cleanup.callback(_stop, process)
            processes.append(process)
            record["pids"].append(process.pid)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline and all(p.poll() is None for p in processes):
            if _ready(record):
                write_json(directory / "instance.json", record)
                cleanup.pop_all()
                return record
            time.sleep(0.15)
        raise RuntimeError(f"本机研究网页未就绪，检查 {log}")


def _instance(settings: Settings) -> dict:
    """按工作区串行核查或启动。旧记录不能证明归属时保留已有进程。"""
    web, binding = _installation(settings)
    key = hashlib.sha256(binding["workspace"].encode()).hexdigest()
    directory = Path.home() / ".local/state/qrs/web" / key
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        path = directory / "instance.json"
        if path.exists():
            record = read_json(path)
            if record["binding"] == binding and _ready(record):
                return record
        return _serve(web, binding, directory)


def review_reason(run: dict, experiment: dict, path: Path) -> str | None:
    """与网页按 result_run_id 选方案的规则一致，历史执行只交付记录。"""
    run_id = run["run_id"]
    if experiment["experiment_id"] != run["experiment_id"]:
        raise ValueError("网页运行与实验身份不一致")
    variants = experiment["variants"]
    matches = [
        (variant, row)
        for variant in variants
        for row in variant["executions"]
        if row["run_id"] == run_id
    ]
    if len(matches) != 1 or matches[0][1]["status"] != run["status"]:
        raise ValueError("无法唯一核对执行记录和状态")
    if run["status"] != "completed":
        return f"执行状态为 {run['status']}"
    selected = [v for v in variants if v["result_run_id"] == run_id]
    if not selected:
        return "该执行已不是方案当前结果"
    if len(selected) != 1 or selected[0] is not matches[0][0]:
        raise ValueError("方案与执行记录不一致")
    manifest = run["manifest"]
    if not manifest or not run["metrics"] or not core_available(run["artifact_state"]):
        return "结果工件不可用"
    if manifest["run_id"] != run_id or manifest["mode"] != experiment["mode"]:
        raise ValueError("工件与实验身份不一致")
    if experiment["mode"] == "backtest":
        required = required_core_files(run["artifact_state"])
    elif experiment["mode"] == "research":
        names = {item["path"] for item in manifest["files"]}
        if any(Path(name).name != name or name == ".." for name in names):
            raise ValueError("研究工件路径无效")
        if not names & {"factor_observations.parquet", "factor_value_refs.json"}:
            return "缺少因子观察或共享值引用"
        required = names | {
            "manifest.json",
            "metrics.json",
            "factor_metrics.json",
            "factors.parquet",
        }
    else:
        raise ValueError("该实验模式尚未支持本机复盘")
    if not all((path / name).is_file() for name in required):
        return "缺少复盘所需工件"
    return None


def open_run(settings: Settings, run_id: str) -> dict:
    """先从本地登记确认目标，再通过同源网页读取同一执行与实验。"""
    if not settings.workspace_root or not settings.registry_path.is_file():
        raise ValueError("请指定有运行记录的 QRS_WORKSPACE")
    registry = Registry(settings)
    path = registry.get_run_path(run_id)
    if not path.resolve().is_relative_to(settings.experiments_root.resolve()):
        raise ValueError("运行目录与工作区存储不一致，请核查本地映射和索引")
    record = _instance(settings)
    origin = f"http://127.0.0.1:{record['web_port']}"
    route = "/runs/" + quote(run_id, safe="")
    run = _request(record, "/api" + route)
    if (
        run["run_id"] != run_id
        or run["experiment_id"] != registry.get_run_record(run_id).experiment_id
    ):
        raise ValueError("网页运行与本地登记不一致")
    detail = "/experiments/" + quote(run["experiment_id"], safe="")
    experiment = _request(record, "/api" + detail)
    reason = review_reason(run, experiment, path)
    if not _ready(record):
        raise ValueError("网页归属已变化，请重新打开")
    return {
        "run_id": run_id,
        "experiment_id": run["experiment_id"],
        "status": run["status"],
        "kind": "run" if reason else "experiment",
        "reason": reason,
        "url": origin
        + (route if reason else detail + "?run=" + quote(run_id, safe="")),
        "scope": "loopback",
    }
