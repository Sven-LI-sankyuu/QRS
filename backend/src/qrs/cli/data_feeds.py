"""提供标准数据源目录、只读历史基线登记和显式同源校验合并命令。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import pandas as pd
import typer

from qrs.config import get_settings
from qrs.experiment.definition.index import Registry
from qrs.io import read_json


def register_commands(app: typer.Typer) -> None:
    """复用既有 data 命令组，所有写入都通过明确命令触发。"""

    @app.command("collect-binance")
    def collect_binance(
        feed_id: str,
        symbols: Annotated[list[str], typer.Option("--symbol")],
        start: Annotated[str, typer.Option()],
        end_exclusive: Annotated[str, typer.Option()],
        archive: bool = False,
        spot_mirror: bool = False,
    ) -> None:
        """采集显式固定范围的公开 Binance 历史，费用事件与标记价分别发布。"""
        from qrs.data.sources.binance.history import collect_history

        result = collect_history(
            get_settings(),
            feed_id,
            symbols,
            start,
            end_exclusive,
            archive=archive,
            spot_mirror=spot_mirror,
        )
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("register-feed")
    def register_feed(definition: Path) -> None:
        """登记工作区的自有标准数据源，同一身份的合同不可替换。"""
        from qrs.data.assets.feeds import FEEDS, DataFeedDefinition
        from qrs.io import write_json
        from qrs.storage.locking import exclusive_lock

        item = DataFeedDefinition.model_validate_json(definition.read_bytes())
        settings = get_settings()
        path = settings.config_root / "data/feeds" / (item.feed_id + ".json")
        with exclusive_lock(
            settings.storage_root / "data_ops/feed-definitions.lock", wait=True
        ):
            if item.feed_id in FEEDS:
                raise ValueError("内置标准源已登记")
            if (
                path.exists()
                and DataFeedDefinition.model_validate_json(path.read_bytes()) != item
            ):
                raise ValueError("已登记标准源不可覆盖")
            if not path.exists():
                write_json(path, item.model_dump(mode="json"))
        typer.echo(item.feed_id)

    @app.command("import-feeds")
    def import_feeds() -> None:
        """从磁盘清单登记标准源和已发布分区版本。"""
        from qrs.data.assets.feed_index import index_feed_revisions

        result = index_feed_revisions(Registry(get_settings()))
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("feeds")
    def feeds(contract: str | None = None) -> None:
        """读取供应商与主题目录，不扫描行情、不触发采集。"""
        if contract:
            from qrs.data.assets.feeds import get_feed

            typer.echo(
                json.dumps(get_feed(contract).contract(), ensure_ascii=False, indent=2)
            )
            return
        from qrs.data.query.data_feeds import DataFeedQuery

        settings = get_settings()
        result = DataFeedQuery(settings, Registry(settings)).list()
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("merge")
    def merge(
        feed_id: str,
        batch: Path | None = None,
        contract: Path | None = None,
        source: str | None = None,
        dataset: str | None = None,
        revision: str | None = None,
        accept_historical_revision: bool = False,
        eligibility: str | None = None,
    ) -> None:
        """合并完整口径批次；自有批次可显式声明研究资格，原来源资格不得覆盖。"""
        from qrs.data.assets.feed_index import classify_dataset
        from qrs.data.assets.feed_merge import merge_feed
        from qrs.data.assets.paths import resolve_dataset
        from qrs.data.sources.feed_sources import merge_registered_dataset

        settings = get_settings()
        registry = Registry(settings)
        if batch is not None:
            if contract is None or any((source, dataset, revision)):
                raise typer.BadParameter(
                    "批次文件必须同时指定 --contract，且不能混用来源引用"
                )
            result = merge_feed(
                settings,
                feed_id,
                pd.read_parquet(batch),
                read_json(contract),
                accept_historical_revision=accept_historical_revision,
                eligibility=eligibility or "exploration",
                registry=registry,
            )
        else:
            if eligibility is not None:
                raise typer.BadParameter(
                    "来源合并沿用原资格，--eligibility 仅适用于自有批次"
                )
            if not all((source, dataset, revision)) or contract is not None:
                raise typer.BadParameter(
                    "来源合并必须完整指定 --source、--dataset、--revision"
                )
            path = resolve_dataset(settings, source, dataset, revision)
            manifest = read_json(path / "manifest.json")
            if classify_dataset(manifest)[0] != feed_id:
                raise typer.BadParameter(
                    "来源快照的供应商、主题或价格口径与目标标准源不一致"
                )
            from qrs.data.assets.feeds import register_feed_definitions

            register_feed_definitions(registry)
            result = merge_registered_dataset(
                registry,
                manifest,
                path,
                accept_historical_revision=accept_historical_revision,
            )
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
