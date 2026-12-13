"""从完整冻结研究工件生成绘图数据，明细页码不参与统计。

覆盖读取提交时的完整网格统计，相关、分组和矩阵消费完整筛选范围。
绘图时仅对时间序列做明确抽样，分布与矩阵始终使用全部有效样本。
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

from qrs.factor.query.models import FactorRunView

if TYPE_CHECKING:
    from qrs.factor.query.factor_query import FactorQuery


def _full(query: FactorQuery, run: str, view: str, **filters: Any) -> pd.DataFrame:
    """逐批读取所有筛选明细，明确越过单页 50,000 行上限。"""
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = query.run_factor_view(run, view, offset=offset, limit=50_000, **filters)
        rows.extend(page[view])
        offset += page["returned_rows"]
        if offset >= page["total_rows"]:
            break
        if page["returned_rows"] == 0:
            raise ValueError("完整样本读取提前终止")
    return pd.DataFrame(rows)


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """把科学缺失显式转为 JSON null。"""
    return [
        {str(key): None if pd.isna(value) else value for key, value in row.items()}
        for row in frame.to_dict(orient="records")
    ]


def factor_plots(
    query: FactorQuery,
    run: str,
    output: str | None,
    stage: str | None,
    label: str | None,
    segment: str | None,
    method: str | None,
    start: str | None,
    end: str | None,
    asset: str | None,
) -> dict[str, Any]:
    """按质量、数值、预测或关系能力返回完整统计与明确抽样序列。"""
    summary = query.run_factor_metrics(run)
    if summary.get("schema_version") != "3.0":
        raise ValueError("旧报告缺少完整绘图维度，请使用历史报告")
    if output is None or stage is None or segment is None:
        raise ValueError("绘图需要明确输出、阶段和分段")
    query.run_factor_view(
        run, "summary", output_key=output, stage=stage, segment=segment
    )
    base: dict[str, Any] = {"output_key": output, "stage": stage, "segment": segment}
    plot_kind = method or "quality"
    plots: dict[str, Any] = {
        "kind": plot_kind,
        "context": {**base, "label_key": label},
        "series": [],
        "groups": [],
        "matrix": [],
        "histogram": [],
    }
    data = summary.get("data")
    if not data:
        raise ValueError("新报告缺少冻结行情上下文")
    identities = pd.read_parquet(
        query.registry.get_run_path(run) / "factors.parquet",
        columns=["instrument_id"],
        filters=[("output_key", "==", output)],
    )
    plots["assets"] = sorted(identities.instrument_id.dropna().unique().tolist())
    plots["dates"] = sorted(
        {
            item["date"]
            for item in summary["quality_series"]
            if item["output_key"] == output
            and item["stage"] == stage
            and item["segment"] == segment
        }
    )
    if start is not None and start[:10] not in {d[:10] for d in plots["dates"]}:
        raise ValueError("绘图日期不属于所选冻结分段")
    if asset is not None and asset not in plots["assets"]:
        raise ValueError("绘图资产不属于冻结范围")
    total = 0
    sampling = "未抽样；统计使用完整筛选样本"
    if plot_kind == "quality":
        if any(value is not None for value in [start, end, asset]):
            raise ValueError("质量覆盖时序只支持冻结阶段和分段")
        rows = [
            item
            for item in summary["quality_series"]
            if all(item[key] == value for key, value in base.items())
        ]
        plots["series"] = rows
        plots["quality"] = [
            item
            for item in summary["quality"]
            if all(item[key] == value for key, value in base.items())
        ]
        total = len(rows)
    elif plot_kind == "values":
        if start is None or asset is None or label is not None:
            raise ValueError("数值绘图需要明确分布日期和时序资产，标签不适用")
        date_end = (pd.Timestamp(start) + pd.Timedelta(days=1)).date().isoformat()
        distribution = _full(
            query,
            run,
            "values",
            output_key=output,
            stage=stage,
            start=start,
            end=date_end,
        )
        numeric = (
            distribution["value"].dropna()
            if len(distribution)
            else pd.Series(dtype=float)
        )
        if len(numeric):
            counts, edges = np.histogram(
                numeric, bins=min(20, max(1, int(np.sqrt(len(numeric)))))
            )
            plots["histogram"] = [
                {"lower": float(left), "upper": float(right), "count": int(count)}
                for left, right, count in zip(
                    edges[:-1], edges[1:], counts, strict=True
                )
            ]
        plots["distribution_count"] = len(numeric)
        plots["distribution_total"] = len(data["symbols"])
        series = _full(
            query, run, "values", output_key=output, stage=stage, instrument_id=asset
        )
        series = series.loc[series["date"].isin(plots["dates"])]
        plots["series"] = _records(series[["date", "value", "status"]])
        total = len(series)
    elif plot_kind == "prediction":
        if label is None or asset is not None:
            raise ValueError("预测绘图需要具名标签，使用完整横截面")
        query.run_factor_view(
            run, "summary", **base, label_key=label, method="cross_sectional"
        )
        window = {"start": start, "end": end}
        if not (start or end):
            plots["persistence"] = [
                r
                for r in summary.get("persistence", [])
                if all(r[k] == v for k, v in base.items())
            ]
        report = summary.get("deep_research")
        if report and report.get("labels") and not (start or end):
            h = report["labels"][label]
            screen = next(
                row
                for row in report["screening"]
                if row["factor_key"] == output and row["horizon"] == h
            )
            comparisons = (
                report.get("ablation_by_label", {}).get(label, {}).get("candidates", {})
            )
            plots["screening"] = dict(
                tests=report["audit"]["hypothesis_count"],
                candidates=report["audit"]["candidate_count"],
                qvalue=screen["qvalue"],
                pvalue=screen["pvalue"],
                decay=report["factors"][output]["decay_profile"],
                ablation=[
                    dict(
                        name=k,
                        exclusions=dict(
                            Counter(
                                point["status"]
                                for point in v.get("sample_audit", [])
                                if point["status"] != "defined"
                            )
                        ),
                        **{
                            key: value
                            for key, value in v.items()
                            if key != "sample_audit"
                        },
                    )
                    for k, v in comparisons.items()
                ],
            )
        periods = _full(
            query,
            run,
            "periods",
            **base,
            **window,
            label_key=label,
            method="cross_sectional",
        )
        if periods.empty:
            periods = pd.DataFrame(columns=["date", "ic", "rank_ic", "quantile_status"])
        periods = periods.sort_values("date").copy()
        for source, target in (
            ("rank_ic", "cumulative_rank_ic"),
            ("ic", "cumulative_ic"),
        ):
            periods[target] = periods[source].cumsum(skipna=True)
        periods["rolling_20_rank_ic"] = (
            periods["rank_ic"].rolling(20, min_periods=20).mean()
        )
        plots["series"] = _records(periods)
        plots["reasons"] = {
            "cumulative_rank_ic": "缺值当期保留空值，后续从已观测值继续累计",
            "cumulative_ic": "缺值当期保留空值，后续从已观测值继续累计",
            "rolling_20_rank_ic": "窗口需要连续20期有效排序信息系数",
        }
        plots.update(monotonicity=None, long_group_mean=None, short_group_mean=None)
        declaration = next(
            item
            for item in summary["evaluation"]["analyses"]
            if item["kind"] == "cross_sectional"
            and output in item["output_keys"]
            and stage in item["stages"]
            and label in item["label_keys"]
        )
        from qrs.factor.evaluation.diagnostics import calendar_performance, group_paths

        groups = pd.DataFrame()
        if (
            declaration["quantiles"] is not None
            and periods["quantile_status"].eq("defined").any()
        ):
            groups = _full(
                query,
                run,
                "quantiles",
                **base,
                **window,
                label_key=label,
                method="cross_sectional",
            )
            spec = next(
                row
                for row in summary["evaluation"]["labels"]
                if row["label_key"] == label
            )
            plots["portfolio"] = group_paths(periods, groups, declaration, spec)
            aggregate = (
                groups.groupby("quantile", sort=True)
                .agg(
                    mean_return=("mean_return", "mean"),
                    sample_count=("asset_count", "sum"),
                    period_count=("date", "nunique"),
                )
                .reset_index()
            )
            plots["groups"] = _records(aggregate)
            if len(aggregate):
                plots["long_group_mean"] = float(
                    aggregate.iloc[
                        -1 if declaration.get("direction") != "negative" else 0
                    ]["mean_return"]
                )
                plots["short_group_mean"] = float(
                    aggregate.iloc[
                        0 if declaration.get("direction") != "negative" else -1
                    ]["mean_return"]
                )
            if len(aggregate) >= 3 and aggregate["mean_return"].nunique() > 1:
                plots["monotonicity"] = float(
                    aggregate["quantile"].corr(
                        aggregate["mean_return"], method="spearman"
                    )
                )
        plots["calendar"] = calendar_performance(
            periods,
            groups,
            declaration.get("direction", "positive"),
            summary["evaluation"].get("market_states"),
        )
        plots["direction"] = declaration.get("direction", "positive")
        if plots["monotonicity"] is None:
            plots["reasons"]["monotonicity"] = "有效分组少于3组或组均收益为常数"
        if plots["long_group_mean"] is None:
            plots["reasons"]["long_group_mean"] = "当前切片没有有效分组"
            plots["reasons"]["short_group_mean"] = "当前切片没有有效分组"
        total = len(periods)
    elif plot_kind == "relations":
        if any(value is not None for value in [start, end, asset]):
            raise ValueError("关系矩阵仅支持阶段和完整冻结分段")
        declarations = summary["evaluation"]["analyses"]
        if not any(
            item["kind"] == "feature_relations"
            and output in item["output_keys"]
            and stage in item["stages"]
            for item in declarations
        ):
            raise ValueError("该输出阶段未声明特征关系")
        # 关系明细可能含数百万行，只在冻结表中读取当前段和前二十项。
        from qrs.experiment.artifacts.lifecycle import require_artifacts
        from qrs.factor.query.factor_summary import factor_scoreboard

        keys = next(
            a["output_keys"]
            for a in declarations
            if a["kind"] == "feature_relations"
            and output in a["output_keys"]
            and stage in a["stages"]
        )
        scores = [
            r
            for r in factor_scoreboard(summary)
            if r["stage"] == stage
            and r["segment"] == segment
            and r["output_key"] in keys
            and r["label_key"] == label
            and r["mean_rank_ic"] is not None
        ]
        ordered = list(
            dict.fromkeys(
                [
                    output,
                    *(
                        r["output_key"]
                        for r in sorted(scores, key=lambda r: -abs(r["mean_rank_ic"]))
                    ),
                    *keys,
                ]
            )
        )[:20]
        root = query.registry.get_run_path(run)
        require_artifacts(root, ["factor_relations.parquet"])
        relation_rows = pd.read_parquet(
            root / "factor_relations.parquet",
            filters=[
                ("stage", "==", stage),
                ("segment", "==", segment),
                ("left_output_key", "in", ordered),
                ("right_output_key", "in", ordered),
            ],
        )
        for (left, right), cells in relation_rows.groupby(
            ["left_output_key", "right_output_key"], sort=True
        ):
            plots["matrix"].append(
                {
                    "left": left,
                    "right": right,
                    "pearson": float(cells["pearson"].mean())
                    if cells["pearson"].notna().any()
                    else None,
                    "spearman": float(cells["spearman"].mean())
                    if cells["spearman"].notna().any()
                    else None,
                    "period_count": int(cells["pearson"].notna().sum()),
                    "period_total": len(cells),
                    "overlap_count": int(cells["overlap_count"].sum()),
                }
            )
        total = len(relation_rows)
    else:
        raise ValueError(f"未支持的绘图方法: {plot_kind}")
    series = plots["series"]
    if len(series) > 2000:
        stride = int(np.ceil(len(series) / 2000))
        indices = set(range(0, len(series), stride)) | {len(series) - 1}
        for index, item in enumerate(series):
            if item.get("value", item.get("rank_ic", 0)) is None:
                indices.add(index)
        plots["series"] = [series[index] for index in sorted(indices)]
        sampling = (
            f"时间序列每 {stride} 点保留一点、首尾及全部无定义点；统计仍使用完整样本"
        )
    return FactorRunView(
        schema_version="3.0",
        run_id=run,
        view="plots",
        total_rows=total,
        returned_rows=len(plots["series"]),
        offset=0,
        limit=2000,
        statistics_scope="完整冻结筛选样本；图形与明细页码独立",
        sampling_rule=sampling,
        plots=plots,
    ).model_dump(mode="json")
