"""提供各市场正式数据刷新、观察构建和显式飞书测试入口。"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from qrs.config import get_settings
from qrs.data.assets.market_watch import WatchMarket


def register_commands(app: typer.Typer) -> None:
    """注册与现有平台相同的命令行控制边界。"""
    from qrs.cli.watch_layouts import register
    from qrs.data.assets.market_watch import WatchMarket

    register(app)

    @app.command("refresh")
    def refresh(
        session: str | None = None, market: WatchMarket = WatchMarket.CN
    ) -> None:
        """复用正式数据源更新至目标交易日，审计成功后生成观察。"""
        from qrs.data.pipelines.market_watch_maintenance import refresh_market_watch

        typer.echo(
            refresh_market_watch(session, market=market).model_dump_json(indent=2)
        )

    @app.command("serve")
    def serve(
        once: bool = False,
        poll_seconds: int = 300,
        market: WatchMarket = WatchMarket.CN,
    ) -> None:
        """独立维护上一交易日资料，网页与通知不等待供应商。"""
        from qrs.data.pipelines.market_watch_maintenance import (
            maintain_market_watch,
        )

        typer.echo(
            json.dumps(
                maintain_market_watch(
                    once=once, poll_seconds=poll_seconds, market=market
                ),
                ensure_ascii=False,
                indent=2,
            )
        )

    @app.command("review-rebuild")
    def review_rebuild(
        candidate: Path,
        session: str,
        output: Path,
        market: WatchMarket = WatchMarket.CN,
    ) -> None:
        """离线审阅完整行情候选及全部历史差异，输出审批工件。"""
        from qrs.data.pipelines.market_watch_maintenance import (
            review_market_watch_rebuild,
        )

        review = review_market_watch_rebuild(candidate, session, output, market=market)
        typer.echo(json.dumps(review, ensure_ascii=False, indent=2))
        if review["status"] != "passed":
            raise typer.Exit(1)

    @app.command("publish-rebuild")
    def publish_rebuild(candidate: Path, review: Path, approved_sha256: str) -> None:
        """按审查工件摘要发布完整候选，并从同一版本生成收盘观察。"""
        from qrs.data.pipelines.market_watch_maintenance import (
            publish_market_watch_rebuild,
        )

        value = publish_market_watch_rebuild(candidate, review, approved_sha256)
        typer.echo(value.model_dump_json(indent=2))

    @app.command("build")
    def build(
        session: str | None = None,
        revision: str | None = None,
        output: Path | None = None,
        market: WatchMarket = WatchMarket.CN,
        dataset: str | None = None,
        source: str | None = None,
    ) -> None:
        """从正式已登记版本生成指定收盘观察，不联网。"""
        from qrs.data.pipelines.market_watch import build_market_watch
        from qrs.storage.atomic import atomic_json

        value = build_market_watch(
            session,
            revision=revision,
            market=market,
            dataset_id=dataset,
            source_id=source,
        )
        if output:
            atomic_json(output / "snapshot.json", value.model_dump(mode="json"))
            atomic_json(output / "report.json", value.report.model_dump(mode="json"))
        typer.echo(value.model_dump_json(indent=2))

    @app.command("view")
    def view(
        session: str | None = None,
        market: WatchMarket = WatchMarket.CN,
        dataset: str | None = None,
        source: str | None = None,
    ) -> None:
        """读取与网页相同的指定收盘观察。"""
        from qrs.data.query.market_watch import MarketWatchQuery

        value = MarketWatchQuery(
            get_settings(), market, dataset_id=dataset, source_id=source
        ).snapshot(session)
        typer.echo(value.model_dump_json(indent=2))

    @app.command("emit-test")
    def emit_test(
        session: str | None = None,
        market: WatchMarket = WatchMarket.CN,
    ) -> None:
        """将已有真实看盘报告作为明确测试事件入库，不刷新行情或直接发送。"""
        from uuid import uuid4

        from qrs.data.query.market_watch import MarketWatchQuery
        from qrs.notifications import emit_notification
        from qrs.notifications.reports import report_event

        settings = get_settings()
        snapshot = MarketWatchQuery(settings, market).snapshot(session)
        report = snapshot.report.model_copy(deep=True)
        report.summary = "测试：" + snapshot.summary
        report.details_url = (
            "http://localhost:16888/market-watch?market=" + market.value
        )
        event = report_event(
            report,
            key="market-test:" + uuid4().hex,
            category="market_watch",
            metadata={
                "test": True,
                "market_name": market.value,
                "session_date": snapshot.session_date,
            },
        )
        typer.echo(
            json.dumps(
                {
                    "event_id": event.event_id,
                    "deliveries": emit_notification(event, settings=settings),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
