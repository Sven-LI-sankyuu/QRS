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
    keys = chosen.get("research_output_keys", [])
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
