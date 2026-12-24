"""定义市场与标准源的显式维护任务，来源能力按已实现适配声明，配置保存在运维账本。"""

from __future__ import annotations

from typing import Any

from qrs.config import Settings
from qrs.data.assets.market_watch import MARKETS
from qrs.data.sources.benchmark import load_benchmark_catalog

from .ops_store import DataOpsStore


def default_pipelines(settings: Settings) -> list[dict[str, Any]]:
    """仅为工作区已配置的目录生成任务，未配置来源的空工作区保持空列表。"""
    result = []
    if (settings.config_root / "data/benchmark-library.yaml").is_file():
        result.append(
            {
                "pipeline_id": "benchmark",
                "label": "核心比较基准",
                "dataset_key": "benchmark_library:"
                + load_benchmark_catalog(settings).dataset_id,
                "kind": "benchmark",
                "calendar": "24/7",
                "source_id": "yahoo_finance",
                "schedule_rule": "纽约00:20后处理前一完整自然日",
                "enabled": True,
            }
        )
    labels = {"cn": "A 股看盘", "us": "美股看盘", "commodities": "大宗商品看盘"}
    for market, definition in MARKETS.items():
        if not (
            settings.config_root
            / "data/benchmark-library"
            / (definition.dataset + ".yaml")
        ).is_file():
            continue
        result.append(
            {
                "pipeline_id": market.value,
                "label": labels[market.value],
                "dataset_key": "benchmark_library:" + definition.dataset,
                "kind": "market_watch",
                "calendar": definition.calendar,
                "source_id": "eastmoney" if market.value == "cn" else "yahoo_finance",
                "schedule_rule": "上一完整收盘交易日",
                "enabled": True,
            }
        )
    from qrs.data.assets.feeds import PIPELINE_FEEDS, get_feed

    for item in result:
        item["schedule_rule"] = get_feed(PIPELINE_FEEDS[item["pipeline_id"]]).schedule
    for feed_id, config in feed_pipeline_config(settings).items():
        definition = get_feed(feed_id, settings)
        result.append(
            {
                "pipeline_id": feed_id,
                "label": definition.name,
                "dataset_key": "feed:" + feed_id,
                "kind": "feed",
                "calendar": definition.calendar,
                "source_id": definition.provider,
                "schedule_rule": config["schedule"],
                "enabled": config["enabled"],
            }
        )
    return result


def ensure_pipelines(store: DataOpsStore) -> None:
    """同步默认调度规则，保留既有来源与启停；换源由显式维护命令执行。"""
    existing = {item["pipeline_id"]: item for item in store.pipelines()}
    for item in default_pipelines(store.settings):
        if item["pipeline_id"] not in existing:
            store.configure(item)
        elif item["kind"] == "feed":
            if any(
                existing[item["pipeline_id"]].get(key) != value
                for key, value in item.items()
            ):
                store.configure(item)
        elif existing[item["pipeline_id"]]["schedule_rule"] != item["schedule_rule"]:
            store.configure(
                {
                    **existing[item["pipeline_id"]],
                    "schedule_rule": item["schedule_rule"],
                }
            )


def validate_source(
    pipeline_id: str, source_id: str, settings: Settings | None = None
) -> None:
    """只允许当前适配实际实现的来源，缺少资产覆盖的组合明确拒绝。"""
    capabilities = {
        "cn": {"yahoo_finance", "eastmoney", "csi"},
        "us": {"yahoo_finance"},
        "commodities": {"yahoo_finance"},
        "benchmark": {"yahoo_finance"},
    }
    if pipeline_id not in capabilities:
        from qrs.data.assets.feeds import get_feed

        definition = get_feed(pipeline_id, settings)
        if source_id != definition.provider:
            raise ValueError("标准源任务供应商与登记口径不同")
        return
    if source_id not in capabilities[pipeline_id]:
        raise ValueError(f"流水线 {pipeline_id} 尚未实现并验收来源 {source_id}")
    if source_id == "csi" and settings is not None:
        validate_csi_catalog(settings, "cn-market-watch-1d")


def validate_csi_catalog(settings, dataset):
    """中证看盘只采用已核验的价格指数，目录明确使用收盘点位。"""
    catalog = load_benchmark_catalog(settings, dataset)
    from qrs.data.sources.cn.csi.definition import SYMBOLS

    if (
        catalog.price_field != "close"
        or not catalog.benchmarks
        or not {item.benchmark_id for item in catalog.benchmarks} <= set(SYMBOLS)
        or any(
            item.relationship != "index"
            or item.upstream_symbol != item.benchmark_id
            or item.market != "cn_equity"
            or item.currency != "CNY"
            or item.calendar != "XSHG"
            or item.timezone != "Asia/Shanghai"
            for item in catalog.benchmarks
        )
    ):
        raise ValueError("中证看盘目录须声明已核验代码、真实价格指数和 close 口径")
    return catalog


def feed_pipeline_config(settings: Settings) -> dict[str, dict[str, Any]]:
    """读取声明式低频任务；启用由配置明确指定，不自动扩展证券范围。"""
    import os
    from pathlib import Path

    from qrs.io import read_yaml_cached

    configured = os.environ.get("QRS_FEED_SCHEDULES_CONFIG")
    path = (
        Path(configured)
        if configured
        else settings.config_root / "data/feed-schedules.yaml"
    )
    return read_yaml_cached(path)["feeds"] if path.exists() else {}
