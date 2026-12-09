"""通知命令统一操作中立事件发件箱，离线预览不进行物理发送。"""

from pathlib import Path
from typing import Annotated

import typer

from qrs.notifications.adapters.feishu import render_pages
from qrs.notifications.contracts import NotificationEvent
from qrs.preferences import MarketColorConvention
from qrs.storage.atomic import atomic_json

from .notification_events import register_commands as register_event_commands


def register_commands(app: typer.Typer) -> None:
    """注册单进程服务、巡检、查询、人工核对与原生卡片预览。"""
    register_event_commands(app)

    @app.command("preview")
    def preview(
        event_file: Annotated[Path, typer.Option()],
        output: Annotated[Path, typer.Option()],
        market_color: Annotated[
            MarketColorConvention, typer.Option("--market-color")
        ] = "green_up",
    ) -> None:
        """按中立事件离线生成实际渠道载荷，不创建投递记录。"""
        event = NotificationEvent.model_validate_json(event_file.read_text())
        atomic_json(output / "event.json", event.model_dump(mode="json"))
        atomic_json(
            output / "pages.json",
            {
                "pages": render_pages(
                    event,
                    market_color_convention=market_color,
                )
            },
        )
        typer.echo(str(output))
