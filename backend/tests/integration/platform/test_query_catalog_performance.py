"""以空工作区和真实索引核对空策略聚合、目录传输与访问范围缓存。"""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from support.paths import BACKEND_ROOT

from qrs.api.app import create_app
from qrs.api.queries import QueryService
from qrs.api.queries.catalog_identity import catalog_identity
from qrs.config import Settings
from qrs.experiment.definition.index import Registry
from qrs.factor.definition.registry import FACTORS


def test_configuration_cache_preserves_identity_and_caller_isolation(tmp_path):
    """同长度原地更新立即生效，调用者修改和损坏配置均不污染缓存。"""
    import os

    from qrs.io import read_yaml_cached

    path = tmp_path / "config.yaml"
    path.write_text("feeds: {value: one}\n")
    first = read_yaml_cached(path)
    first["feeds"]["value"] = "caller"
    assert read_yaml_cached(path)["feeds"]["value"] == "one"
    previous = path.stat()
    path.write_text("feeds: {value: two}\n")
    # 粗粒度文件系统可能把快速写入记在同一时钟刻度，显式建立新文件身份。
    os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000_000))
    assert read_yaml_cached(path)["feeds"]["value"] == "two"
    path.write_text("- invalid-top-level\n")
    for _ in range(2):
        with pytest.raises(TypeError, match="YAML 顶层"):
            read_yaml_cached(path)


def test_configuration_cache_rechecks_content_on_same_tick(tmp_path, monkeypatch):
    """模拟文件系统在一个时钟刻度内连续收到同长度改写。"""
    from qrs import io

    path = tmp_path / "same-tick.yaml"
    path.write_text("feeds: {value: one}\n")
    identity = io.file_identity(path)
    monkeypatch.setattr(io, "file_identity", lambda _: identity)
    assert io.read_yaml_cached(path)["feeds"]["value"] == "one"
    path.write_text("feeds: {value: two}\n")
    assert io.read_yaml_cached(path)["feeds"]["value"] == "two"
    path.write_text("- invalid-top-level\n")
    with pytest.raises(TypeError, match="YAML 顶层"):
        io.read_yaml_cached(path)


def test_strategy_catalog_cache_rechecks_changed_files(tmp_path):
    """源码摘要错误及时拒绝，参数描述副本不会反向改写目录。"""
    from pathlib import Path

    from qrs.io import file_identity, read_json, write_json
    from qrs.strategy.definition import registry

    source = Path(registry.__file__)
    path = tmp_path / "catalog.json"
    payload = read_json(source.with_name("catalog.json"))
    write_json(path, payload)
    assert (
        registry._catalog_version(path, file_identity(path), file_identity(source))
        == payload
    )
    write_json(path, {**payload, "registry_sha256": "0" * 64})
    with pytest.raises(ValueError, match="策略目录与源码不一致"):
        registry._catalog_version(path, file_identity(path), file_identity(source))
    _, schema = registry.strategy_descriptor("multi_factor_rank")
    schema["properties"].clear()
    assert registry.strategy_descriptor("multi_factor_rank")[1]["properties"]


def test_registration_cache_rechecks_manifest_and_isolates_callers(tmp_path):
    """命中后仍拒绝原件改写，字段筛选和调用者修改不影响登记内容。"""
    import hashlib
    import json
    from types import SimpleNamespace

    from qrs.io import write_json
    from qrs.storage.workspace_sources import records, registration_versions

    settings = SimpleNamespace(storage_root=tmp_path)
    plugin = dict(
        name="sample", group="qrs.factor_plugins", parameter_schema={"value": 1}
    )
    manifest = dict(plugins=[plugin], files={})
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    path = tmp_path / "plugin_snapshots" / digest / "manifest.json"
    write_json(path, manifest)
    pointer = tmp_path / "factors/registrations/sample/current.json"
    write_json(pointer, dict(snapshot=digest, plugin=plugin))
    first = records(settings, "qrs.factor_plugins")
    first["sample"]["plugin"]["parameter_schema"]["value"] = 2
    assert records(settings, "qrs.factor_plugins")["sample"]["plugin"] == plugin
    assert registration_versions(settings, "qrs.factor_plugins") == (
        ("sample", digest),
    )
    write_json(path, dict(plugins=[plugin], files={"changed": "invalid"}))
    for read in (records, registration_versions):
        with pytest.raises(ValueError, match="冻结快照不一致"):
            read(settings, "qrs.factor_plugins")
    assert records(settings, "qrs.factor_plugins", names={"other"}) == {}


def test_native_strategy_descriptor_uses_registered_schema_without_plugins(
    tmp_path, monkeypatch
):
    """只读查询保留完整参数并拒绝插件枚举，定义变化使参数缓存失效。"""
    from qrs.io import write_json
    from qrs.strategy.definition import registry
    from qrs.strategy.definition.mt5 import Mt5Registration

    definition = registry.strategy_descriptor("dual_moving_average")[0].model_dump(
        mode="json"
    )
    definition.update(strategy_id="native_sample", backtest_engines=["mt5"])
    native = Mt5Registration.model_validate(
        dict(
            definition=definition,
            program="Sample",
            parameters={
                "Window": dict(name="window", kind="int", description="窗口长度")
            },
        )
    )
    settings = Settings(BACKEND_ROOT, tmp_path)
    path = tmp_path / "mt5_strategies.json"
    write_json(path, dict(strategies=[native.model_dump(mode="json")]))

    def forbid_plugins(*args, **kwargs):
        """当前本地描述查询不依赖已安装插件发现或执行。"""
        raise AssertionError("读取原生策略时枚举了插件")

    monkeypatch.setattr("qrs.plugins.plugin_entries", forbid_plugins)
    actual, schema = registry.strategy_descriptor("native_sample", settings)
    assert actual == native.definition
    assert schema == native.registration()[2].model_json_schema()
    schema["properties"].clear()
    assert registry.strategy_descriptor("native_sample", settings)[1]["properties"]
    native.parameters["Window"].description = "更新窗口说明"
    write_json(path, dict(strategies=[native.model_dump(mode="json")]))
    assert (
        registry.strategy_descriptor("native_sample", settings)[1]["properties"][
            "window"
        ]["description"]
        == "更新窗口说明"
    )


@pytest.fixture
def catalog_service(tmp_path):
    """实际创建独立数据库，不读取贡献者工作区。"""
    settings = Settings(BACKEND_ROOT, tmp_path / "storage")
    settings.ensure_directories()
    registry = Registry(settings)
    return settings, registry, QueryService(settings, registry)


def test_null_strategy_progress_and_historical_lookup(catalog_service, monkeypatch):
    """独立因子实验保留空归属，历史策略单独解析且聚合不会混入空键。"""
    settings, registry, query = catalog_service
    with registry._connect() as connection:
        for identity, strategy in [
            ("factor-only", None),
            ("past-study", "retired-strategy"),
        ]:
            connection.execute(
                "INSERT INTO experiments "
                "(experiment_id,strategy_id,name,created_at,path) VALUES (?,?,?,?,?)",
                (
                    identity,
                    strategy,
                    identity,
                    "2026-01-01T00:00:00+00:00",
                    str(settings.storage_root / identity),
                ),
            )
            connection.execute(
                "INSERT INTO runs "
                "(run_id,experiment_id,strategy_id,status,created_at,path) "
                "VALUES (?,?,?,?,?,?)",
                (
                    "run-" + identity,
                    identity,
                    strategy,
                    "completed",
                    "2026-01-01T00:00:00+00:00",
                    str(settings.storage_root / identity),
                ),
            )
    assert None not in registry.strategy_progress()
    assert registry.strategy_progress()["retired-strategy"]["completed_run_count"] == 1
    seen = []

    def historical(identities):
        """记录实际进入历史描述读取的身份集合。"""
        seen.append(identities)
        return {}

    monkeypatch.setattr(query, "_historical_descriptors", historical)
    original = registry.strategy_progress()
    monkeypatch.setattr(registry, "strategy_progress", lambda: original | {None: {}})
    assert query.strategies()
    assert seen == [{"retired-strategy"}]
    assert (
        registry._rows(
            "SELECT strategy_id FROM experiments WHERE experiment_id=?",
            ("factor-only",),
        )[0]["strategy_id"]
        is None
    )


def test_catalog_compression_conditionals_and_detail(catalog_service):
    """目录瘦身保留详情出处，条件命中无正文且公开入口不接受工作区缓存。"""
    settings, registry, query = catalog_service
    client = TestClient(create_app(settings))
    response = client.get("/api/factors", headers={"Accept-Encoding": "gzip"})
    assert (
        response.status_code == 200 and response.headers["content-encoding"] == "gzip"
    )
    assert response.headers["cache-control"] == "private, no-cache"
    assert all(
        set(row["source_metadata"]) <= {"catalog", "language", "execution_backends"}
        for row in response.json()
    )
    definition = next(
        item.definition
        for item in FACTORS.values()
        if set(item.definition.source_metadata)
        - {"catalog", "language", "execution_backends"}
    )
    detail = client.get("/api/factors/" + definition.factor_id)
    assert (
        detail.status_code == 200
        and detail.json()["source_metadata"] == definition.source_metadata
    )
    etag = response.headers["etag"]
    second = client.get("/api/factors", headers={"If-None-Match": etag})
    assert second.status_code == 304 and second.content == b""
    filtered = client.get(
        "/api/factors?search=unknown-catalog-item", headers={"If-None-Match": etag}
    )
    assert filtered.status_code == 200 and filtered.json() == []
    with registry._connect() as connection:
        connection.execute("CREATE TABLE cache_invalidation_probe (value TEXT)")
    assert (
        client.get("/api/factors", headers={"If-None-Match": etag}).status_code == 200
    )
    public = client.get(
        "/api/factors", headers={"X-Quant-Reader": "public", "If-None-Match": etag}
    )
    assert public.status_code != 304
    assert public.headers.get("cache-control") == "private, no-store"


def test_overview_cache_includes_factor_definition_version(
    catalog_service, monkeypatch
):
    """缓存重复读取命中，单独更新和撤下因子也会改变目录身份。"""
    settings, _, query = catalog_service
    first = query._overview_index(8)
    assert query._overview_index(8) is first
    identity = catalog_identity(settings)
    key, registration = next(iter(FACTORS.items()))
    updated = replace(
        registration,
        definition=registration.definition.model_copy(
            update={"name": "独立更新后的因子"}
        ),
    )
    monkeypatch.setitem(FACTORS, key, updated)
    assert catalog_identity(settings) != identity
    assert query._overview_index(8) is not first
    monkeypatch.delitem(FACTORS, key)
    assert all(row.factor_id != key for row in query._overview_index(8)[1])


def test_feed_freshness_cache_tracks_exact_manifest(tmp_path):
    """同一版本复用小汇总，原路径被原子替换后立即反映新事实。"""
    from qrs.data.assets.feed_evidence import evidence_json, read_operation
    from qrs.data.query.data_feeds import _freshness_summary
    from qrs.io import write_json

    @read_operation
    def summary():
        """缓存身份属于证据，不缓存授权过滤之后的结果。"""
        manifest = evidence_json(path)
        assert evidence_json(path) is manifest
        return _freshness_summary(manifest["symbol_freshness"])

    path = tmp_path / "manifest.json"
    write_json(
        path,
        {
            "symbol_freshness": {
                "A": dict(status="current", lag_sessions=0, provider_used="synthetic")
            }
        },
    )
    first = summary()
    assert first == dict(
        current=1, deferred=0, max_lag_sessions=0, providers=["synthetic"]
    )
    write_json(
        path,
        {
            "symbol_freshness": {
                "A": dict(status="deferred", lag_sessions=2, provider_used="synthetic")
            }
        },
    )
    assert summary() == dict(
        current=0, deferred=1, max_lag_sessions=2, providers=["synthetic"]
    )


@pytest.mark.parametrize("options", [{"summary_only": True}, {"local": False}])
def test_overview_preview_never_reads_operational_state(
    catalog_service, monkeypatch, options
):
    """首页摘要与受限入口不等待账户、运维和数据扫描，缺失状态保留未知。"""
    _, _, query = catalog_service

    def forbidden(*args, **kwargs):
        """调用耗时运行查询就失败，耗时波动不影响此回归。"""
        pytest.fail("首屏摘要读了运行状态")

    monkeypatch.setattr(query.deployment_query, "summaries", forbidden)
    monkeypatch.setattr("qrs.ops.query.ops_alerts", forbidden)
    monkeypatch.setattr("qrs.data.query.data_status.asset_health", forbidden)
    result = query.overview(**options)
    assert result["errors"] == {}
    assert result["counts"]["strategies"] is not None
    assert result["deployments"] == result["alerts"] == []
    assert result["infrastructure"]["data_jobs"] is None
    for field in ("active_live", "active_paper", "deployment_issues", "research_feeds"):
        assert result["counts"][field] is None
