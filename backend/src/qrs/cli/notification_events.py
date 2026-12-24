"""登记新通知内核的发射、索引查询和人工确认命令；物理发送须显式选择。"""

import json
import logging
import os
import signal
import time
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

import typer

from qrs.config import get_settings
from qrs.io import file_identity
from qrs.notifications import build_worker, emit_notification
from qrs.notifications.contracts import (
    NotificationEvent,
    NotificationPayload,
)
from qrs.notifications.query.notifications import NotificationQuery
from qrs.notifications.settings import load_settings
from qrs.notifications.store import NotificationStore
from qrs.storage.atomic import atomic_json
from qrs.storage.locking import exclusive_lock


def register_commands(app: typer.Typer) -> None:
    """提供与历史服务并存的独立命令，默认测试只入库不发送。"""

    @app.command("emit-test")
    def emit_test(
        event_file: Path | None = None,
        send: bool = False,
        config_directory: Path | None = None,
    ) -> None:
        """创建明确标识的测试事件，--send才在本轮实际投递。"""
        settings = get_settings()
        event = (
            NotificationEvent.model_validate_json(event_file.read_text())
            if event_file
            else NotificationEvent(
                event_id="test-" + uuid4().hex,
                deployment_id=None,
                environment="platform",
                category="custom",
                severity="info",
                title="通知管道验收演练",
                dedupe_key="test-" + uuid4().hex,
                created_at=datetime.now(UTC),
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                payload=NotificationPayload(
                    summary="隔离通知测试，不产生订单或交易控制动作。",
                    metadata={"test": True},
                ),
            )
        )
        lock = (
            exclusive_lock(settings.runtime_root / "services/notification-worker.lock")
            if send
            else nullcontext()
        )
        with lock:
            if send:
                page = NotificationQuery(settings).page(
                    source="current", health_only=True
                )
                if page["counts"].get("pending") or page["counts"].get("sending"):
                    raise typer.BadParameter(
                        "已有待发通知，请由常驻发送器处理；测试可使用隔离存储"
                    )
            identities = emit_notification(
                event, settings=settings, config_directory=config_directory
            )
            result = build_worker(settings, config_directory).tick() if send else []
        typer.echo(
            json.dumps(
                {
                    "event_id": event.event_id,
                    "deliveries": identities,
                    "physical_send_requested": send,
                    "results": result,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if send:
            with closing(
                NotificationStore(settings.storage_root / "notifications.db").connect(
                    readonly=True
                )
            ) as connection:
                states = [
                    connection.execute(
                        "SELECT state FROM deliveries WHERE delivery_id=?", (identity,)
                    ).fetchone()[0]
                    for identity in identities
                ]
            if not states or any(state != "sent" for state in states):
                raise typer.Exit(1)

    @app.command("serve")
    def serve(config_directory: Path | None = None, once: bool = False) -> None:
        """单进程发送已冻结事件，心跳与业务探测分别发布。"""
        settings = get_settings()
        root = settings.runtime_root / "services"
        stopping = Event()

        def request_stop(signum, frame) -> None:
            """维护停机等待当前请求结束，不中断已经开始的物理发送。"""
            stopping.set()

        with exclusive_lock(root / "notification-worker.lock"):
            from qrs.ops.query import process_identity

            identity_at_start = process_identity(os.getpid())
            previous_handlers = {
                number: signal.signal(number, request_stop)
                for number in (signal.SIGINT, signal.SIGTERM)
            }
            try:
                directory = config_directory or settings.config_root / "notifications"
                worker = None
                config_identity = None
                while not stopping.is_set():
                    identity = tuple(
                        file_identity(directory / name)
                        if (directory / name).is_file()
                        else None
                        for name in ("settings.yaml", "channels.yaml", "routes.yaml")
                    )
                    if identity != config_identity:
                        worker = build_worker(settings, config_directory)
                        from qrs.deployment.observation.observation_duty import (
                            still_expected,
                        )

                        worker.still_expected = lambda event: still_expected(
                            settings, event
                        )
                        config_identity = identity
                    enabled = load_settings(directory).enabled
                    if not enabled:
                        worker.store.suppress_pending(
                            "workspace_notifications_disabled"
                        )
                    cycle_started = time.monotonic()
                    results = worker.tick()
                    tick_seconds = time.monotonic() - cycle_started
                    heartbeat_started = time.monotonic()
                    atomic_json(
                        root / "notification-worker.json",
                        {
                            "state": "disabled"
                            if not enabled
                            else "degraded"
                            if worker.configuration_errors
                            else "healthy",
                            "configuration_errors": worker.configuration_errors,
                            "updated_at": datetime.now(UTC).isoformat(),
                            "pid": os.getpid(),
                            "process_instance": identity_at_start,
                            "results": results,
                            "tick_seconds": round(tick_seconds, 3),
                        },
                    )
                    heartbeat_seconds = time.monotonic() - heartbeat_started
                    if tick_seconds > 5 or heartbeat_seconds > 5:
                        logging.getLogger(__name__).warning(
                            "通知循环耗时：处理 %.3f 秒，心跳写入 %.3f 秒，时刻 %s",
                            tick_seconds,
                            heartbeat_seconds,
                            datetime.now(UTC).isoformat(),
                        )
                    if once:
                        return
                    stopping.wait(0.25)
                atomic_json(
                    root / "notification-worker.json",
                    {
                        "state": "stopped",
                        "updated_at": datetime.now(UTC).isoformat(),
                        "pid": os.getpid(),
                    },
                )
            except KeyboardInterrupt:
                atomic_json(
                    root / "notification-worker.json",
                    {
                        "state": "stopped",
                        "updated_at": datetime.now(UTC).isoformat(),
                        "pid": os.getpid(),
                    },
                )
            except BaseException as exc:
                atomic_json(
                    root / "notification-worker.json",
                    {
                        "state": "failed",
                        "updated_at": datetime.now(UTC).isoformat(),
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                        "pid": os.getpid(),
                    },
                )
                raise
            finally:
                for number, handler in previous_handlers.items():
                    signal.signal(number, handler)

    @app.command("produce")
    def produce() -> None:
        """巡查全部登记部署并补偿持久通知来源，只入箱、不连接外部渠道。"""
        from qrs.deployment.observation.notification_events import (
            DeploymentEventProducer,
        )

        settings = get_settings()
        with exclusive_lock(settings.storage_root / "health_probes/service.lock"):
            result = DeploymentEventProducer(settings).tick_all()
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        if result["state"] != "healthy":
            raise typer.Exit(1)

    @app.command("health-probe")
    def health_probe(once: bool = False) -> None:
        """独立巡检全部登记部署，新部署无需通知范围配置。"""
        from qrs.deployment.observation.health_probe import HealthProbe

        settings = get_settings()
        with exclusive_lock(settings.storage_root / "health_probes/service.lock"):
            while True:
                result = HealthProbe(settings).tick_all()
                if once:
                    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
                    if result["state"] != "healthy":
                        raise typer.Exit(1)
                    return
                time.sleep(10)

    @app.command("migrate-store")
    def migrate_store(backup: Path) -> None:
        """备份并升级发件箱索引，保留全部历史传输和人工核对事实。"""
        from qrs.notifications.migration import migrate_store as migrate

        settings = get_settings()
        with exclusive_lock(
            settings.runtime_root / "services/notification-worker.lock"
        ):
            typer.echo(
                json.dumps(
                    migrate(settings.storage_root / "notifications.db", backup),
                    ensure_ascii=False,
                    indent=2,
                )
            )

    @app.command("migrate-sources")
    def migrate_sources(backup: Path) -> None:
        """在维护进程停止后归档旧状态并建立显式启用边界。"""
        from qrs.deployment.observation.notification_migration import (
            migrate_sources as migrate,
        )

        settings = get_settings()
        with exclusive_lock(settings.storage_root / "health_probes/service.lock"):
            typer.echo(
                json.dumps(
                    migrate(settings, backup, datetime.now(UTC)),
                    ensure_ascii=False,
                    indent=2,
                )
            )

    @app.command("index-content")
    def index_content() -> None:
        """显式转换冻结旧报告的展示索引，原文及所有回执保持不变。"""
        from qrs.deployment.observation.notification_content_migration import (
            index_frozen_content,
        )

        typer.echo(
            json.dumps(
                index_frozen_content(get_settings()), ensure_ascii=False, indent=2
            )
        )

    @app.command("index-archive")
    def index_archive() -> None:
        """切换时只读登记历史回执，旧发送者须先停止。"""
        from qrs.deployment.observation.notification_archive import (
            index_archive as index,
        )

        typer.echo(json.dumps(index(get_settings()), ensure_ascii=False, indent=2))

    @app.command("status")
    def status(deployment_id: str | None = None) -> None:
        """读取发件箱聚合、发送心跳与独立巡检状态。"""
        typer.echo(
            json.dumps(
                NotificationQuery(get_settings()).page(
                    deployment_id=deployment_id, health_only=True
                ),
                ensure_ascii=False,
                indent=2,
            )
        )

    @app.command("list")
    def list_events(
        deployment_id: str | None = None,
        cursor: int = 0,
        limit: int = 50,
        source: str = "all",
    ) -> None:
        """按索引读取完整分页，历史记录不受旧200条索引限制。"""
        typer.echo(
            json.dumps(
                NotificationQuery(get_settings()).page(
                    cursor, limit, deployment_id, source=source
                ),
                ensure_ascii=False,
                indent=2,
            )
        )

    @app.command("ack")
    def acknowledge(
        delivery_id: str, by: str = typer.Option(...), message_id: str | None = None
    ) -> None:
        """真实核对原消息后保存人工确认，保持未知传输原因。"""
        result = NotificationStore(
            get_settings().storage_root / "notifications.db"
        ).acknowledge(delivery_id, by, message_id)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("retry")
    def retry(delivery_id: str) -> None:
        """明确请求重新排队，未知消息应先核对群中原消息。"""
        NotificationStore(get_settings().storage_root / "notifications.db").retry(
            delivery_id
        )
        typer.echo(
            json.dumps(
                {"delivery_id": delivery_id, "state": "pending"}, ensure_ascii=False
            )
        )
