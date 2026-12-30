"""从登记运行、已发布因子值与模拟部署读取确切引用，不按名称推断来源。"""

import json

from qrs.deployment.definition.deployment_registry import Deployments
from qrs.io import read_json, sha256_file


def lineage_rows(registry, settings, kind, identity):
    """逐运行列出上游与下游，只有明确绑定的来源运行才显示运行级部署关系。"""
    runs = {r["run_id"]: r for r in registry.lineage_runs()}
    if kind == "run" and identity not in runs:
        raise ValueError("来源运行不存在或尚未完成")
    published = {}
    selections = {}
    root = settings.data_sources_root / "factor_values/datasets"
    for path in root.glob("*/revisions/*/manifest.json"):
        if path.parent.name.startswith("."):
            continue
        report = read_json(path.with_name("quality_report.json"))
        if report["manifest_sha256"] != sha256_file(path):
            raise ValueError("发布因子值清单摘要不匹配")
        item = read_json(path)
        if (item["dataset_id"], item["revision"]) != (
            path.parents[2].name,
            path.parent.name,
        ):
            raise ValueError("发布因子值的版本身份不匹配")
        published[(item["dataset_id"], item["revision"], item["output_key"])] = item[
            "source_run_id"
        ]
        evaluation = item.get("evaluation") or {}
        if evaluation.get("schema_version") != "3.0":
            continue
        stage = item["stage"]
        output = item["output_key"]
        labels = {x["label_key"]: x for x in evaluation.get("labels", [])}
        for analysis in evaluation.get("analyses", []):
            if (
                analysis["kind"] == "cross_sectional"
                and output in analysis["output_keys"]
                and stage in analysis["stages"]
            ):
                label = labels[analysis["label_keys"][0]]
                selections[(item["dataset_id"], item["revision"], output)] = dict(
                    output=output,
                    stage=stage,
                    label=label["label_key"],
                    horizon=label["horizon"],
                )
                break
    rows = []
    consumed = set()
    deployments = Deployments(settings)
    bound = {}
    links = {}
    experimental = set()
    for deployment in deployments.all():
        for release in deployments.releases(deployment.deployment_id):
            run = release.get("reference_run_id") or release.get("fixed_replay_run_id")
            if not run:
                source = release.get("source_experiment_id")
                if source and (
                    kind == "strategy"
                    and deployment.strategy_id == identity
                    or kind == "deployment"
                    and deployment.deployment_id == identity
                    or kind == "run"
                    and runs[identity]["experiment_id"] == source
                ):
                    experimental.add(
                        (source, deployment.strategy_id, deployment.deployment_id)
                    )
                continue
            if (
                run not in runs
                or runs[run]["experiment_id"] != release["source_experiment_id"]
                or runs[run]["strategy_id"] != deployment.strategy_id
            ):
                raise ValueError("发布记录与来源运行不匹配")
            bound.setdefault(run, []).append(deployment.deployment_id)
            if kind != "deployment" or deployment.deployment_id == identity:
                links.setdefault(run, []).append(
                    dict(
                        release=release["release_id"],
                        deployment=deployment.deployment_id,
                        fixed=bool(release.get("fixed_replay_run_id")),
                        comparison=release.get("comparison"),
                    )
                )

    def add(
        run: str | None,
        version: str | None = None,
        source: str | None = None,
        selection: dict[str, str] | None = None,
    ) -> None:
        """分别记录不同引用分支，未发布的同源重算保留空引用。"""
        if source and source not in runs:
            raise ValueError("发布因子值缺少登记运行")
        data = runs[run] if run else {}
        targets = sorted(set(bound.get(run, [])))
        if kind == "run" and identity not in {source, run}:
            return
        if kind == "strategy" and identity != data.get("strategy_id"):
            return
        if kind == "deployment" and identity not in targets:
            return
        rows.append(
            dict(
                source_run=source,
                source_selection=selection,
                source_experiment=runs[source]["experiment_id"] if source else None,
                source_name=runs[source].get("experiment_name") if source else None,
                experiment_name=data.get("experiment_name"),
                version=version,
                strategy=data.get("strategy_id"),
                experiment=data.get("experiment_id"),
                run=run,
                frequency=data.get("frequency")
                if data.get("strategy_id") == "binance_spot_rank"
                else None,
                deployments=targets,
                releases=links.get(run, []),
            )
        )

    for run, data in runs.items():
        refs = json.loads(data["refs"] or "{}")
        for combo in json.loads(data.get("combinations") or "[]"):
            if combo.get("values_ref"):
                refs[combo["output_key"]] = combo["values_ref"]
        for factor in json.loads(data["factors"] or "[]"):
            if factor.get("values_ref"):
                refs[factor["factor_key"]] = factor["values_ref"]
        if (
            not refs
            and (data["factors"] or run in bound)
            and data["mode"] == "backtest"
        ):
            add(run)
        for ref in refs.values():
            key = (ref["dataset_id"], ref["revision"], ref["output_key"])
            if key not in published:
                if kind == "run" and run == identity:
                    raise ValueError("缺少所引用的已发布因子值")
                continue
            consumed.add(key)
            add(run, key[0] + "@" + key[1], published[key], selections.get(key))
    for key, source in published.items():
        if key not in consumed and kind == "run" and source == identity:
            add(None, key[0] + "@" + key[1], source)
    for experiment, strategy, deployment in sorted(experimental, key=str):
        rows.append(
            dict(
                source_run=None,
                source_experiment=None,
                version=None,
                strategy=strategy,
                experiment=experiment,
                run=None,
                deployments=[deployment],
            )
        )
    return rows
