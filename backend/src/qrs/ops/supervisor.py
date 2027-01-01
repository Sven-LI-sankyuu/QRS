"""单事件循环监督独立进程组，状态写入单表，业务动作仅通过显式命令调用。"""

import asyncio
import json
import os
import signal
import socket
import sqlite3
import struct
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from dotenv import dotenv_values

from qrs.storage.locking import exclusive_lock

from .contracts import ServiceRuntimeRow, ServiceSpec
from .logs import RotatingLog, last_error_line
from .store import OpsStore


def now() -> str:
    """返回带时区的统一运行时间。"""
    return datetime.now(UTC).isoformat()


def account_probe(spec: ServiceSpec, pid: int) -> None:
    """核对控制口的真实进程和已载入发布。健康探针只验证可响应，不授予交易权。"""
    target = spec.healthcheck.target
    release = spec.command[6]
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as link:
        link.settimeout(2)
        link.connect("\0qrs-execution-" + target)
        owner, uid, _ = struct.unpack(
            "3i", link.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if owner != pid or uid != os.getuid():
            raise ValueError("账户响应端与受监督进程不同")
        link.sendall(
            json.dumps(dict(op="heartbeat", release=release, args={})).encode()
        )
        response = json.loads(link.recv(8192))
    if (
        not response["ok"]
        or response["result"]["pid"] != pid
        or response["result"]["release"] != release
    ):
        raise ValueError("账户未按原发布接管")


def probe(spec: ServiceSpec) -> None:
    """读取 HTTP 或 SQLite 单列心跳，异常保持可见。"""
    check = spec.healthcheck
    if check.type == "http":
        with urlopen(check.target, timeout=1) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
    elif check.type == "tcp":
        host, port = check.target.rsplit(":", 1)
        with socket.create_connection((host.strip("[]"), int(port)), timeout=1):
            pass
    elif check.type == "bridge_http":
        environment = {
            **os.environ,
            **(dotenv_values(spec.env_file) if spec.env_file else {}),
        }
        token = environment.get(check.token_env or "")
        if not token:
            raise ValueError("MT5 bridge 健康探针缺少令牌")
        from qrs.brokers.adapters.mt5.bridge_contract import validate_bridge_url

        validate_bridge_url(check.target.removesuffix("/health"))
        request = Request(check.target, headers={"X-QRS-Bridge-Token": token})
        with build_opener(ProxyHandler({})).open(request, timeout=1) as response:
            if not json.load(response)["result"]["healthy"]:
                raise RuntimeError("MT5 bridge 未就绪")
    elif check.type == "heartbeat":
        with sqlite3.connect(f"file:{check.target}?mode=ro", uri=True) as connection:
            row = connection.execute(check.query).fetchone()
        if not row or not row[0]:
            raise RuntimeError("缺少服务心跳")
        stamp = datetime.fromisoformat(row[0])
        if (
            not stamp.tzinfo
            or not 0
            <= (datetime.now(UTC) - stamp).total_seconds()
            <= check.max_age_seconds
        ):
            raise RuntimeError("服务心跳已过期、来自未来或缺少时区")


class Supervisor:
    """持独占锁运行，不导入任何交易或数据采集业务实现。"""

    def __init__(
        self,
        specs: list[ServiceSpec],
        database: Path,
        runtime: Path,
    ) -> None:
        """绑定清单和运行目录。"""
        self.specs = {spec.service_id: spec for spec in specs}
        if len(self.specs) != len(specs):
            raise ValueError("服务标识重复")
        self.store, self.runtime = OpsStore(database), runtime
        self.rows: dict[str, ServiceRuntimeRow] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.failures: dict[str, list[float]] = {}
        self.on_control: Any = None
        self.stopping, self.control_lock = asyncio.Event(), asyncio.Lock()

    def save(
        self, row: ServiceRuntimeRow, state: str | None = None, error: str | None = None
    ) -> None:
        """只提交进程状态及变化事实。"""
        previous = row.actual_state
        row.actual_state = state or previous
        row.last_error_summary = error
        row.updated_at = now()
        from .query import launch_digest, process_identity

        row.supervisor_pid = os.getpid()
        row.supervisor_instance = process_identity(os.getpid())
        if not row.pid:
            row.process_instance = None
        elif row.process_instance is None:
            row.process_instance = process_identity(row.pid, parent=os.getpid())
        row.launch_digest = launch_digest(self.specs[row.service_id])
        row.probe_interval = str(
            self.specs[row.service_id].healthcheck.interval_seconds
        )
        self.store.write(row)

    async def terminate(self, process: asyncio.subprocess.Process) -> None:
        """先发 TERM，十五秒后强制回收整个子进程组。"""
        try:
            os.killpg(process.pid, signal.SIGTERM)
            await asyncio.wait_for(process.wait(), 15)
        except TimeoutError:
            pass
        except ProcessLookupError:
            return
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()

    async def disarm(self, spec: ServiceSpec, environment: dict[str, str]) -> None:
        """调用配置声明的停单命令，失败禁止启动并保留错误。"""
        if spec.restart_policy.disarm_command:
            process = await asyncio.create_subprocess_exec(
                *spec.restart_policy.disarm_command,
                cwd=spec.cwd,
                env=environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            output, _ = await asyncio.wait_for(process.communicate(), 15)
            if process.returncode:
                raise RuntimeError(
                    "停单核验失败：" + output.decode(errors="replace")[-500:]
                )

    async def pump(self, process: asyncio.subprocess.Process, log: RotatingLog) -> None:
        """持续排空输出，避免管道阻塞；日志写入失败向监督任务传播。"""
        assert process.stdout is not None
        while data := await process.stdout.read(8192):
            log.write(data)

    async def watch(self, spec: ServiceSpec) -> None:
        """按失败预算恢复基础设施或原版账户。其余有状态服务异常时仍立即锁定。"""
        row, policy = self.rows[spec.service_id], spec.restart_policy
        from .configuration import require_paths

        try:
            require_paths(spec)
        except ValueError as exc:
            self.save(
                row,
                "crashed_locked" if spec.tier == "trading_stateful" else "circuit_open",
                str(exc),
            )
            return
        environment = {**os.environ}
        if spec.env_file:
            environment.update(
                {
                    k: v
                    for k, v in dotenv_values(spec.env_file, interpolate=False).items()
                    if v is not None
                }
            )
        history = self.failures.setdefault(spec.service_id, [])
        recovered = row.actual_state in {"circuit_open", "crashed_locked"}
        while row.desired_state == "running":
            process = output = None
            try:
                row.started_at = now()
                row.process_instance = None
                row.last_health_ok_at = None
                row.last_exit_code = None
                await self.disarm(spec, environment)
                self.save(row, "starting")
                process = await asyncio.create_subprocess_exec(
                    *spec.command,
                    cwd=spec.cwd,
                    env=environment,
                    start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                # env 在同一进程内替换为实际命令，身份只在替换完成后冻结。
                if spec.command[0] == "/usr/bin/env":
                    from .query import process_identity

                    executable = Path(f"/proc/{process.pid}/exe")
                    deadline = time.monotonic() + max(
                        1, spec.healthcheck.startup_seconds
                    )
                    while process.returncode is None and (
                        executable.resolve() == Path(spec.command[0]).resolve()
                        or not process_identity(process.pid, parent=os.getpid())
                    ):
                        if time.monotonic() >= deadline:
                            raise TimeoutError("服务启动包装器未执行目标命令")
                        await asyncio.sleep(0.01)
                row.pid = process.pid
                self.save(row, "starting")
                log = RotatingLog(
                    self.runtime / "logs" / f"{spec.service_id}.log",
                    spec.log_rotation["bytes"],
                    spec.log_rotation["files"],
                )
                output = asyncio.create_task(self.pump(process, log))
                started, last_check = time.monotonic(), 0.0
                while process.returncode is None:
                    if output.done():
                        output.result()
                    if (
                        time.monotonic() - last_check
                        >= spec.healthcheck.interval_seconds
                    ):
                        last_check = time.monotonic()
                        cutoff = time.time() - policy.window_seconds
                        history[:] = [stamp for stamp in history if stamp > cutoff]
                        row.restart_count_window = len(history)
                        try:
                            if spec.resumes_account:
                                await asyncio.to_thread(
                                    account_probe, spec, process.pid
                                )
                            else:
                                await asyncio.to_thread(probe, spec)
                        except Exception as exc:
                            if (
                                time.monotonic() - started
                                >= spec.healthcheck.startup_seconds
                            ):
                                if not spec.resumes_account:
                                    raise
                                # 探针等待不能杀死仍在处理托管委托的唯一发送者。
                                self.save(
                                    row,
                                    "starting",
                                    f"账户响应待核实 {type(exc).__name__}",
                                )
                        else:
                            if spec.resumes_account and row.last_health_ok_at is None:
                                row.process_instance = None
                            row.last_health_ok_at = now()
                            if recovered:
                                row.actual_state = "crashed_locked"
                                recovered = False
                            self.save(row, "running")
                    await asyncio.sleep(0.05)
                row.last_exit_code = process.returncode
                if (
                    process.returncode == 0
                    and not spec.observation_release
                    and spec.tier != "infra"
                ) or row.desired_state == "stopped":
                    if spec.tier == "trading_stateful":
                        await self.disarm(spec, environment)
                    if spec.resumes_account:
                        row.desired_state = "stopped"
                    row.pid = None
                    self.save(row, "stopped")
                    return
                raise RuntimeError(f"进程退出，代码 {process.returncode}")
            except asyncio.CancelledError:
                raise
            except Exception as failure:
                row.last_error_summary = str(failure)
            finally:
                if process:
                    await self.terminate(process)
                if output:
                    await asyncio.gather(output, return_exceptions=True)
                row.pid = None
            error = row.last_error_summary
            assert error is not None
            if row.last_exit_code not in {None, 0}:
                detail = last_error_line(
                    self.runtime / "logs" / f"{spec.service_id}.log"
                )
                error = f"进程异常退出（退出码 {row.last_exit_code}）" + (
                    f"：{detail}" if detail else ""
                )
                error = error[:180]
            if spec.tier == "trading_stateful" and not spec.resumes_account:
                try:
                    await self.disarm(spec, environment)
                except Exception as failure:
                    error += f"；{failure}"
                self.save(row, "crashed_locked", error)
                return
            cutoff = time.time() - policy.window_seconds
            history[:] = [stamp for stamp in history if stamp > cutoff]
            history.append(time.time())
            row.restart_count_window = len(history)
            if len(history) >= policy.max_restarts_in_window:
                self.save(row, "circuit_open", error)
                return
            delay = policy.backoff_seconds[
                min(len(history) - 1, len(policy.backoff_seconds) - 1)
            ]
            row.next_restart_at = datetime.fromtimestamp(
                time.time() + delay, UTC
            ).isoformat()
            self.save(row, "backing_off", error)
            await asyncio.sleep(delay)
            row.next_restart_at = None

    async def stop(self, identity: str, shutdown: bool = False) -> None:
        """取消监督任务并等待进程组回收后再提交停止状态。"""
        row = self.rows[identity]
        if not shutdown:
            row.desired_state = "stopped"
        task = self.tasks.pop(identity, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        state = (
            row.actual_state
            if shutdown and row.actual_state in {"circuit_open", "crashed_locked"}
            else "stopped"
        )
        self.save(row, state, row.last_error_summary if shutdown else None)

    def attach(self, spec, prior):
        """从原行接续运行，保留窗口内的失败预算。调用方已持有管家和控制锁。"""
        name = spec.service_id
        row = (
            ServiceRuntimeRow(**prior) if prior else ServiceRuntimeRow(name, spec.tier)
        )
        if row.actual_state in {"circuit_open", "crashed_locked"} or (
            prior and row.desired_state == "stopped"
        ):
            return False
        if row.pid and Path("/proc", str(row.pid)).exists():
            return False
        if row.next_restart_at and datetime.fromisoformat(
            row.next_restart_at
        ) > datetime.now(UTC):
            return False
        if row.restart_count_window:
            stamp = datetime.fromisoformat(row.updated_at).timestamp()
            if time.time() - stamp < spec.restart_policy.window_seconds:
                if (
                    row.restart_count_window
                    >= spec.restart_policy.max_restarts_in_window
                ):
                    return False
                self.failures[name] = [stamp] * row.restart_count_window
        row.pid = row.next_restart_at = None
        row.tier = spec.tier
        row.desired_state = "running"
        self.rows[name] = row
        self.specs[name] = spec
        self.tasks[name] = asyncio.create_task(self.watch(spec))
        return True

    async def recover(self, settings, request):
        """首次接管与补齐共用本入口。逐项复查，不调用会复位故障的 up。"""
        from .recovery import inventory, plan

        async with self.control_lock:
            specs, database, runtime = inventory(settings)
            if (
                database != self.store.path
                or runtime != self.runtime
                or self.stopping.is_set()
            ):
                raise ValueError("管家工作区不符或正在退出")
            choices = await asyncio.to_thread(
                plan,
                settings,
                specs,
                database,
                request["allowed"],
                only=request["only"],
                active={key for key, task in self.tasks.items() if not task.done()},
                disarmed=request["disarmed"],
                apply=True,
            )
            old = {row["service_id"]: row for row in OpsStore.read(database)}
            for spec in specs:
                name = spec.service_id
                item = choices[name]
                if item["state"] == "ready":
                    if self.attach(spec, old.get(name)):
                        item.update(state="pending", reason="已接管，等待探针")
                    else:
                        item.update(
                            state="blocked", reason="原进程、故障锁或重启预算待核实"
                        )
            return choices

    async def run(self, confirm_disarmed: bool = False) -> None:
        """持锁服务至退出信号；历史熔断和有状态锁态跨管家重启保留。"""
        self.runtime.mkdir(parents=True, exist_ok=True)
        with (
            exclusive_lock(self.store.path.with_suffix(".supervisor.lock")),
            exclusive_lock(self.runtime / "ops-supervisor.lock"),
        ):
            old = {row["service_id"]: row for row in OpsStore.read(self.store.path)}
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, self.stopping.set)
            socket = self.runtime / "ops.sock"
            if socket.exists():
                if not socket.is_socket():
                    raise ValueError("控制口路径被占用")
                try:
                    _, writer = await asyncio.open_unix_connection(socket)
                except ConnectionRefusedError:
                    socket.unlink()
                else:
                    writer.close()
                    raise ValueError("已有控制口监听")
            server = await asyncio.start_unix_server(self.on_control, path=socket)
            socket.chmod(0o600)
            try:
                for identity, spec in self.specs.items():
                    row = (
                        ServiceRuntimeRow(**old[identity])
                        if identity in old
                        else ServiceRuntimeRow(identity, spec.tier)
                    )
                    if row.pid and Path("/proc", str(row.pid)).exists():
                        continue
                    if row.actual_state in {"circuit_open", "crashed_locked"} or (
                        identity in old and row.desired_state == "stopped"
                    ):
                        continue
                    if spec.resumes_account and identity in old:
                        from .query import launch_digest

                        if row.launch_digest != launch_digest(spec):
                            row.pid = None
                            self.save(row, "crashed_locked", "恢复清单已变，需显式核对")
                            continue
                    elif spec.tier == "trading_stateful" and not confirm_disarmed:
                        row.pid = None
                        self.save(row, "crashed_locked", "等待人工核对后显式恢复")
                        continue
                    self.attach(spec, old.get(identity))
                await self.stopping.wait()
            finally:
                server.close()
                await server.wait_closed()
                for identity in reversed(self.rows):
                    await self.stop(identity, shutdown=True)
                socket.unlink(missing_ok=True)
