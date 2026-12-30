"""提供标准数据源目录、只读历史基线登记和显式同源校验合并命令。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

import pandas as pd
import typer

from qrs.config import get_settings
from qrs.experiment.definition.index import Registry
from qrs.io import read_json


def register_commands(app: typer.Typer) -> None:
    """复用既有 data 命令组，所有写入都通过明确命令触发。"""

    @app.command("collect-margin")
    def collect_margin(
        business_date: str,
        refresh_reason: Annotated[str | None, typer.Option()] = None,
        exchange: Annotated[Literal["sse", "szse"], typer.Option()] = "sse",
    ) -> None:
        """按业务日获取单所全部两融明细，深市金额保留披露精度。"""
        if exchange == "szse":
            from qrs.data.sources.cn.szse.margin import collect_margin as collect
        else:
            from qrs.data.sources.cn.sse.margin import collect_margin as collect

        result = collect(get_settings(), business_date, refresh_reason=refresh_reason)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("collect-tdx")
    def collect_tdx(
        business_date: str, refresh_reason: Annotated[str | None, typer.Option()] = None
    ) -> None:
        """按日期获取通达信完整整包，保留混合产品原始观察与未核实单位。"""
        from qrs.data.sources.cn.tdx.daily_package import collect_package

        result = collect_package(
            get_settings(), business_date, refresh_reason=refresh_reason
        )
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("collect-listing")
    def collect_listing(
        exchange: Literal["sse", "szse"],
        session_date: str,
        refresh_reason: Annotated[str | None, typer.Option()] = None,
    ) -> None:
        """获取一所交易所的现行目录，历史日期只读取已发布观察。"""
        if exchange == "sse":
            from qrs.data.sources.cn.sse.listings import collect_listing as collect
        else:
            from qrs.data.sources.cn.szse.listings import collect_listing as collect

        result = collect(get_settings(), session_date, refresh_reason=refresh_reason)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("collect-csi")
    def collect_csi(
        symbols: Annotated[list[str], typer.Option("--symbol")],
        start: Annotated[str, typer.Option()],
        end_exclusive: Annotated[str, typer.Option()],
    ) -> None:
        """按需补取中证价格指数，当前仅开放探索用途。"""
        from qrs.data.sources.cn.csi.history import collect_history

        result = collect_history(get_settings(), symbols, start, end_exclusive)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("collect-breadth")
    def collect_breadth(session_date: str) -> None:
        """显式准备当天腾讯盘后观察，历史日期只复用已有发布。"""
        from qrs.data.sources.cn.tencent.breadth import collect_snapshot

        result = collect_snapshot(get_settings(), session_date)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("breadth")
    def breadth(session_date: str, include_beijing: bool = True) -> None:
        """只读已发布市场宽度，缺少该日观察时明确失败。"""
        from qrs.data.query.market_breadth import market_breadth

        result = market_breadth(
            get_settings(), session_date, include_beijing=include_beijing
        )
        if result is None:
            raise ValueError("该日期尚无已发布的盘后宽度观察")
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("replay-breadth")
    def replay_breadth(source_run: str) -> None:
        """复审同一完整采集批次的原件，保留原始观察区间且零出网。"""
        from qrs.data.sources.cn.tencent.replay import replay_snapshot

        result = replay_snapshot(get_settings(), source_run)
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("source-decision")
    def source_decision(
        feed_id: str,
        state: str,
        reason: Annotated[str, typer.Option()],
        evidence: Annotated[str, typer.Option()],
        decided_by: Annotated[str, typer.Option()],
        effective_at: Annotated[str, typer.Option()],
    ) -> None:
        """追加来源能力的维护决定，读取授权由工作区单独管理。"""
        from qrs.data.pipelines.ops_store import DataOpsStore

        store = DataOpsStore(get_settings())
        store.record_source_decision(
            feed_id,
            state,
            reason=reason,
            evidence=evidence,
            decided_by=decided_by,
            effective_at=effective_at,
        )
        typer.echo(
            json.dumps(store.source_decision(feed_id), ensure_ascii=False, indent=2)
        )

    @app.command("grant-legacy")
    def grant_legacy(
        reference: str,
        evidence: Annotated[str, typer.Option()],
        derive: Annotated[bool, typer.Option(help="证据同时允许派生使用")] = False,
    ) -> None:
        """登记已核实旧版读取范围，派生用途须显式给出。"""
        from qrs.data.assets.access import grant_legacy_reference

        result = grant_legacy_reference(
            get_settings(), reference, evidence, derive=derive
        )
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))

    @app.command("source-status")
    def source_status(feed_id: str) -> None:
        """只读来源维护决定与本地权限，未配置时不创建运维库。"""
        from qrs.data.assets.access import access_rule
        from qrs.data.assets.feeds import get_feed
        from qrs.data.pipelines.ops_store import DataOpsStore

        settings = get_settings()
        get_feed(feed_id, settings)
        decision = DataOpsStore(settings, initialize=False).source_decision(feed_id)
        rule = access_rule(settings, feed_id)
        allowed = rule.acquire and (
            decision is None or decision["state"] not in {"suspended", "retired"}
        )
        typer.echo(
            json.dumps(
                {
                    "feed_id": feed_id,
                    "source_decision": decision,
                    "acquisition_allowed": allowed,
                    "read_allowed": rule.read,
                    "derive_allowed": rule.derive,
                },
                ensure_ascii=False,
                indent=2,
            )
        )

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
        from qrs.data.sources.crypto.binance.history import collect_history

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
    def import_feeds(subjects_only: bool = False, coverage_only: bool = False) -> None:
        """从磁盘清单登记标准源和已发布分区版本。"""
        from qrs.data.assets.feed_index import (
            index_feed_coverage,
            index_feed_revisions,
            index_feed_subjects,
        )

        if subjects_only and coverage_only:
            raise typer.BadParameter("只能指定一种索引范围")

        registry = Registry(get_settings())
        result = (
            index_feed_coverage(registry)
            if coverage_only
            else index_feed_subjects(registry)
            if subjects_only
            else index_feed_revisions(registry)
        )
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
        availability_correction: str | None = None,
        availability_correction_revision: str | None = None,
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
                availability_correction=availability_correction,
                availability_correction_revision=availability_correction_revision,
            )
        else:
            if (
                availability_correction is not None
                or availability_correction_revision is not None
            ):
                raise typer.BadParameter("时间纠错须提供完整批次文件与证据说明")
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
