"""把账户报表作为现有数据维护进程的独立下载子任务，不阻塞行情调度心跳。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from typing import Any

from qrs.config import Settings
from qrs.data.pipelines.scheduler import download_launcher
from qrs.deployment.definition.deployment_registry import Deployments
from qrs.io import read_json
from qrs.storage.atomic import atomic_json

from .statement_sync import record_failure, sync_path, sync_request


class StatementSchedule:
    """串行调度全部已接入账户，下载由持账户锁的独立子进程完成。"""

    def __init__(self, settings: Settings) -> None:
        """保存本进程拥有的子任务，不连接券商或改变全局网络环境。"""
        self.settings = settings
        self.child: subprocess.Popen | None = None
        self.deployment_id: str | None = None
        self.started = 0.0
        self.next_poll = 0.0
        self.root = settings.storage_root / "trading_statements"

    def _heartbeat(self, state: str, error: str | None = None) -> None:
        """记录父调度存活和当前只读子任务，供统一状态查询直接读取。"""
        atomic_json(
            self.root / "maintenance.json",
            dict(
                pid=os.getpid(),
                updated_at=datetime.now(UTC).isoformat(),
                state=state,
                deployment_id=self.deployment_id,
                worker_pid=self.child.pid if self.child else None,
                error=error,
            ),
        )

    def tick(self) -> bool:
        """轮询只做轻量检查；每个账户下载最多运行150秒，失败保持可见。"""
        now = datetime.now(UTC)
        registry = Deployments(self.settings)
        if self.child is not None:
            timed_out = time.monotonic() - self.started > 150
            if timed_out:
                self._terminate()
            code = self.child.poll()
            if code is None:
                if time.monotonic() >= self.next_poll:
                    self._heartbeat("fetching")
                    self.next_poll = time.monotonic() + 30
                return True
            assert self.deployment_id is not None
            instance = registry.get(self.deployment_id)
            path = sync_path(self.settings, instance)
            state = read_json(path) if path.exists() else {}
            if (
                timed_out
                or code
                and state.get("status") not in {"blocked", "retry_wait"}
                or state.get("status") == "running"
            ):
                record_failure(
                    self.settings,
                    instance,
                    state,
                    TimeoutError("账户报表下载子任务超时")
                    if timed_out
                    else RuntimeError("账户报表下载子任务异常退出，详见私有日志"),
                    now,
                )
            self.child, self.deployment_id = None, None
            self.next_poll = 0.0
        if time.monotonic() < self.next_poll:
            return False
        self.next_poll = time.monotonic() + 30
        self._heartbeat("waiting")
        for instance in registry.all():
            try:
                request = sync_request(self.settings, instance, now)
                if request is None:
                    continue
                environment = dict(
                    os.environ,
                    QRS_STORAGE_ROOT=str(self.settings.storage_root),
                    PYTHONPATH=str(self.settings.backend_root / "src"),
                )
                # 专属 Flex 授权由子进程的有界会话读取，不继承其他数据源的网络例外。
                environment.pop("QRS_DATA_APPROVED_PROXY_AUTH", None)
                log_path = sync_path(self.settings, instance).parent / "sync-worker.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("ab") as log:
                    self.child = subprocess.Popen(
                        [
                            *download_launcher(),
                            sys.executable,
                            "-m",
                            "qrs.deployment.observation.statement_sync",
                            instance.deployment_id,
                        ],
                        cwd=self.settings.backend_root.parent,
                        env=environment,
                        stdout=log,
                        stderr=log,
                        start_new_session=True,
                    )
                self.deployment_id, self.started = (
                    instance.deployment_id,
                    time.monotonic(),
                )
                self._heartbeat("fetching")
                return True
            except (OSError, ValueError, RuntimeError) as error:
                path = sync_path(self.settings, instance)
                state = read_json(path) if path.exists() else {}
                record_failure(self.settings, instance, state, error, now)
        return False

    def _terminate(self) -> None:
        """只回收本调度器拥有的下载子进程组，不触碰策略或网关。"""
        if self.child is None or self.child.poll() is not None:
            return
        os.killpg(self.child.pid, signal.SIGTERM)
        try:
            self.child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(self.child.pid, signal.SIGKILL)
            self.child.wait()

    def close(self) -> None:
        """主维护进程停机时结束本子任务，留下可重试的实际中断状态。"""
        if self.child is not None and self.child.poll() is None:
            self._terminate()
            assert self.deployment_id is not None
            instance = Deployments(self.settings).get(self.deployment_id)
            path = sync_path(self.settings, instance)
            state: dict[str, Any] = read_json(path) if path.exists() else {}
            record_failure(
                self.settings,
                instance,
                state,
                TimeoutError("数据维护进程停机，报表下载已中断"),
                datetime.now(UTC),
            )
        self._heartbeat("stopped")
