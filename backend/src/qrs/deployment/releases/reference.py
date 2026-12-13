"""把发布关联到选中的已完成回测，冻结其实际参数、来源与执行差异。"""

from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import expand_run_configs, load_contract
from qrs.io import detect_code_revision, read_json, read_yaml, sha256_file, write_json
from qrs.storage.source_snapshots import resolve_source


def reference_comparison(settings, manifest, experiment_id, plugins, stage):
    """实验级关联不枚举运行。选定运行后，逐项核对登记身份、冻结配置及原件。"""
    run_id = manifest.reference_run_id or manifest.fixed_replay_run_id
    if not experiment_id:
        if run_id:
            raise ValueError("引用回测运行需要先登记来源实验")
        return None
    registry = Registry(settings)
    root = registry.get_experiment_path(experiment_id)
    contract = load_contract(root)
    if contract.strategy_id != manifest.strategy_id:
        raise ValueError("参考实验与部署策略不符")
    if not run_id:
        write_json(
            stage / "source-experiment-comparison.json",
            dict(source_experiment_id=experiment_id),
        )
        return None
    if not any(
        r["run_id"] == run_id and r["status"] == "completed"
        for r in registry.list_runs(experiment_id)
    ):
        raise ValueError("引用的运行不属于来源实验的已完成运行")
    run = registry.get_run_path(run_id)
    index = read_json(run / "manifest.json")
    records = [e for e in index["files"] if e["path"] == "run.yaml"]
    if (
        index["run_id"] != run_id
        or len(records) != 1
        or records[0]["sha256"] != sha256_file(run / "run.yaml")
    ):
        raise ValueError("参考运行清单或冻结配置摘要不符")
    record = read_yaml(run / "run.yaml")
    config = record["resolved_config"]
    if (
        record["run_id"],
        record["experiment_id"],
        record["strategy_id"],
        record["status"],
        config["mode"],
    ) != (
        run_id,
        experiment_id,
        manifest.strategy_id,
        "completed",
        "backtest",
    ) or not any(
        config == c.model_dump(mode="json") for c in expand_run_configs(contract)
    ):
        raise ValueError("参考运行归属或实际参数与冻结实验不符")
    from qrs.experiment.artifacts.maintenance import _manifest_outputs
    from qrs.experiment.definition.contracts import ResolvedRunConfig
    from qrs.experiment.runs.reproducibility import verify_backtest_inputs

    state = run / "artifact_state.json"
    cooled = state.is_file() and read_json(state).get("state") in {"cold", "warm"}
    _, problems = _manifest_outputs(run, allow_missing=cooled, verify_contents=True)
    if problems:
        raise ValueError("参考回测原件核验失败：" + "，".join(problems[:3]))
    resolve_source(settings, root, config["code_revision"])
    if config["data"].get("source_id") == "data_feed":
        verify_backtest_inputs(settings, ResolvedRunConfig.model_validate(config))
    source = (
        read_json(root / "source_ref.json")
        if (root / "source_ref.json").is_file()
        else {}
    )
    data = config["data"]
    symbols = data.get("symbols", [])
    if contract.strategy_id == "binance_spot_rank":
        symbols = ["BINANCE:spot:" + s for s in symbols]
    params = config["strategy_parameters"]
    actual = manifest.strategy_parameters
    if manifest.fixed_replay_run_id:
        from .replay import replay_proof

        if (
            not data.get("feed_id")
            or not data.get("revision")
            or set(symbols) != set(manifest.symbols)
            or params.get("frequency") != actual.get("frequency")
        ):
            raise ValueError("固定回放需要相同周期、标的和精确来源版本")
        proof = replay_proof(settings, data, params)
        write_json(stage / "replay-inputs.json", {"inputs": proof})
    release_code = detect_code_revision(
        settings.backend_root, workspace=settings.workspace_root is not None
    )
    comparison = {
        "source_experiment_id": experiment_id,
        "reference_run_id": manifest.reference_run_id,
        "fixed_replay_run_id": manifest.fixed_replay_run_id,
        "run_sha256": records[0]["sha256"],
        "source_data": data,
        "source_code_revision": config["code_revision"],
        "release_code_revision": release_code,
        "declared_differences": manifest.reference_differences,
        "parameters": params,
        "portfolio": config["portfolio"],
        "execution": config["execution"],
        "cost": config["cost"],
        "research_specification": config.get("research_specification"),
    }
    pairs = {
        "源码": (config["code_revision"], release_code),
        "依赖": (
            source.get("uv_lock_sha256"),
            sha256_file(settings.backend_root / "uv.lock"),
        ),
        "插件": (
            (source.get("plugins") or {}).get("sha256"),
            (plugins or {}).get("sha256"),
        ),
        "标的": (sorted(symbols), sorted(manifest.symbols)),
        "周期": (
            params.get("frequency", data.get("frequency")),
            actual.get(
                "frequency",
                data.get("frequency") if manifest.fixed_replay_run_id else None,
            ),
        ),
        "资金基数": (
            config["portfolio"]["capital"],
            actual.get("capital", manifest.broker.parameters.get("initial_cash")),
        ),
        **{
            k: (params.get(k), actual.get(k)) for k in sorted(set(params) | set(actual))
        },
    }
    comparison["differences"] = {
        k: dict(backtest=a, deployment=b)
        for k, (a, b) in pairs.items()
        if a != b or (k in params) != (k in actual)
    }
    comparison["revalidation_required"] = bool(comparison["differences"])
    write_json(stage / "source-experiment-comparison.json", comparison)
    return {
        k: comparison[k]
        for k in ("run_sha256", "declared_differences", "revalidation_required")
    } | {"difference_keys": list(comparison["differences"])}
