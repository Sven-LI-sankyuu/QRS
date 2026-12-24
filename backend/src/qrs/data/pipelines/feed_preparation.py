"""执行配置显式登记的部署盘前准备命令，调度器只管理一次运行及其发布事实。"""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from qrs.config import Settings
from qrs.data.assets.feed_references import target_feed
from qrs.data.assets.index import DataIndex


def prepare_feed(
    settings: Settings,
    pipeline: dict[str, Any],
    target: str,
    config: dict[str, Any],
    *,
    pinned_parents: dict | None = None,
) -> dict[str, Any]:
    """验证声明的已审计依赖，完成一次准备后核对真实标准源版本。"""
    registry = DataIndex(settings)
    from .scheduler import parent_versions

    parents = (
        pinned_parents
        if pinned_parents is not None
        else parent_versions(settings, pipeline, target, config.get("dependencies", ()))
    )
    validate_parent_versions(settings, pipeline, target, parents, config)
    root = str(settings.backend_root.parent)
    command = [
        item.replace("{root}", root)
        .replace("{python}", sys.executable)
        .replace("{target}", target)
        for item in config["prepare_command"]
    ]
    result = subprocess.run(
        command,
        cwd=root,
        env={**os.environ, "QRS_PARENT_VERSIONS": json.dumps(parents)},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    print(result.stdout, end="", flush=True)
    if result.returncode:
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        reason = lines[-1] if lines else "准备进程未输出具体原因"
        raise RuntimeError(f"盘前准备退出 {result.returncode}：{reason}")
    validate_parent_versions(settings, pipeline, target, parents, config)
    if config.get("publish_before"):
        deadline = datetime.fromisoformat(config["publish_before"])
        if deadline.tzinfo is None or datetime.now(UTC) >= deadline:
            raise ValueError("盘前准备超过发布截止时间")
    row = target_feed(
        registry,
        pipeline["pipeline_id"],
        target,
        symbols=config.get("request", {}).get("query", {}).get("symbols", []),
    )
    return {
        "feed_id": pipeline["pipeline_id"],
        "feed_revision": row["revision"],
        "parent_versions": parents,
    }


def validate_parent_versions(settings, pipeline, target, parents, config):
    """调度启动、准备和验收共用父引用复核，保留原冻结身份。"""
    from .scheduler import parent_versions

    current = parent_versions(
        settings, pipeline, target, config.get("dependencies", ())
    )
    if set(parents) != set(current):
        raise ValueError("盘前准备期间依赖集合已换版")
    scopes = config.get("dependency_scopes", {})
    for feed, revision in parents.items():
        from qrs.data.assets.access import check_feed_access
        from qrs.data.research.input import frozen_feed_contract

        _, manifest = frozen_feed_contract(
            settings, f"{feed}@{revision}", require_research=False
        )
        check_feed_access(
            settings,
            feed,
            "derive",
            manifest=manifest,
            symbols=scopes.get(feed, {}).get("symbols", manifest["symbols"]),
        )
        if feed in scopes:
            before = dependency_snapshot(settings, feed, revision, scopes[feed], target)
            after = dependency_snapshot(
                settings, feed, current[feed], scopes[feed], target
            )
            if before != after:
                raise ValueError("盘前准备期间依赖范围已换版")
        elif revision != current[feed]:
            raise ValueError("盘前准备期间依赖已换版，缺少精确范围证据")


def dependency_snapshot(settings, feed, revision, scope, target):
    """核验完整依赖窗口；排名必须显式包含比较全集，空范围拒绝。"""
    import hashlib

    from qrs.data.assets.access import check_feed_access
    from qrs.data.assets.feed_read import read_feed_frame, scope_qualification
    from qrs.data.research.input import frozen_feed_contract

    if set(scope) != {"symbols", "start", "end_exclusive"}:
        raise ValueError("依赖范围须明确证券全集与完整回看窗口")
    start = scope["start"].replace("{target}", target)
    end = scope["end_exclusive"].replace(
        "{target_next}", str(datetime.fromisoformat(target).date() + timedelta(days=1))
    )
    definition, manifest = frozen_feed_contract(
        settings, f"{feed}@{revision}", require_research=False
    )
    symbols = manifest["symbols"] if scope["symbols"] is None else scope["symbols"]
    if (
        not isinstance(symbols, list)
        or not symbols
        or len(set(symbols)) != len(symbols)
    ):
        raise ValueError("依赖范围须指定非空且无重复的证券全集")
    check_feed_access(settings, feed, "derive", manifest=manifest, symbols=symbols)
    registry = DataIndex(settings)
    frame = read_feed_frame(
        registry,
        feed,
        revision,
        symbols=symbols,
        start=start,
        end_exclusive=end,
        fixed_membership=definition.frequency == "1d"
        and definition.data_kind in {"equity_bars", "index_bars"},
        require_research=False,
        include_history=True,
        allow_missing_symbols=scope["symbols"] is None
        and definition.data_kind not in {"equity_bars", "index_bars"},
    )
    qualification = scope_qualification(
        registry, manifest, frame, list(definition.key_columns)
    )
    payload = frame.sort_values([*definition.key_columns, "available_at"]).to_json(
        orient="split",
        index=False,
        date_format="iso",
        date_unit="ns",
        double_precision=15,
    )
    return hashlib.sha256(
        (payload + qualification.to_json(orient="split", date_unit="ns")).encode()
    ).hexdigest()
