"""由现有维护进程串行准备部署复盘，重活在子进程执行，交易与健康轮询不等待。"""

import os
import subprocess
import sys
import time
from datetime import UTC, datetime

from qrs.deployment.definition.deployment_registry import Deployments
from qrs.deployment.observation.observation_contracts import read_generation
from qrs.deployment.observation.review_index import (
    context_identity,
    index_directory,
    index_identity,
    read_review_index,
    review_identity,
)
from qrs.io import file_identity, read_json
from qrs.storage.atomic import atomic_json


class ReviewSchedule:
    """观察最新已提交代，明确记录一次准备成功或失败，不创建额外常驻服务。"""

    def __init__(self, settings):
        """只持有本维护进程创建的子任务及已尝试输入身份。"""
        self.settings = settings
        self.child = None
        self.log = None
        self.attempted = {}
        self.next_poll = 0.0
        self.current = None
        self.published = None
        self.started = 0.0
        self.invalid = {}

    def tick(self):
        """轻量轮询并按部署轮换；输入未变的失败保持可见，等待修复或显式重建。"""
        if self.child is not None:
            if time.monotonic() - self.started > 900:
                self.child.kill()
                self.child.wait()
            code = self.child.poll()
            if code is None:
                return True
            self.log.close()
            deployment_id, identity, revision = self.current
            error = None
            if code == 0:
                try:
                    read_review_index(self.settings, deployment_id, self.published)
                except (OSError, ValueError, KeyError, TypeError) as failure:
                    code, error = 1, str(failure)
            atomic_json(
                index_directory(self.settings, deployment_id) / "attempt.json",
                dict(
                    index_sha256=identity,
                    revision=revision,
                    state="ready" if code == 0 else "failed",
                    returncode=code,
                    error=error,
                    updated_at=datetime.now(UTC).isoformat(),
                ),
            )
            if code == 0:
                self.attempted.pop(deployment_id, None)
            self.child = self.log = None
        if time.monotonic() < self.next_poll:
            return False
        self.next_poll = time.monotonic() + 5
        identities = Deployments(self.settings).identities()
        if self.current and self.current[0] in identities:
            position = identities.index(self.current[0]) + 1
            identities = identities[position:] + identities[:position]
        for key in identities:
            path = self.settings.storage_root / "deployment_views" / key / "latest.json"
            if not path.exists() or self.invalid.get(key) == file_identity(path):
                continue
            try:
                published = read_generation(path.parent, wait=False)
            except BlockingIOError:
                continue
            except (OSError, ValueError, KeyError, TypeError) as failure:
                self.invalid[key] = file_identity(path)
                atomic_json(
                    index_directory(self.settings, key) / "attempt.json",
                    dict(
                        state="failed",
                        error=str(failure),
                        updated_at=datetime.now(UTC).isoformat(),
                    ),
                )
                continue
            root = index_directory(self.settings, key)
            ready_path = root / "latest.json"
            try:
                identity = index_identity(self.settings, key, published)
                ready = read_json(ready_path) if ready_path.exists() else None
                if ready is not None and (
                    not isinstance(ready, dict)
                    or type(ready.get("revision")) is not int
                ):
                    raise ValueError("市场复盘版本指针无效")
            except (OSError, ValueError, KeyError, TypeError) as failure:
                atomic_json(
                    root / "attempt.json",
                    dict(
                        state="failed",
                        error=str(failure),
                        updated_at=datetime.now(UTC).isoformat(),
                    ),
                )
                continue
            if (
                ready is not None
                and ready["revision"] == published["revision"]
                and ready.get("observation_sha256") == review_identity(published)
                and (root / "generations" / (identity + ".json")).is_file()
                and ready.get("context_sha256") == context_identity(self.settings, key)
            ) or self.attempted.get(key) == identity:
                continue
            root.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                root / "build.log", os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600
            )
            self.log = os.fdopen(descriptor, "ab")
            environment = dict(
                os.environ,
                QRS_RUNTIME_ROOT=str(self.settings.runtime_root),
                QRS_STORAGE_ROOT=str(self.settings.storage_root),
            )
            if self.settings.workspace_root is not None:
                environment["QRS_WORKSPACE"] = str(self.settings.workspace_root)
            else:
                environment.pop("QRS_WORKSPACE", None)
                environment.pop("QRS_PROJECT_ROOT", None)
            try:
                self.child = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "qrs.cli.app",
                        "deployment",
                        "build-review-index",
                        key,
                        "--revision",
                        str(published["revision"]),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=self.log,
                    stderr=self.log,
                    env=environment,
                    start_new_session=True,
                )
            except OSError:
                self.log.close()
                self.log = None
                raise
            self.attempted[key] = identity
            self.current = key, identity, published["revision"]
            self.published = published
            self.started = time.monotonic()
            atomic_json(
                root / "attempt.json",
                dict(
                    index_sha256=identity,
                    revision=published["revision"],
                    state="preparing",
                    worker_pid=self.child.pid,
                    updated_at=datetime.now(UTC).isoformat(),
                ),
            )
            return True
        return False

    def close(self):
        """只结束本维护进程尚未完成的索引任务，已有复盘工件保持原样。"""
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        if self.log is not None:
            self.log.close()
