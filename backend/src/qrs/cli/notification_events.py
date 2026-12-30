"""登记新通知内核的发射、索引查询和人工确认命令；物理发送须显式选择。"""

import json
import logging
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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
    """注册通知管理命令，测试默认只预览。"""

    @app.command("preview-routes")
    def preview_config(config_directory: Path | None = None):
        """离线预览代表事件和旧队列的收件范围。"""
        from .notification_preview import preview

        result = preview(get_settings(), config_directory)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["valid"]:
            raise typer.Exit(1)

    @app.command("emit-test")
    def emit_test(
        event_file: Path | None = None,
        send: bool = False,
        config_directory: Path | None = None,
    ) -> None:
        """预览测试事件，--send 才入库并实际投递。"""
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
        if not send:
            from qrs.notifications.router import load_routes, route_event

            directory = config_directory or settings.config_root / "notifications"
            config = load_settings(directory)
            channels = (
                route_event(event, load_routes(directory)[1])
                if config.enabled_for(event)
                else []
            )
            typer.echo(
                json.dumps(
                    dict(
                        event_id=event.event_id,
                        targets=channels,
                        physical_send_requested=False,
                        deliveries=[],
                    )
                )
            )
            return
        with (
            exclusive_lock(settings.storage_root / "notification-worker.lock"),
            exclusive_lock(settings.runtime_root / "services/notification-worker.lock"),
            exclusive_lock(settings.storage_root / "health_probes/service.lock"),
        ):
            page = NotificationQuery(settings).page(source="current", health_only=True)
            if (page["pipeline"].get("sender") or {}).get("outbox_error"):
                raise typer.BadParameter("发件箱不可核实，禁止测试发送")
            if page["counts"].get("pending") or page["counts"].get("sending"):
                raise typer.BadParameter("已有待发通知，请由常驻发送器处理")
            identities = emit_notification(
                event, settings=settings, config_directory=config_directory
            )
            from qrs.deployment.observation.observation_duty import still_expected

            worker = build_worker(settings, config_directory)
            worker.still_expected = lambda event: still_expected(settings, event)
            result = worker.tick()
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

        with (
            exclusive_lock(settings.storage_root / "notification-worker.lock"),
            exclusive_lock(root / "notification-worker.lock"),
            ThreadPoolExecutor(max_workers=16, thread_name_prefix="channel") as pool,
        ):
            from qrs.ops.query import process_identity

            started_at = datetime.now(UTC).isoformat()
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
                    try:
                        identity = tuple(
                            file_identity(directory / name)
                            if (directory / name).is_file()
                            else None
                            for name in (
                                "settings.yaml",
                                "channels.yaml",
                                "routes.yaml",
                                settings.env_path,
                            )
                        )
                        switching = identity != config_identity
                        if switching and (worker is None or not worker.running):
                            worker = build_worker(settings, config_directory)
                            from qrs.deployment.observation.observation_duty import (
                                still_expected,
                            )

                            worker.still_expected = lambda event: still_expected(
                                settings, event
                            )
                            config_identity = identity
                            switching = False
                        enabled = load_settings(directory).enabled
                    except Exception as error:
                        if once:
                            raise
                        if worker is not None:
                            worker.poll(pool, drain=True)
                        atomic_json(
                            root / "notification-worker.json",
                            dict(
                                state="failed",
                                updated_at=datetime.now(UTC).isoformat(),
                                pid=os.getpid(),
                                process_instance=identity_at_start,
                                error_type=type(error).__name__,
                                message="通知配置或发件箱不可用，已暂停领取",
                            ),
                        )
                        stopping.wait(1)
                        continue
                    if not enabled:
                        worker.store.suppress_pending(
                            "workspace_notifications_disabled"
                        )
                    cycle_started = time.monotonic()
                    results = (
                        worker.tick()
                        if once
                        else worker.poll(pool, drain=switching or not enabled)
                    )
                    errors = worker.configuration_errors | worker.failures
                    tick_seconds = time.monotonic() - cycle_started
                    heartbeat_started = time.monotonic()
                    atomic_json(
                        root / "notification-worker.json",
                        {
                            "state": "disabled"
                            if not enabled
                            else "degraded"
                            if errors
                            else "healthy",
                            "configuration_errors": errors,
                            "channels": worker.progress,
                            "started_at": started_at,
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

    @app.command("sources")
    def sources() -> None:
        """独立消费账户、共享服务与数据的已提交事实。"""
        from qrs.ops.notification_maintenance import run_sources

        stop = Event()

        def finish(*_):
            """让已开始的来源轮次正常收尾。"""
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, finish)
        run_sources(get_settings(), stop)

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
        with (
            exclusive_lock(settings.storage_root / "health_probes/service.lock"),
            exclusive_lock(settings.storage_root / "notification-worker.lock"),
            exclusive_lock(settings.runtime_root / "services/notification-worker.lock"),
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

    @app.command("alerts")
    def alerts(deployment_id: str | None = None, market: str | None = None):
        """复用网页只读问题投影，保留完整批次身份及核验状态。"""
        from qrs.api.queries import QueryService
        from qrs.experiment.definition.index import Registry

        settings = get_settings()
        query = QueryService(settings, Registry(settings))
        if deployment_id:
            rows = query.deployment_status(deployment_id)["alerts"]
        elif market:
            rows = query.data_alerts(market)
        else:
            result = query.overview()
            if result["errors"]:
                typer.echo(json.dumps(result["errors"], ensure_ascii=False), err=True)
            rows = result["alerts"]
        typer.echo(json.dumps(rows, ensure_ascii=False, indent=2))

    @app.command("misses")
    def list_misses(deployment_id: str | None = None):
        """列出未送达的原件、批次摘要与复核结论，不确认收件。"""
        from qrs.notifications.query.misses import misses

        typer.echo(
            json.dumps(
                misses(get_settings(), deployment_id), ensure_ascii=False, indent=2
            )
        )

    @app.command("review-misses")
    def review(
        occurrence: str,
        operator: str = typer.Option(...),
        impact: str = typer.Option(...),
        evidence: str = typer.Option(...),
        limitations: str = typer.Option(...),
        prevention: str = typer.Option(...),
    ):
        """按精确发生批次复核影响，保留未送达事实和原始回执。"""
        from qrs.notifications.query.misses import review_misses

        result = review_misses(
            get_settings(),
            occurrence,
            operator=operator,
            impact=impact,
            evidence=evidence,
            limitations=limitations,
            prevention=prevention,
        )
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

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
