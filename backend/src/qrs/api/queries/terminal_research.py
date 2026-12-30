"""将只读的工作区事实关联到看盘身份，禁止加载用户策略或临时执行因子。"""

import json
from pathlib import Path
from time import time

import pandas as pd
from pydantic import BaseModel, Field

from qrs.data.assets.contracts import DatasetRef
from qrs.experiment.artifacts.factor_values import (
    FactorValuesRef,
    validate_factor_values_reference,
)
from qrs.experiment.query.market_review import verified_run_file
from qrs.io import read_json, read_yaml


class WatchFactor(BaseModel):
    """已核对的原始因子输出，时间为首次可知秒，按实际可知时刻向后对齐。"""

    name: str
    revision: str
    code_revision: str
    input_version: str
    parameters: str
    values: list[tuple[int, float | None]]


class WatchResearch(BaseModel):
    """只返回链接身份、已确认持仓和核验通过的因子。"""

    experiments: list[str] = Field(default_factory=list)
    paper: dict[str, float] = Field(default_factory=dict)
    factors: list[WatchFactor] = Field(default_factory=list)
    rejected: int = 0


def matches(item, data, *, factor=False):
    """跨供应商实验允许匹配同一产品，因子必须进一步核对同源价格。"""
    if item.code not in data.get("symbols", []):
        return False
    feed = data.get("feed_id") or ""
    if item.provider == "binance":
        topic = "usdt_mark" if item.basis == "mark" else item.product
        matched = feed.startswith(f"binance.{topic}.")
    elif item.market == "US" and item.product in {"equity", "etf"}:
        matched = (
            feed.startswith("yahoo.us_equity.")
            or data.get("source_id") == "yahoo_finance"
        )
        if not factor:
            matched = (
                matched
                or feed.startswith("alpaca.us_equity.")
                or data.get("source_id") == "alpaca"
            )
    else:
        return False
    return matched and (not factor or data.get("price_adjustment") == item.adjustment)


def published_factor(query, item, interval, row, start, end):
    """从成功源运行重建引用，核对发布工件、冻结参数、输入与实际数值。"""
    directory = Path(row["path"])
    manifest = read_json(directory / "manifest.json")
    if (
        not matches(item, manifest["data"], factor=True)
        or manifest["data"]["frequency"] != interval
    ):
        return None
    run_id = manifest["source_run_id"]
    path = verified_run_file(query, run_id, "run.yaml")
    run = read_yaml(path)
    if run["status"] != "completed" or run["run_id"] != run_id:
        raise ValueError
    config = run["resolved_config"]
    metrics = read_json(verified_run_file(query, run_id, "factor_metrics.json"))
    output = manifest["output_key"]
    definition = metrics["definitions"][output]
    if definition != manifest["formula"]:
        raise ValueError
    ref = FactorValuesRef(
        dataset_id=row["dataset_id"],
        revision=row["revision"],
        output_key=output,
        stage=manifest["stage"],
    )
    factor_id = definition["definition"]["factor_id"]
    data = DatasetRef.model_validate(metrics.get("factor_data", config["data"]))
    checked = validate_factor_values_reference(
        query.settings,
        ref,
        factor_id,
        definition["parameters"],
        data,
        config["code_revision"],
        experiment=path.parents[2],
        processing=definition.get("processing"),
        pit_panel=metrics.get("pit_panel"),
        auxiliary_inputs=config.get("auxiliary_fred"),
    )
    if checked != manifest:
        raise ValueError
    from qrs.data.assets.paths import resolve_dataset

    root = resolve_dataset(query.settings, ref.source_id, ref.dataset_id, ref.revision)
    frame = pd.read_parquet(
        root / "values.parquet",
        filters=[
            ("instrument_id", "=", item.code),
            (
                "available_at",
                ">=",
                pd.Timestamp(start, unit="s", tz="UTC").as_unit("ns"),
            ),
            (
                "available_at",
                "<=",
                pd.Timestamp(min(end, int(time())), unit="s", tz="UTC").as_unit("ns"),
            ),
        ],
    )
    if frame.empty:
        return None
    if len(frame) > 20000:
        raise ValueError
    values = []
    for point in frame.sort_values(["available_at", "observed_at"]).itertuples():
        if (
            point.stage != ref.stage
            or point.output_key != output
            or point.factor_id != factor_id
            or pd.isna(point.observed_at)
            or pd.isna(point.available_at)
            or point.available_at < point.observed_at
        ):
            raise ValueError
        values.append(
            (
                int(point.available_at.ceil("s").timestamp()),
                None if pd.isna(point.value) else float(point.value),
            )
        )
    return WatchFactor(
        name=output,
        revision=ref.revision,
        code_revision=manifest["code_revision"],
        parameters=json.dumps(
            definition["parameters"], ensure_ascii=False, sort_keys=True
        ),
        input_version=f"{data.source_id}/{data.dataset_id}@{data.revision}",
        values=values,
    )


def research(query, item, interval, start, end):
    """读取实验索引及本机已发布模拟账户快照，不连接任何券商。"""
    result = WatchResearch()
    rows = query.registry._rows("""
        SELECT experiment_id,json_extract(record_json,'$.resolved_config.data') AS data
        FROM runs WHERE status='completed'
        AND json_extract(record_json,'$.resolved_config.mode')='backtest'
        ORDER BY created_at DESC
    """)
    result.experiments = list(
        dict.fromkeys(
            row["experiment_id"]
            for row in rows
            if row["data"] and matches(item, json.loads(row["data"]))
        )
    )
    history = query.deployment_query.history
    for deployment in history.list_deployments():
        if (
            deployment["environment"] != "paper"
            or not deployment["published"]
            or deployment["calendar"] != item.calendar
        ):
            continue
        key = deployment["deployment_id"]
        try:
            published = history.published(key)
            if item.code not in published.get("review_symbols", []):
                continue
            if item.market == "Crypto":
                caps = history.review(key, published["revision"])
                if not matches(
                    item, {"symbols": caps.symbols, "feed_id": caps.feed_id}
                ):
                    continue
            elif item.market != "US" or item.product not in {"equity", "etf"}:
                continue
            view = history.view(
                key,
                include_report=False,
                include_events=False,
                revision=published["revision"],
            )
            if view.account.get("positions_complete"):
                result.paper[key] = sum(
                    float(p["quantity"])
                    for p in view.positions
                    if p["symbol"] == item.code
                )
        except (KeyError, ValueError, TypeError, OSError, RuntimeError):
            result.rejected += 1
    for row in query.registry.list_datasets():
        if row["source_id"] != "factor_values" or row["status"] != "passed":
            continue
        try:
            layer = published_factor(query, item, interval, row, start, end)
            if layer:
                result.factors.append(layer)
        except (KeyError, ValueError, TypeError, OSError, RuntimeError):
            result.rejected += 1
    return result
