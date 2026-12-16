"""在派生索引刷新时选取冻结统计预览，列表渲染不再逐行请求工件。"""

from __future__ import annotations

from typing import Any


def research_preview(registry: Any, summary: dict[str, Any]) -> dict[str, Any]:
    """保留实际指标、单位和样本口径，工件错误在所属行明确展示。"""
    chosen = summary.get("representative_variant") or summary.get("browser_variant")
    empty = {"research_preview": [], "research_preview_error": None}
    if summary["mode"] != "research" or not chosen or not chosen.get("result_run_id"):
        return empty
    from qrs.experiment.query.experiment_query import ExperimentQuery

    query = ExperimentQuery(registry.settings, registry)
    try:
        frozen = query.run_factor_view(chosen["result_run_id"], "summary")["summary"]
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return {"research_preview": [], "research_preview_error": str(exc)}
    if frozen.get("schema_version") != "3.0":
        return empty
    # 独立研究的单方案目录可能没有输出列表，按同一运行冻结的输出顺序取值。
    keys = chosen.get("research_output_keys") or frozen["output_keys"]
    available = [item for item in frozen["results"] if item["output_key"] in keys]
    selection = summary.get("selection")
    if selection and selection.get("output_key") in keys:
        metrics = [
            item
            for item in available
            if all(
                item.get(key) == selection.get(key)
                for key in ("output_key", "stage", "label_key")
            )
            and item["method"] == "cross_sectional"
            and item["segment"] == "validation"
        ]
    else:
        output = next(
            (
                key
                for key in keys
                if any(item["output_key"] == key for item in available)
            ),
            None,
        )
        rows = [item for item in available if item["output_key"] == output]
        prediction = [item for item in rows if item["method"] == "cross_sectional"]
        if prediction:
            rows = prediction
        stage = next(
            (
                value
                for value in ("raw", "processed", "combined")
                if any(item["stage"] == value for item in rows)
            ),
            None,
        )
        rows = [item for item in rows if item["stage"] == stage]
        segment = next(
            (
                value
                for value in ("all", "validation", "training", "final_observation")
                if any(item["segment"] == value for item in rows)
            ),
            None,
        )
        rows = [item for item in rows if item["segment"] == segment]
        first = (
            next((item for item in rows if item["method"] == "cross_sectional"), None)
            or next(
                (item for item in rows if item["method"] == "numeric_quality"), None
            )
            or (rows[0] if rows else None)
        )
        metrics = [
            item
            for item in rows
            if first
            and item["method"] == first["method"]
            and item["label_key"] == first["label_key"]
        ]
    preferred = {
        "mean_ic",
        "mean_rank_ic",
        "value_coverage",
        "top_minus_bottom_return",
        str((selection or {}).get("metric", "")),
    }
    displayed = [item for item in metrics if item["metric"] in preferred]
    return {
        "research_preview": (displayed or metrics[:3])[:5],
        "research_preview_error": None,
    }


def sample_path(rows, field, limit=24):
    """保留首尾、各段极值和断点。缺口过多时省略曲线，避免跨缺口连线。"""
    if not rows:
        return []
    points = [(str(row["date"]), row[field]) for row in rows]
    keep = {0, len(points) - 1}
    for i, (_, value) in enumerate(points):
        if i and (value is None) != (points[i - 1][1] is None):
            keep.update((i - 1, i))
    if len(keep) > limit or not any(v is not None for _, v in points):
        return []
    if len(points) <= limit:
        return points
    buckets = (limit - len(keep)) // 2
    for i in range(buckets):
        indices = [
            j
            for j in range(i * len(points) // buckets, (i + 1) * len(points) // buckets)
            if points[j][1] is not None
        ]
        if indices:
            keep.add(min(indices, key=lambda j: points[j][1]))
            keep.add(max(indices, key=lambda j: points[j][1]))
    return [points[j] for j in sorted(keep)]


def overview_trend(registry, row):
    """只在生成实验目录时读取同一方案的规范账户路径或具名横截面序列。"""
    from qrs.experiment.artifacts.lifecycle import WarmArtifactsUnavailable
    from qrs.experiment.query.experiment_query import ExperimentQuery

    chosen = row.get("representative_variant") or row.get("browser_variant")
    if row["status"] != "completed" or not chosen or not chosen.get("result_run_id"):
        return {}
    query = ExperimentQuery(registry.settings, registry)
    run = chosen["result_run_id"]
    try:
        if row["mode"] == "backtest":
            account = query.run_diagnostics(run, "account")
            if account.get("curve_basis") == "realized_balance":
                return {}
            return {"trend": sample_path(account["points"], "net_index")}
        metric = next(
            (
                m
                for m in row["research_preview"]
                if m["metric"] == "mean_rank_ic"
                and m["method"] == "cross_sectional"
                and m["label_key"]
            ),
            None,
        )
        if not metric:
            return {}
        labels = query.run_factor_view(run, "summary")["summary"]["evaluation"][
            "labels"
        ]
        horizons = [
            label["horizon"]
            for label in labels
            if label["label_key"] == metric["label_key"]
        ]
        if len(horizons) != 1:
            return {}
        series = query.run_factor_view(
            run,
            "plots",
            method="prediction_series",
            **{
                key: metric[key]
                for key in ("output_key", "stage", "segment", "label_key")
            },
        )["plots"]["series"]
        return {"trend": sample_path(series, "rank_ic"), "trend_horizon": horizons[0]}
    except (FileNotFoundError, WarmArtifactsUnavailable):
        return {}
