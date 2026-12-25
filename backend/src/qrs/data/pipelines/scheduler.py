"""以单一调度器维护全部已启用数据流水线，采集子进程故障与调度心跳分别提交。

每次执行通过当前解释器启动独立子进程，主进程继续使用原网络环境和通知入口。
失败按已冻结的退避表重试，审计或配置错误保留失败并等待人工处理。
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feeds import pipeline_feed_id
from qrs.data.assets.market_watch import WatchMarket
from qrs.data.pipelines.benchmark_maintenance import target_date
from qrs.data.pipelines.market_watch import previous_session
from qrs.storage.locking import exclusive_lock

from .ops_store import DataOpsStore, timestamp
from .pipeline_catalog import ensure_pipelines, validate_source


def pipeline_target(
    settings: Settings, pipeline_id: str, *, now: datetime | None = None
) -> str:
    """目标日期沿用市场现有日历，核心基准覆盖前一完整自然日。"""
    if pipeline_id not in {"benchmark", "cn", "us", "commodities"}:
        from qrs.data.assets.feeds import get_feed

        from .feed_schedule import schedule_window
        from .pipeline_catalog import feed_pipeline_config

        definition = get_feed(pipeline_id, settings)
        rule = feed_pipeline_config(settings)[pipeline_id]["schedule"]
        target = schedule_window(rule, definition.scheduling_timezone, now)[
            "target_date"
        ]
        if target is None:
            raise ValueError("手工任务需要显式目标日期配置")
        return target
    if pipeline_id == "benchmark":
        return target_date().isoformat()
    return previous_session(market=WatchMarket(pipeline_id), settings=settings)


def retry_at(
    count: int,
    timezone: str = "America/New_York",
    now: datetime | None = None,
    *,
    schedule_rule: str = "daily_post_close:XNYS:60",
) -> str | None:
    """依次退避十五、三十、六十、一百二十、二百四十分钟，再等本市场下一窗口。"""
    now = now or datetime.now(UTC)
    if count < 1 or now.tzinfo is None:
        raise ValueError("重试次数须为正整数，当前时刻须含时区")
    if count <= 5:
        return (now + timedelta(minutes=(15, 30, 60, 120, 240)[count - 1])).isoformat()
    from .feed_schedule import schedule_window

    return schedule_window(schedule_rule, timezone, now)["next_run_at"]


def download_launcher() -> list[str]:
    """仅显式配置外部包装器；默认由供应商会话约束网络传输。"""
    configured = os.environ.get("QRS_DOWNLOAD_LAUNCHER")
    if not configured:
        return []
    path = Path(configured).expanduser().resolve(strict=True)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("QRS_DOWNLOAD_LAUNCHER 必须是可执行文件")
    return [str(path)]


def start_run(
    store: DataOpsStore,
    pipeline: dict[str, Any],
    *,
    trigger: str = "scheduled",
    full_rebuild: bool = False,
    target_date: str | None = None,
    planned_at: str | None = None,
    waiting_since: str | None = None,
    download_authorization: Path | None = None,
) -> tuple[str, subprocess.Popen]:
    """先登记运行，再启动独立直连子进程；输出归本次证据目录。"""
    validate_source(pipeline["pipeline_id"], pipeline["source_id"], store.settings)
    from qrs.data.assets.access import check_feed_access

    check_feed_access(
        store.settings,
        pipeline_feed_id(
            pipeline["pipeline_id"], pipeline["source_id"], store.settings
        ),
        "acquire",
    )
    if download_authorization is not None and trigger != "manual":
        raise ValueError("下载网络例外只允许明确授权的单次手工恢复")
    if download_authorization is not None:
        download_authorization = download_authorization.resolve(strict=True)
    run_id = (
        "data-"
        + datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        + "-"
        + uuid.uuid4().hex[:10]
    )
    target = target_date or pipeline_target(store.settings, pipeline["pipeline_id"])
    if download_authorization is None and pipeline["kind"] in {
        "market_watch",
        "benchmark",
    }:
        approved = (
            store.settings.runtime_root / "market-watch-download-authorization.json"
        )
        if approved.is_file():
            download_authorization = approved.resolve(strict=True)
    versions = parent_versions(store.settings, pipeline, target)
    store.record_run_start(
        run_id,
        pipeline["dataset_key"],
        pipeline_id=pipeline["pipeline_id"],
        source_id=pipeline["source_id"],
        trigger=trigger,
        target_date=target,
        metadata={
            "pipeline": pipeline,
            "planned_at": planned_at,
            "parent_versions": versions,
            "waiting_since": waiting_since,
            "full_rebuild": full_rebuild,
            "download_authorization": str(download_authorization)
            if download_authorization is not None
            else None,
        },
    )
    directory = store.settings.storage_root / "data_ops" / "runs" / run_id
    directory.mkdir(parents=True)
    environment = {
        **os.environ,
        "QRS_STORAGE_ROOT": str(store.settings.storage_root),
        "QRS_RUNTIME_ROOT": str(store.settings.runtime_root),
        "PYTHONPATH": str(store.settings.backend_root / "src"),
    }
    if store.settings.workspace_root is not None:
        environment["QRS_WORKSPACE"] = str(store.settings.workspace_root)
    else:
        environment.pop("QRS_WORKSPACE", None)
        environment.pop("QRS_PROJECT_ROOT", None)
    environment.pop("QRS_DATA_APPROVED_PROXY_AUTH", None)
    if download_authorization is not None:
        environment["QRS_DATA_APPROVED_PROXY_AUTH"] = str(download_authorization)
    try:
        command = [
            *download_launcher(),
            sys.executable,
            "-m",
            "qrs.data.pipelines.pipeline_worker",
            run_id,
        ]
        with (directory / "worker.log").open("ab") as log:
            process = subprocess.Popen(
                command,
                env=environment,
                stdout=log,
                stderr=log,
                cwd=store.settings.backend_root.parent,
                start_new_session=True,
            )
    except Exception as error:
        store.record_run_failure(
            run_id,
            "INTERNAL_ERROR",
            f"采集子进程启动失败：{type(error).__name__}",
            evidence_path=str(
                (directory / "worker.log").relative_to(store.settings.storage_root)
            ),
            next_retry_at=None,
        )
        raise
    with store.connect() as connection:
        connection.execute(
            "UPDATE data_runs SET metadata_json=json_set(metadata_json, "
            "'$.worker_pid', ?, "
            "'$.worker_host', ?) WHERE run_id=?",
            (process.pid, socket.gethostname(), run_id),
        )
    return run_id, process


def finish_crashed_worker(store: DataOpsStore, run_id: str, exit_code: int) -> None:
    """异常退出而未提交结果的子进程明确记失败，不能永久显示运行中。"""
    if store.run(run_id)["state"] == "running":
        from qrs.io import write_json

        root = store.settings.storage_root / "data_ops/runs" / run_id
        evidence = root / "worker.log"
        if not evidence.is_file():
            evidence = root / "interrupted.json"
            write_json(
                evidence,
                {
                    "run_id": run_id,
                    "exit_code": exit_code,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "reason": "宿主进程与获取锁均已结束，原运行未提交结束记录",
                },
            )
        store.record_run_failure(
            run_id,
            "INTERNAL_ERROR",
            f"采集子进程退出，返回码 {exit_code}",
            evidence_path=str(evidence.relative_to(store.settings.storage_root)),
            next_retry_at=None,
        )


def run_pipeline(
    settings: Settings,
    pipeline_id: str,
    source_id: str | None = None,
    *,
    target_date: str | None = None,
    full_rebuild: bool = False,
    download_authorization: Path | None = None,
) -> dict[str, Any]:
    """显式执行一次流水线，来源变更在执行前校验并持久登记。"""
    store = DataOpsStore(settings)
    ensure_pipelines(store)
    pipelines = {item["pipeline_id"]: item for item in store.pipelines()}
    if pipeline_id not in pipelines:
        raise ValueError("未登记的数据流水线")
    pipeline = pipelines[pipeline_id]
    previous_source = pipeline["source_id"]
    if source_id is not None:
        validate_source(pipeline_id, source_id, settings)
        pipeline["source_id"] = source_id
    run_id, process = start_run(
        store,
        pipeline,
        trigger="manual",
        target_date=target_date,
        full_rebuild=full_rebuild,
        download_authorization=download_authorization,
    )
    code = process.wait()
    finish_crashed_worker(store, run_id, code)
    if (
        source_id is not None
        and code == 0
        and store.run(run_id)["state"] == "succeeded"
    ):
        store.configure(pipeline, expected_source_id=previous_source)
    return {**store.run(run_id), "worker_exit_code": code}


def scheduler_alive(row, now):
    """调度登记同时要求近期心跳和仍存活的本机进程。"""
    from qrs.ops.query import process_identity

    return bool(
        row
        and row["status"] == "running"
        and 0 < row["pid"]
        and 0
        <= (now - datetime.fromisoformat(row["heartbeat_at"])).total_seconds()
        < 90
        and "process_instance" in row.keys()
        and row["process_instance"]
        and row["process_instance"] == process_identity(row["pid"])
    )


def _process_alive(
    pid: int, *, token: str | None = None, start_ticks: str | None = None
) -> bool:
    """核对宿主进程身份；权限不足时保留运行状态，防止误收口。"""
    try:
        os.kill(pid, 0)
        root = Path(f"/proc/{pid}")
        if token is not None and root.exists():
            command = (root / "cmdline").read_bytes()
            return token.encode() in command and b"pipeline_worker" in command
        if start_ticks is not None and root.exists():
            return (root / "stat").read_text().split()[21] == start_ticks
        return True
    except (ProcessLookupError, FileNotFoundError):
        return False
    except PermissionError:
        return True


def _anonymous_run_active(store: DataOpsStore, row, metadata: dict) -> bool:
    """旧匿名记录通过真实进程或同数据集获取锁核验，避免中断仍在获取的任务。"""
    source, dataset = row["dataset_key"].split(":", 1)
    locks = list(
        (
            store.settings.data_sources_root
            / source
            / "datasets"
            / dataset
            / ".staging"
        ).glob("*.lock")
    )
    if metadata.get("feed_id"):
        locks.append(
            store.settings.storage_root
            / "data_feeds"
            / metadata["feed_id"]
            / "merge.lock"
        )
    if row["pipeline_id"]:
        locks.append(
            store.settings.storage_root / "data_ops" / f"{row['pipeline_id']}.lock"
        )
    for lock in locks:
        if not lock.exists():
            continue
        with lock.open("r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if row["run_id"].encode() in path.read_bytes():
                return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return False


def recover_abandoned_runs(store: DataOpsStore) -> None:
    """收口已消失的工作进程；匿名记录满两小时后核验持有者与锁再收口。"""
    with store.connect(readonly=True) as connection:
        rows = connection.execute(
            "SELECT run_id,pipeline_id,dataset_key,started_at,metadata_json "
            "FROM data_runs "
            "WHERE state='running'"
        ).fetchall()
    for row in rows:
        metadata = json.loads(row["metadata_json"])
        if metadata.get("worker_host") not in {None, socket.gethostname()}:
            continue
        pid = metadata.get("worker_pid")
        if pid:
            if _process_alive(pid, token=row["run_id"]):
                continue
        else:
            if (
                datetime.now(UTC) - datetime.fromisoformat(row["started_at"])
            ).total_seconds() < 7200:
                continue
            if metadata.get("owner_host") not in {None, socket.gethostname()}:
                continue
            if row["pipeline_id"] is None and metadata.get("owner_pid"):
                if _process_alive(
                    metadata["owner_pid"], start_ticks=metadata.get("owner_start_ticks")
                ):
                    continue
            elif _anonymous_run_active(store, row, metadata):
                continue
        finish_crashed_worker(store, row["run_id"], -1)


def maintain_all(
    settings: Settings,
    *,
    once: bool = False,
    poll_seconds: float = 2,
    maintenance_tick: Callable[[], bool] | None = None,
) -> None:
    """维护一个独立心跳，四条流水线并行执行，单条错误不会退出主循环。"""
    store = DataOpsStore(settings)
    ensure_pipelines(store)
    started = timestamp()
    stopping = False
    active: dict[str, tuple[str, subprocess.Popen]] = {}

    def stop(signum: int, frame: Any) -> None:
        """系统停止只改变调度意图，子进程由收尾路径明确终止。"""
        nonlocal stopping
        stopping = True

    previous = {
        kind: signal.signal(kind, stop) for kind in (signal.SIGINT, signal.SIGTERM)
    }
    with exclusive_lock(settings.storage_root / "data_ops" / "scheduler.lock"):
        next_heartbeat = 0.0
        try:
            # 重启时旧子进程的运行结果保留，未完成状态等待显式核对，避免并发重复执行。
            while not stopping:
                maintenance_active = maintenance_tick() if maintenance_tick else False
                if time.monotonic() >= next_heartbeat:
                    ensure_pipelines(store)
                    recover_abandoned_runs(store)
                    store.heartbeat(os.getpid(), started)
                    next_heartbeat = time.monotonic() + 30
                for pipeline_id, (run_id, process) in list(active.items()):
                    code = process.poll()
                    if code is not None:
                        finish_crashed_worker(store, run_id, code)
                        del active[pipeline_id]
                from qrs.data.assets.feeds import get_feed, pipeline_feed_id

                from .feed_schedule import schedule_window

                for pipeline in store.pipelines():
                    pipeline_id = pipeline["pipeline_id"]
                    if not pipeline["enabled"] or pipeline_id in active:
                        continue
                    decision = store.source_decision(
                        pipeline_feed_id(pipeline_id, pipeline["source_id"], settings)
                    )
                    if decision and decision["state"] in {"suspended", "retired"}:
                        continue
                    definition = get_feed(
                        pipeline_feed_id(pipeline_id, pipeline["source_id"], settings),
                        settings,
                    )
                    window = schedule_window(
                        pipeline["schedule_rule"], definition.scheduling_timezone
                    )
                    if window["due_at"] is None:
                        continue
                    latest = store.latest(pipeline_id, pipeline["source_id"])
                    target = window["target_date"]
                    if latest and latest["target_date"] == target:
                        if latest["state"] in {"running", "succeeded"}:
                            continue
                        if latest["next_retry_at"] is None or datetime.fromisoformat(
                            latest["next_retry_at"]
                        ) > datetime.now(UTC):
                            continue
                    with store.connect(readonly=True) as db:
                        waiting = db.execute(
                            "SELECT waiting_since FROM data_dependency_waits "
                            "WHERE pipeline_id=? AND target_date=?",
                            (pipeline_id, target),
                        ).fetchone()
                    try:
                        if not dependencies_ready(store, pipeline, target):
                            continue
                    except ValueError as exc:
                        import logging

                        logging.getLogger(__name__).error(
                            "数据依赖无效 %s %s", pipeline_id, exc
                        )
                        continue
                    try:
                        active[pipeline_id] = start_run(
                            store,
                            pipeline,
                            target_date=target,
                            planned_at=window["due_at"],
                            waiting_since=waiting[0] if waiting else None,
                        )
                    except Exception:
                        # 具体启动错误已入账，其余流水线继续获得执行机会。
                        continue
                if once and not active and not maintenance_active:
                    break
                time.sleep(poll_seconds)
        finally:
            for run_id, process in active.values():
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                finish_crashed_worker(store, run_id, process.returncode)
            store.heartbeat(os.getpid(), started, stopped=True)
            for kind, handler in previous.items():
                signal.signal(kind, handler)


def validate_dependency_graph(
    definitions=None, *, settings=None, root=None
) -> dict[str, tuple[str, ...]]:
    """检查完整目录中的引用和环；调度依赖独立于不可变行情合同。"""
    from qrs.data.assets.feeds import DEFINITIONS, workspace_feeds

    from .pipeline_catalog import feed_pipeline_config

    if definitions is None:
        definitions = workspace_feeds(settings) if settings else DEFINITIONS
    config = feed_pipeline_config(settings) if settings else {}
    nodes = {
        item.feed_id: tuple(
            dict.fromkeys(
                (
                    *item.depends_on,
                    *config.get(item.feed_id, {}).get("dependencies", ()),
                )
            )
        )
        for item in definitions
    }
    visited, active = set(), set()

    def visit(node):
        """深度优先遍历，发现环或未知上游立即拒绝启动。"""
        if node in active:
            raise ValueError(f"数据依赖存在环: {node}")
        if node in visited:
            return
        if node not in nodes:
            raise ValueError(f"未登记数据依赖: {node}")
        active.add(node)
        for parent in nodes[node]:
            visit(parent)
        active.remove(node)
        visited.add(node)

    for node in nodes if root is None else (root,):
        visit(node)
    return nodes


def dependencies_ready(
    store: DataOpsStore,
    pipeline: dict,
    target: str,
    *,
    now: datetime | None = None,
    wait_minutes: int = 120,
) -> bool:
    """上游覆盖同一目标才放行；等待入独立状态表，超过期限才产生真实失败。"""
    from qrs.data.assets.feed_references import target_feed
    from qrs.data.assets.feeds import pipeline_feed_id
    from qrs.data.assets.index import DataIndex

    name = pipeline_feed_id(
        pipeline["pipeline_id"], pipeline["source_id"], store.settings
    )
    graph = validate_dependency_graph(settings=store.settings, root=name)
    parents = graph[name]
    if not parents:
        return True
    clock = now or datetime.now(UTC)
    store.settings.ensure_directories()
    registry = DataIndex(store.settings)
    missing = []
    for parent in parents:
        try:
            target_feed(registry, parent, target)
        except (ValueError, FileNotFoundError):
            missing.append(parent)
    with store.connect() as db:
        if not missing:
            db.execute(
                "DELETE FROM data_dependency_waits WHERE pipeline_id=?",
                (pipeline["pipeline_id"],),
            )
            return True
        previous = db.execute(
            "SELECT * FROM data_dependency_waits WHERE pipeline_id=?",
            (pipeline["pipeline_id"],),
        ).fetchone()
        since = (
            datetime.fromisoformat(previous["waiting_since"])
            if previous and previous["target_date"] == target
            else clock
        )
        deadline = since + timedelta(minutes=wait_minutes)
        expired = clock >= deadline
        state = "failed" if expired else "waiting_dependency"
        db.execute(
            "INSERT OR REPLACE INTO data_dependency_waits VALUES (?,?,?,?,?,?)",
            (
                pipeline["pipeline_id"],
                target,
                state,
                since.isoformat(),
                deadline.isoformat(),
                json.dumps(missing),
            ),
        )
    if expired and not (
        previous and previous["target_date"] == target and previous["state"] == "failed"
    ):
        from qrs.io import write_json

        run_id = "dependency-" + uuid.uuid4().hex
        evidence = (
            store.settings.storage_root / "data_ops/runs" / run_id / "failure.json"
        )
        summary = "上游未在依赖等待期限内覆盖目标日期: " + ",".join(missing)
        write_json(
            evidence,
            {
                "code": "FEED_DEPENDENCY_NOT_READY",
                "target": target,
                "missing": missing,
                "deadline_at": deadline.isoformat(),
            },
        )
        store.record_run_start(
            run_id,
            pipeline["dataset_key"],
            pipeline_id=pipeline["pipeline_id"],
            source_id=pipeline["source_id"],
            trigger="scheduled",
            target_date=target,
        )
        store.record_run_failure(
            run_id,
            "FEED_DEPENDENCY_NOT_READY",
            summary,
            evidence_path=str(evidence.relative_to(store.settings.storage_root)),
            next_retry_at=clock.isoformat(),
        )
    return False


def parent_versions(settings, pipeline, target, additional=()):
    """启动前固定本次实际依赖的源版本，供子进程在消费前和完成后复核。"""
    from qrs.data.assets.feed_references import target_feed
    from qrs.data.assets.feeds import pipeline_feed_id
    from qrs.data.assets.index import DataIndex

    name = pipeline_feed_id(
        pipeline["pipeline_id"], pipeline.get("source_id"), settings
    )
    parents = validate_dependency_graph(settings=settings, root=name)[name]
    try:
        return {
            f: target_feed(DataIndex(settings), f, target)["revision"]
            for f in dict.fromkeys((*parents, *additional))
        }
    except (ValueError, FileNotFoundError) as exc:
        raise ValueError(f"FEED_DEPENDENCY_NOT_READY：{exc}") from exc
