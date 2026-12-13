"""只读派生因子报告的默认切片与横向成绩单，不修改冻结统计工件。

默认切片优先落在预测或事件结果上；成绩单按完整维度合并指标，
保留数学无定义和历史缺失原因，供页面比较因子及样本段。
"""

from __future__ import annotations

from typing import Any


def default_selection(
    summary: dict[str, Any], scoreboard: list[dict[str, Any]] | None = None
) -> dict[str, Any] | None:
    """先确定评价与样本口径，再按成绩单首行选择默认聚焦输出。"""
    results = summary.get("results", [])
    if not results:
        return None
    outputs = summary["output_keys"]
    labels = [item["label_key"] for item in summary["evaluation"].get("labels", [])]

    def priority(item: dict[str, Any]) -> tuple[int, ...]:
        """使用稳定冻结顺序打破同优先级结果的平局。"""
        return (
            0 if item["method"] in {"cross_sectional", "event", "event_path"} else 1,
            0
            if item["method"] == "numeric_quality" and item["stage"] == "raw"
            else {"processed": 1, "combined": 2, "raw": 3}.get(item["stage"], 4),
            {"validation": 0, "training": 1, "all": 2, "final_observation": 3}[
                item["segment"]
            ],
            outputs.index(item["output_key"]),
            labels.index(item["label_key"])
            if item["label_key"] in labels
            else len(labels),
        )

    selected = min(results, key=priority)
    if len(outputs) > 1:
        rows = factor_scoreboard(summary) if scoreboard is None else scoreboard
        comparable = [
            row
            for row in rows
            if all(
                row[field] == selected[field]
                for field in ("label_key", "segment", "method")
            )
        ]
        # 与成绩单一致：当前阶段优先，缺少时使用处理后或首个实际阶段。
        # 聚焦输出若采用另一阶段，重新对齐该阶段，直到首行和聚焦稳定。
        for _ in range(len(comparable) + 1):
            candidates = []
            for output in outputs:
                available = [row for row in comparable if row["output_key"] == output]
                if available:
                    candidates.append(
                        next(
                            (
                                row
                                for row in available
                                if row["stage"] == selected["stage"]
                            ),
                            next(
                                (
                                    row
                                    for row in available
                                    if row["stage"] == "processed"
                                ),
                                available[0],
                            ),
                        )
                    )
            if not candidates:
                break
            focused = min(
                candidates,
                key=lambda row: (
                    row["mean_rank_ic"] is None,
                    -abs(row["mean_rank_ic"]) if row["mean_rank_ic"] is not None else 0,
                    outputs.index(row["output_key"]),
                ),
            )
            stable = focused["stage"] == selected["stage"]
            selected = focused
            if stable:
                break
        else:
            raise ValueError("成绩单默认聚焦未能收敛到一致阶段")
    return {
        field: selected[field]
        for field in ("output_key", "stage", "label_key", "segment", "method")
    }


def factor_scoreboard(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """按因子、阶段、标签和样本段汇总预测指标及各自缺失原因。"""
    results = summary.get("results", [])
    contexts = dict.fromkeys(
        (
            item["output_key"],
            item["stage"],
            item["label_key"],
            item["segment"],
            item["method"],
        )
        for item in results
        if item["method"] in {"cross_sectional", "event", "event_path"}
    )
    # 纯数值质量实验同样展示真实覆盖率，预测指标明确标为未声明。
    represented = {(key[0], key[1], key[3]) for key in contexts}
    for item in results:
        if (item["output_key"], item["stage"], item["segment"]) not in represented:
            contexts.setdefault(
                (
                    item["output_key"],
                    item["stage"],
                    None,
                    item["segment"],
                    item["method"],
                ),
                None,
            )
    rows = []
    for output, stage, label, segment, method in contexts:
        metrics = {
            item["metric"]: item
            for item in results
            if item["output_key"] == output
            and item["stage"] == stage
            and item["segment"] == segment
            and (
                (item["label_key"] == label and item["method"] == method)
                or (item["label_key"] is None and item["method"] == "numeric_quality")
            )
        }
        row: dict[str, Any] = dict(
            output_key=output,
            stage=stage,
            label_key=label,
            segment=segment,
            method=method,
            reasons={},
            period_count=None,
            period_total=None,
        )
        for name, source in {
            "mean_rank_ic": "mean_rank_ic",
            "mean_ic": "mean_ic",
            "rank_ic_win_rate": "direction_consistency_rank_ic",
            "ic_win_rate": "direction_consistency_ic",
            "top_minus_bottom_return": "top_minus_bottom_return",
            "value_coverage": "value_coverage",
            "event_count": "event_count",
            "trigger_count": "trigger_count",
            "mean_forward_return": "mean_forward_return",
            "median_forward_return": "median_forward_return",
            "mean_excess_return": "mean_excess_return",
            "positive_return_fraction": "positive_return_fraction",
            "baseline_mean_return": "baseline_mean_return",
        }.items():
            metric = metrics.get(source)
            row[name] = metric["value"] if metric else None
            if row[name] is None:
                row["reasons"][name] = (metric or {}).get(
                    "reason"
                ) or "冻结报告未声明该指标"
        for name, numerator, denominator in (
            ("rank_icir", "mean_rank_ic", "std_rank_ic"),
            ("icir", "mean_ic", "std_ic"),
        ):
            mean = metrics.get(numerator, {}).get("value")
            std = metrics.get(denominator, {}).get("value")
            row[name] = (
                mean / std if mean is not None and std not in (None, 0) else None
            )
            if row[name] is None:
                row["reasons"][name] = (
                    "标准差为零，信息系数比率无定义"
                    if std == 0
                    else metrics.get(denominator, {}).get("reason")
                    or metrics.get(numerator, {}).get("reason")
                    or "冻结报告缺少均值或标准差"
                )
        period = metrics.get("mean_rank_ic") or metrics.get("mean_ic")
        if period:
            row["period_count"] = period["sample_count"]
            row["period_total"] = period["sample_total"]
        else:
            row["reasons"]["period_count"] = "冻结报告没有预测有效期数"
        rows.append(row)
    return rows
