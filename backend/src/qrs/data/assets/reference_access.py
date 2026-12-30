"""按精确来源引用核对原生资产及派生父链的当前用途许可。

原生来源使用 native:来源/数据集 作为工作区配置键，避免相同版本名跨数据集
混用。已能映射到标准源的原生资产同时受该标准源的撤权约束。派生值每次读取
都重新核对父版，内存列缓存和冻结实验不能延续已撤销的许可。
"""

from pathlib import Path

from .access import access_rule, check_feed_access
from .feed_evidence import evidence_json, feed_manifest, read_operation


def native_access_key(source_id, dataset_id):
    """原生精确数据集权限复用现有工作区配置，不增加独立权限库。"""
    return f"native:{source_id}/{dataset_id}"


def declared_parents(manifest, *, settings=None):
    """只展开已声明的父链字段，普通请求参数和来源网址不推定为血缘。"""
    parents = manifest.get("parents", {})
    if not isinstance(parents, dict):
        raise ValueError("派生父版本须为具名映射")
    result = list(parents.values())
    if manifest.get("parent_revision") and manifest.get("source_id") != "data_feed":
        result.append(
            dict(
                source_id=manifest["source_id"],
                dataset_id=manifest.get("parent_dataset_id") or manifest["dataset_id"],
                revision=manifest["parent_revision"],
                manifest_sha256=manifest.get("parent_manifest_sha256"),
            )
        )
    if manifest.get("data"):
        result.append(manifest["data"])
        if manifest["data"].get("benchmark"):
            result.append(manifest["data"]["benchmark"])
    for field in ("auxiliary_inputs", "auxiliary_fred"):
        if manifest.get(field):
            result.append(manifest[field])
    panel = manifest.get("pit_panel") or {}
    panel_symbols = panel.get("symbols")
    if (
        panel
        and panel_symbols is None
        and panel.get("universe")
        and settings is not None
    ):
        from qrs.data.universe.pit import load_universe

        identity, revision = panel["universe"].split("@")
        members = load_universe(settings, identity, revision).members
        selected = members
        if panel.get("start") and panel.get("end_exclusive"):
            beginning = selected.effective_from.astype(str).str[:10]
            ending = selected.effective_to.astype(str).str[:10]
            selected = selected.loc[
                beginning.lt(str(panel["end_exclusive"]))
                & (selected.effective_to.isna() | ending.ge(str(panel["start"])))
            ]
        panel_symbols = sorted(selected.symbol.unique())

    for field in (
        "price_feed",
        "financial_feed",
        "margin_feed",
        "industry_feed",
        "security_master_feed",
        "macro_feed",
        "benchmark_feed",
    ):
        if panel.get(field):
            identity, revision = panel[field].split("@")
            daily = field in {"price_feed", "benchmark_feed"}
            result.append(
                dict(
                    source_id="data_feed",
                    dataset_id=identity,
                    revision=revision,
                    symbols=panel_symbols
                    if panel[field] == panel.get("price_feed")
                    else None,
                    start=panel.get("start") if daily else None,
                    end_exclusive=panel.get("end_exclusive") if daily else None,
                    history=True,
                )
            )
    return result


def _path(settings, source_id, dataset_id, revision):
    """校验精确路径并拒绝目录穿越，不进入来源解析器。"""
    if any(
        Path(value).name != value or value in {"", ".", ".."}
        for value in (source_id, dataset_id, revision)
    ):
        raise ValueError("数据引用必须是精确单层身份")
    return (
        settings.data_sources_root
        / source_id
        / "datasets"
        / dataset_id
        / "revisions"
        / revision
    )


@read_operation
def check_dataset_access(
    settings,
    source_id,
    dataset_id,
    revision,
    operation="read",
    *,
    symbols=None,
    history=True,
    start=None,
    end_exclusive=None,
    _visited=(),
):
    """正式读取与派生共用当前许可；父链缺失、循环和摘要变化明确失败。"""
    identity = (source_id, dataset_id, revision)
    if identity in _visited:
        raise ValueError("数据权限父链出现循环")
    if source_id == "data_feed":
        from .feed_index import feed_version
        from .index import ReadonlyDataIndex

        row = feed_version(ReadonlyDataIndex(settings), dataset_id, revision)
        manifest = feed_manifest(row)
        operations = ("read", "derive") if operation == "derive" else (operation,)
        for current in operations:
            check_feed_access(
                settings,
                dataset_id,
                current,
                manifest=manifest,
                symbols=manifest["symbols"] if symbols is None else symbols,
                history=history,
                start=start,
                end_exclusive=end_exclusive,
            )
        return manifest
    path = _path(settings, source_id, dataset_id, revision)
    manifest = evidence_json(path / "manifest.json")
    if any(
        manifest.get(key) != value
        for key, value in zip(
            ("source_id", "dataset_id", "revision"), identity, strict=True
        )
    ):
        raise ValueError("原生版本清单与精确引用不符")
    report_path = path / "quality_report.json"
    if report_path.exists():
        report = evidence_json(report_path)
        if report.get("manifest_sha256"):
            evidence_json(path / "manifest.json", report["manifest_sha256"])
    key = native_access_key(source_id, dataset_id)
    grant = access_rule(settings, key).legacy_grants.get(revision)
    if grant and grant.manifest_sha256:
        evidence_json(path / "manifest.json", grant.manifest_sha256)
    requested = symbols if symbols is not None else manifest.get("symbols")
    operations = ("read", "derive") if operation == "derive" else (operation,)
    for rule_key in (key,):
        rule = access_rule(settings, rule_key)
        if rule.symbols is not None and requested is None:
            raise PermissionError("原生完整表缺少可核验的限定标的范围")
        for current in operations:
            check_feed_access(
                settings,
                rule_key,
                current,
                manifest={k: v for k, v in manifest.items() if k != "parent_revision"},
                symbols=requested,
            )
    from .feed_index import classify_dataset

    mapped, _ = classify_dataset(manifest)
    if mapped:
        rule = access_rule(settings, mapped)
        if rule.symbols is not None and requested is None:
            raise PermissionError("原生版本未提供当前限定授权所需的标的范围")
        for current in operations:
            check_feed_access(settings, mapped, current, symbols=requested)
    for parent in declared_parents(manifest, settings=settings):
        if (
            not isinstance(parent, dict)
            or not {"source_id", "dataset_id", "revision"} <= parent.keys()
        ):
            raise ValueError("派生父引用缺少精确身份")
        source, dataset, rev = (
            parent[name] for name in ("source_id", "dataset_id", "revision")
        )
        parent_manifest = check_dataset_access(
            settings,
            source,
            dataset,
            rev,
            "derive",
            symbols=parent.get("symbols"),
            history=parent.get("history", True),
            start=parent.get("start"),
            end_exclusive=parent.get("end_exclusive"),
            _visited=(*_visited, identity),
        )
        if parent.get("manifest_sha256"):
            parent_path = (
                _path(settings, source, dataset, rev) if source != "data_feed" else None
            )
            if parent_path is not None:
                evidence_json(parent_path / "manifest.json", parent["manifest_sha256"])
        if parent_manifest.get("revision") != rev:
            raise ValueError("派生父版身份不符")
    return manifest


def check_input_access(settings, inputs):
    """读取冻结配置中的精确依赖，不解析最新版本也不下载数据。"""
    for parent in declared_parents(inputs, settings=settings):
        check_dataset_access(
            settings,
            parent["source_id"],
            parent["dataset_id"],
            parent["revision"],
            "derive",
            symbols=parent.get("symbols"),
            history=parent.get("history", True),
            start=parent.get("start"),
            end_exclusive=parent.get("end_exclusive"),
        )
    specification = inputs.get("research_specification") or inputs
    for factor in [
        *specification.get("factors", []),
        *specification.get("combinations", []),
    ]:
        ref = factor.get("values_ref")
        if ref:
            check_dataset_access(
                settings, ref["source_id"], ref["dataset_id"], ref["revision"], "derive"
            )


def check_run_access(settings, run_path):
    """派生报告与表格每次请求都重查来源许可，包括同请求内的报告缓存。"""
    from qrs.io import read_yaml

    record = read_yaml(run_path / "run.yaml")
    inputs = record["resolved_config"]
    data = inputs.get("data", {})
    if data.get("source_id") == "external" and data.get("engine_id") == inputs.get(
        "engine"
    ):
        # 外部账户的标准包摘要在 Run 工件中核验。其余数据父链照常查权。
        from .contracts import ExternalDatasetRef

        ExternalDatasetRef.model_validate(data)
        inputs = {k: v for k, v in inputs.items() if k != "data"}
        metrics = run_path / "factor_metrics.json"
        if metrics.is_file():
            factor_data = evidence_json(metrics).get("factor_data")
            if factor_data:
                inputs["data"] = factor_data
    check_input_access(settings, inputs)
