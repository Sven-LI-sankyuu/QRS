"""在现有工作区配置中分别核对获取、读取和派生权限及来源停用决定。

数据口径保持稳定；每次出网、发布和读取重新检查配置。共享必须显式选择
相同授权范围，默认使用工作区身份隔离。原始版本与原审计始终只读。
"""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from qrs.io import file_identity, read_json, read_yaml

_current_acquisition = ContextVar("feed_acquisition", default=())
_checking_sources = ContextVar("feed_parent_permissions", default=())


class LegacyUsageGrant(BaseModel):
    """一份旧版本的已核实用途；读取许可默认不包含派生。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    evidence: str = Field(min_length=1)
    manifest_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    read: bool = True
    derive: bool = False


class FeedAccessRule(BaseModel):
    """一个工作区对一项来源能力的当前授权，不参与业务合同摘要。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    acquire: bool = True
    read: bool = True
    derive: bool = True
    share_scope: str | None = Field(default=None, min_length=1)
    symbols: list[str] | None = None
    legacy_grants: dict[str, LegacyUsageGrant] = Field(default_factory=dict)


@lru_cache(maxsize=32)
def _access_rules(path, identity):
    """仅缓存同一文件身份的解析结果，配置变化立即失效。"""
    config = read_yaml(path)
    if not isinstance(config, dict) or set(config) != {"feeds"}:
        raise ValueError("数据授权配置须仅包含 feeds 映射")
    if not isinstance(config["feeds"], dict):
        raise ValueError("数据授权 feeds 须为映射")
    rules = {
        feed: FeedAccessRule.model_validate(rule)
        for feed, rule in config["feeds"].items()
    }
    if file_identity(path) != identity:
        raise ValueError("数据授权在读取期间发生变化，请重新查询")
    return rules


def access_rule(settings, feed_id):
    """每次核对当前配置身份，未知字段与空配置明确失败。"""
    path = settings.config_root / "data/access.yaml"
    from .feed_evidence import track_authorization

    identity = track_authorization(path)
    if identity is None:
        return FeedAccessRule()
    return _access_rules(path, identity).get(feed_id, FeedAccessRule())


def _data_owner(settings):
    """旧数据的范围按原工作区名生成。改名只做路径映射，访问权限仍取当前配置。"""
    from .feed_evidence import track_authorization

    owner = (settings.workspace_root or settings.backend_root).resolve()
    path = settings.storage_root / "data_workspaces.json"
    identity = track_authorization(path)
    if identity is None:
        return owner
    return _workspace_names(path, identity).get(owner, owner)


@lru_cache(maxsize=32)
def _workspace_names(path, identity):
    """按现名反查历史数据归属，避免同一名称对应多份不同的历史。"""
    names = {}
    for origin, record in read_json(path).items():
        current = Path(record["destination"])
        if current in names:
            raise ValueError("同一工作区名称对应多份数据归属")
        names[current] = Path(origin)
    return names


def authorization_scope(settings, feed_id):
    """默认按工作区隔离，只有显式共同授权才共用发布和原件。"""
    return _scope(access_rule(settings, feed_id), _data_owner(settings))


def _scope(rule, owner):
    """同一归属规则用于版本和作业，工作区路径由调用方解析。"""
    if rule.share_scope:
        return "shared:" + rule.share_scope
    return "workspace:" + sha256(str(owner).encode()).hexdigest()


def run_access_key(dataset_key, source_id, pipeline_id, metadata):
    """由作业的正式来源身份选择许可键，不解析错误正文猜测证券。"""
    if metadata.get("feed_id"):
        return metadata["feed_id"]
    if dataset_key.startswith("feed:"):
        return dataset_key[5:]
    from .feeds import PIPELINE_FEEDS

    if pipeline_id in PIPELINE_FEEDS:
        if pipeline_id == "cn" and source_id == "yahoo_finance":
            return "market_watch.cn.1d"
        return PIPELINE_FEEDS[pipeline_id]
    dataset = dataset_key.split(":", 1)[-1]
    return f"native:{source_id}/{dataset}"


def install_run_visibility(connection, settings, *, feed_id=None):
    """在计数、最近记录和分页之前核对作业归属与完整证券范围。"""

    # 一个查询的目录归属固定。许可改变时由最外层读取在交付前拒绝整批结果。
    owner = (settings.workspace_root or settings.backend_root).resolve()
    local = settings.storage_root.resolve().is_relative_to(owner)
    data_owner = _data_owner(settings)

    def permitted(raw, source, dataset, pipeline, revision):
        """只使用已冻结的作业范围；证据不足的共享作业不对受限用户展示。"""
        metadata = json.loads(raw)
        key = feed_id or run_access_key(dataset, source, pipeline, metadata)
        rule = access_rule(settings, key)
        if not rule.read:
            return False
        recorded = metadata.get("authorization_scope")
        if recorded is not None:
            if recorded != _scope(rule, data_owner):
                return False
        elif not local:
            grant = rule.legacy_grants.get(revision)
            if not grant or not grant.read:
                return False
        if rule.symbols is not None:
            scope = metadata.get("scope")
            symbols = scope.get("symbols") if isinstance(scope, dict) else None
            if symbols is None or not set(symbols) <= set(rule.symbols):
                return False
        return True

    connection.create_function("qrs_run_visible", 5, permitted)
    return (
        "qrs_run_visible(metadata_json,source_id,dataset_key,pipeline_id,"
        "published_revision)"
    )


def check_feed_access(
    settings,
    feed_id,
    operation,
    *,
    manifest=None,
    symbols=None,
    all_symbols=False,
    dependencies=True,
    start=None,
    end_exclusive=None,
    history=False,
    _visited=(),
):
    """执行当前操作前核对权限；只停新取时仍可读取获准旧版。"""
    if operation not in {"acquire", "read", "derive"}:
        raise ValueError("未知数据授权操作")
    rule = access_rule(settings, feed_id)
    if not getattr(rule, operation):
        raise PermissionError(f"数据{operation}权限已撤销：{feed_id}")
    if operation == "acquire":
        if all_symbols and rule.symbols is not None:
            raise PermissionError(f"完整来源批次超出限定标的授权：{feed_id}")
        from qrs.data.pipelines.ops_store import DataOpsStore

        decision = DataOpsStore(settings, initialize=False).source_decision(feed_id)
        if decision and decision["state"] in {"suspended", "retired"}:
            raise PermissionError(
                f"来源已{decision['state']}：{feed_id}，{decision['reason']}"
            )
    if (
        symbols is not None
        and rule.symbols is not None
        and not set(symbols) <= set(rule.symbols)
    ):
        raise PermissionError(f"请求标的超出当前授权：{feed_id}")
    if manifest is not None:
        recorded = manifest.get("authorization_scope")
        if recorded is None:
            owner = (settings.workspace_root or settings.backend_root).resolve()
            grant = rule.legacy_grants.get(manifest.get("revision"))
            if grant is not None:
                if operation != "acquire" and not getattr(grant, operation):
                    raise PermissionError(f"旧版本{operation}用途未获准：{feed_id}")
            if grant is None and not settings.storage_root.resolve().is_relative_to(
                owner
            ):
                raise PermissionError("旧版本缺少共享授权证据，须显式迁移后使用")
        elif recorded != authorization_scope(settings, feed_id):
            raise PermissionError(f"版本属于其他授权范围：{feed_id}")
        if dependencies and operation in {"read", "derive"}:
            _check_source_permissions(
                settings,
                feed_id,
                manifest,
                operation=operation,
                symbols=symbols,
                start=start,
                end_exclusive=end_exclusive,
                history=history,
            )
        if (
            dependencies
            and not manifest.get("fact_batches")
            and manifest.get("parent_revision")
            and operation in {"read", "derive"}
        ):
            from qrs.data.assets.index import ReadonlyDataIndex
            from qrs.io import sha256_file

            revision = manifest["revision"]
            if revision in _visited:
                raise ValueError("数据版本父链出现循环")
            parents = ReadonlyDataIndex(settings)._rows(
                "SELECT path,manifest_sha256,storage_kind FROM feed_revisions "
                "WHERE feed_id=? AND revision=?",
                (feed_id, manifest["parent_revision"]),
            )
            if len(parents) != 1:
                raise ValueError("数据父版缺失或不唯一")
            parent_path = Path(parents[0]["path"]) / "manifest.json"
            if sha256_file(parent_path) != parents[0]["manifest_sha256"]:
                raise ValueError("数据父版清单摘要不一致")
            if parents[0]["storage_kind"] != "partitioned":
                # 首次标准化版本可引用旧出处；其内容已固化，读取不进入旧格式。
                return rule
            parent = read_json(parent_path)
            if symbols is None or set(symbols).intersection(parent["symbols"]):
                check_feed_access(
                    settings,
                    feed_id,
                    operation,
                    manifest=parent,
                    symbols=symbols,
                    _visited=(*_visited, revision),
                )
    return rule


def grant_legacy_reference(settings, reference, evidence, *, derive=False):
    """按已核实范围登记旧版读取和可选派生许可，不修改其他版本。"""

    from qrs.data.assets.index import DataIndex
    from qrs.io import sha256_file, write_yaml
    from qrs.storage.locking import exclusive_lock

    if not evidence.strip() or reference.count("@") != 1:
        raise ValueError("旧版授权须指定精确引用和归属证据")
    feed_id, revision = reference.split("@")
    if feed_id.startswith("native:"):
        from .reference_access import _path

        source, dataset = feed_id.removeprefix("native:").split("/")
        path = _path(settings, source, dataset, revision) / "manifest.json"
        native = read_json(path)
        if (
            native.get("source_id"),
            native.get("dataset_id"),
            native.get("revision"),
        ) != (source, dataset, revision):
            raise ValueError("原生旧版清单与精确引用不符")
        rows = [{"manifest_sha256": sha256_file(path)}]
    else:
        rows = DataIndex(settings)._rows(
            "SELECT * FROM feed_revisions WHERE feed_id=? AND revision=?",
            (feed_id, revision),
        )
        if not rows:
            raise ValueError("旧版引用不存在")
        path = Path(rows[0]["path"]) / "manifest.json"
    manifest = read_json(path)
    if (
        sha256_file(path) != rows[0]["manifest_sha256"]
        or manifest.get("authorization_scope") is not None
    ):
        raise ValueError("旧版清单损坏或已经绑定其他授权范围")
    config_path = settings.config_root / "data/access.yaml"
    with exclusive_lock(settings.runtime_root / "data-access.lock", wait=True):
        config = read_yaml(config_path) if config_path.exists() else {"feeds": {}}
        current = dict(config["feeds"].get(feed_id, {}))
        grants = dict(current.get("legacy_grants", {}))
        grants[revision] = LegacyUsageGrant(
            evidence=evidence.strip(), derive=derive, manifest_sha256=sha256_file(path)
        ).model_dump(exclude_none=True)
        current["legacy_grants"] = grants
        FeedAccessRule.model_validate(current)
        config["feeds"][feed_id] = current
        write_yaml(config_path, config)
    return {"reference": reference, "scope": authorization_scope(settings, feed_id)}


@contextmanager
def acquisition_scope(settings, feed_id, symbols, *, all_symbols=False):
    """将单次明确获取需求传递到限流、重试与每个实际请求。"""
    check_feed_access(
        settings, feed_id, "acquire", symbols=symbols, all_symbols=all_symbols
    )
    token = _current_acquisition.set(
        (*_current_acquisition.get(), (settings, feed_id, symbols, all_symbols))
    )
    try:
        yield
    finally:
        _current_acquisition.reset(token)


def check_current_acquisition():
    """等待结束后重读停用决定，禁止继续翻页或重试。"""
    for settings, feed_id, symbols, all_symbols in _current_acquisition.get():
        check_feed_access(
            settings, feed_id, "acquire", symbols=symbols, all_symbols=all_symbols
        )


def _check_source_permissions(
    settings,
    feed_id,
    manifest,
    *,
    operation="read",
    symbols=None,
    start=None,
    end_exclusive=None,
    history=False,
):
    """标准化子版沿显式原生父引用复核，来源网址和普通原件记录不推定为父版。"""
    from .reference_access import check_dataset_access

    publication = manifest.get("revision")
    if publication is None:
        publication = sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    identity = (feed_id, publication)
    if identity in _checking_sources.get():
        raise ValueError("标准源与派生资产的权限父链出现循环")
    token = _checking_sources.set((*_checking_sources.get(), identity))
    try:
        if manifest.get("fact_batches"):
            from .feed_batches import (
                dependency_evidence,
                matching_entries,
                partition_bounds,
            )
            from .feeds import get_feed

            definition = get_feed(feed_id, settings)
            root = settings.storage_root / "data_feeds" / feed_id
            lower, upper = partition_bounds(definition, start, end_exclusive)
            seen = set()
            for entry in matching_entries(
                manifest, symbols=symbols, start=lower, end=upper, history=history
            ):
                for key, metadata in dependency_evidence(
                    root,
                    entry,
                    symbols=symbols,
                    start=lower,
                    end=upper,
                ):
                    if key in seen:
                        continue
                    seen.add(key)
                    check_feed_access(
                        settings, feed_id, operation, manifest=metadata, symbols=symbols
                    )
            return
        for parent in manifest.get("source_refs", []):
            if "acquisition" in parent:
                from datetime import date

                from .feeds import get_feed

                if (
                    parent.get("dataset_id") != feed_id
                    or parent.get("source_id") != get_feed(feed_id, settings).provider
                    or date.fromisoformat(parent["revision"]).isoformat()
                    != parent["revision"]
                ):
                    raise ValueError("来源批次凭据与标准源身份不符")
                continue
            if {"source_id", "dataset_id", "revision"} <= parent.keys():
                check_dataset_access(
                    settings,
                    parent["source_id"],
                    parent["dataset_id"],
                    parent["revision"],
                    "derive",
                    symbols=parent.get("symbols"),
                    start=parent.get("start"),
                    end_exclusive=parent.get("end_exclusive"),
                    history=parent.get("history", True),
                )
    finally:
        _checking_sources.reset(token)


def visible_symbols(settings, feed_id, manifest):
    """目录和默认预览只枚举当前获准主体，空交集仍保留已发布身份。"""
    rule = access_rule(settings, feed_id)
    return sorted(
        set(manifest["symbols"])
        if rule.symbols is None
        else set(manifest["symbols"]).intersection(rule.symbols)
    )


def manifest_view(settings, manifest):
    """已发布身份保持稳定，主体与行数只投影当前获准范围。"""
    selected = visible_symbols(settings, manifest["feed_id"], manifest)
    if selected == sorted(manifest["symbols"]):
        return dict(manifest)
    import pandas as pd

    from .feed_batches import matching_entries, partition_frame

    result = dict(manifest)
    result["symbols"] = selected
    result["subject_count"] = len(selected)
    result["symbol_freshness"] = {
        key: value
        for key, value in manifest.get("symbol_freshness", {}).items()
        if key in selected
    }
    root = settings.storage_root / "data_feeds" / manifest["feed_id"]
    total = 0
    ranges = []
    grades = []
    for entry in matching_entries(manifest, symbols=selected):
        # 只解码键列计数，业务值在预览和正式读取时另核许可。
        frame = partition_frame(
            root,
            entry,
            symbols=selected,
            columns=entry.get("key_columns", ["symbol", "timestamp"]),
        )
        total += len(frame)
        if not frame.empty:
            grades.append(entry.get("eligibility", manifest["eligibility"]))
        ranges.extend(
            entry["symbol_ranges"][symbol]
            for symbol in selected
            if symbol in entry["symbol_ranges"]
        )
    result["row_count"] = total
    result["eligibility"] = min(
        grades,
        key={"none": 0, "exploration": 1, "research": 2}.get,
        default="none",
    )
    if ranges:
        result["start"] = min(item["first"] for item in ranges)
        result["end_exclusive"] = str(
            pd.Timestamp(max(item["last"] for item in ranges)).date()
            + pd.Timedelta(days=1)
        )
    return result
