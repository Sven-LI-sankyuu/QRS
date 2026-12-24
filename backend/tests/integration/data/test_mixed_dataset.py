"""验证跨频 Dataset 的质量等级、内容哈希和具名表读取合同。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from qrs.api.queries import QueryService
from qrs.config import Settings
from qrs.data.assets.access import authorization_scope
from qrs.data.assets.contracts import CrossFrequencyDatasetRef
from qrs.data.research.mixed import (
    MixedDataContract,
    load_mixed_dataset,
    mixed_input_batch,
    validate_mixed_dataset_ref,
)
from qrs.experiment.definition.index import Registry
from qrs.experiment.definition.service import register_experiment
from qrs.io import read_json, sha256_file, write_json, write_yaml
from qrs.strategy.definition.registry import STRATEGIES, get_strategy

FIVE_MINUTE_FILES = frozenset({"five_minute_bars.parquet", "session_coverage.parquet"})
ONE_MINUTE_FILES = frozenset({"one_minute_bars.parquet", "event_context.parquet"})


@pytest.fixture(autouse=True)
def contract_plugins(monkeypatch):
    """在隔离工作区登记两个频率合同及可使用跨频数据的策略。"""
    contracts = {
        "five_minute_v1": MixedDataContract(
            "cross_frequency_bars",
            frozenset({"fixture-1"}),
            FIVE_MINUTE_FILES,
            "first_five_bar",
            "last_five_bar",
        ),
        "one_minute_v1": MixedDataContract(
            "cross_frequency_bars",
            frozenset({"fixture-1"}),
            ONE_MINUTE_FILES,
            "first_one_minute_bar",
            "last_one_minute_bar",
        ),
    }
    monkeypatch.setattr("qrs.data.research.mixed.mixed_contracts", lambda: contracts)
    definition, implementation, parameters = get_strategy("donchian_breakout")
    definition = definition.model_copy(
        update={
            "strategy_id": "fixture-mixed",
            "compatibility": definition.compatibility.model_copy(
                update={"frequencies": ["mixed"]}
            ),
        }
    )
    monkeypatch.setitem(
        STRATEGIES, "fixture-mixed", lambda: (definition, implementation, parameters)
    )


def _settings(tmp_path: Path) -> Settings:
    """建立隔离的跨频数据存储。"""
    backend = tmp_path / "backend"
    (backend / "src").mkdir(parents=True)
    (backend / "src" / "fixture.py").write_text("VALUE = 1\n", encoding="utf-8")
    (backend / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    (backend / "uv.lock").write_text("fixture\n", encoding="utf-8")
    settings = Settings(backend, tmp_path / "storage")
    settings.ensure_directories()
    return settings


def _dataset(settings: Settings) -> Path:
    """创建最小但哈希完整的探索级跨频版本。"""
    path = (
        settings.data_sources_root
        / "derived"
        / "datasets"
        / "mixed-fixture"
        / "revisions"
        / "v1"
    )
    path.mkdir(parents=True)
    frames = {
        name: pd.DataFrame(
            {
                "session_date": [date(2026, 3, 3)],
                "value": [index],
            }
        )
        for index, name in enumerate(sorted(FIVE_MINUTE_FILES))
    }
    frames["five_minute_bars.parquet"] = pd.DataFrame(
        {
            "session_date": [date(2026, 3, 3)],
            "bar_start": [pd.Timestamp("2026-03-03T14:30:00Z")],
        }
    )
    entries = []
    for name, frame in frames.items():
        frame.to_parquet(path / name, index=False)
        entries.append(
            {
                "path": name,
                "rows": len(frame),
                "sha256": sha256_file(path / name),
            }
        )
    manifest = {
        "schema_version": "fixture-1",
        "source_id": "derived",
        "dataset_id": "mixed-fixture",
        "authorization_scope": authorization_scope(
            settings, "native:derived/mixed-fixture"
        ),
        "revision": "v1",
        "data_kind": "cross_frequency_bars",
        "exploration_ready": True,
        "research_ready": False,
        "files": entries,
    }
    write_json(path / "manifest.json", manifest)
    write_json(
        path / "quality_report.json",
        {
            "schema_version": "fixture-1",
            "source_id": "derived",
            "dataset_id": "mixed-fixture",
            "revision": "v1",
            "status": "passed",
            "exploration_ready": True,
            "research_ready": False,
            "manifest_sha256": sha256_file(path / "manifest.json"),
        },
    )
    write_json(
        path / "summary.json",
        {
            "first_five_bar": "2026-03-03T14:30:00+00:00",
            "last_five_bar": "2026-03-03T14:30:00+00:00",
            "symbol_count": 7,
        },
    )
    return path


def _reference(requirement: str) -> CrossFrequencyDatasetRef:
    """建立指定质量要求的冻结引用。"""
    return CrossFrequencyDatasetRef.model_validate(
        {
            "source_id": "derived",
            "dataset_id": "mixed-fixture",
            "revision": "v1",
            "data_contract": "five_minute_v1",
            "start": "2026-03-03",
            "end_exclusive": "2026-03-04",
            "quality_requirement": requirement,
            "survivorship_bias": "current_constituents",
        }
    )


def _one_minute_dataset(settings: Settings) -> Path:
    """创建最小的 一分钟 跨频合同版本。"""
    path = (
        settings.data_sources_root
        / "derived"
        / "datasets"
        / "one-minute-fixture"
        / "revisions"
        / "v1"
    )
    path.mkdir(parents=True)
    frames = {
        name: pd.DataFrame({"session_date": [date(2026, 3, 3)], "value": [index]})
        for index, name in enumerate(sorted(ONE_MINUTE_FILES))
    }
    frames["one_minute_bars.parquet"] = pd.DataFrame(
        {
            "session_date": [date(2026, 3, 3)],
            "bar_start": [pd.Timestamp("2026-03-03T14:30:00Z")],
        }
    )
    entries = []
    for name, frame in frames.items():
        frame.to_parquet(path / name, index=False)
        entries.append(
            {"path": name, "rows": len(frame), "sha256": sha256_file(path / name)}
        )
    manifest = {
        "schema_version": "fixture-1",
        "source_id": "derived",
        "dataset_id": "one-minute-fixture",
        "authorization_scope": authorization_scope(
            settings, "native:derived/one-minute-fixture"
        ),
        "revision": "v1",
        "data_kind": "cross_frequency_bars",
        "exploration_ready": True,
        "research_ready": False,
        "files": entries,
    }
    write_json(path / "manifest.json", manifest)
    write_json(
        path / "quality_report.json",
        {
            "schema_version": "fixture-1",
            "source_id": "derived",
            "dataset_id": "one-minute-fixture",
            "revision": "v1",
            "status": "passed",
            "exploration_ready": True,
            "research_ready": False,
            "manifest_sha256": sha256_file(path / "manifest.json"),
        },
    )
    write_json(
        path / "summary.json",
        {
            "first_one_minute_bar": "2026-03-03T14:30:00+00:00",
            "last_one_minute_bar": "2026-03-03T14:30:00+00:00",
        },
    )
    return path


def test_mixed_dataset_requires_explicit_evidence_quality(tmp_path: Path) -> None:
    """探索版本只在显式要求探索资格时可被正式框架引用。"""
    settings = _settings(tmp_path)
    _dataset(settings)
    manifest = validate_mixed_dataset_ref(settings, _reference("exploration_ready"))
    assert manifest["research_ready"] is False
    with pytest.raises(ValueError, match="research_ready"):
        validate_mixed_dataset_ref(settings, _reference("research_ready"))


def test_mixed_dataset_loads_named_tables_and_rechecks_hashes(tmp_path: Path) -> None:
    """读取器必须返回完整具名表，并在文件改变后拒绝继续消费。"""
    settings = _settings(tmp_path)
    path = _dataset(settings)
    reference = _reference("exploration_ready")
    bundle = load_mixed_dataset(settings, reference)
    assert set(bundle.tables) == {
        name.removesuffix(".parquet") for name in FIVE_MINUTE_FILES
    }
    with (path / "session_coverage.parquet").open("ab") as handle:
        handle.write(b"tampered")
    with pytest.raises(ValueError, match="SHA-256"):
        load_mixed_dataset(settings, reference)


def test_one_minute_contract_uses_one_minute_and_event_tables(tmp_path: Path) -> None:
    """一分钟合同必须完整读取一分钟、市场状态和事件证据。"""
    settings = _settings(tmp_path)
    _one_minute_dataset(settings)
    reference = CrossFrequencyDatasetRef.model_validate(
        {
            "source_id": "derived",
            "dataset_id": "one-minute-fixture",
            "revision": "v1",
            "data_contract": "one_minute_v1",
            "start": "2026-03-03",
            "end_exclusive": "2026-03-04",
            "quality_requirement": "exploration_ready",
            "survivorship_bias": "current_constituents",
        }
    )
    bundle = load_mixed_dataset(settings, reference)
    assert set(bundle.tables) == {
        name.removesuffix(".parquet") for name in ONE_MINUTE_FILES
    }


def test_mixed_experiment_query_uses_dynamic_member_count(tmp_path: Path) -> None:
    """跨频实验摘要读取成员表汇总，不把空静态 symbols 显示为零证券。"""
    settings = _settings(tmp_path)
    _dataset(settings)
    registry = Registry(settings)
    config = tmp_path / "experiment.yaml"
    write_yaml(
        config,
        {
            "name": "mixed-query-fixture",
            "hypothesis": "跨频动态成员实验应保留正确的查询摘要",
            "description": "验证跨频数据注册后，查询层使用派生版本保存的动态证券数量。",
            "strategy_id": "fixture-mixed",
            "engine": "vnpy",
            "data": _reference("exploration_ready").model_dump(mode="json"),
            "portfolio": {"capital": 100_000, "gross_exposure": 0.9},
            "cost": {"commission_rate": 0.0005, "slippage": 0.01},
            "execution": {"contract_size": 1, "price_tick": 0.01},
            "performance": {
                "annual_risk_free_rate": 0.02,
                "periods_per_year": 252,
            },
            "mode": "backtest",
        },
    )
    contract = register_experiment(settings, registry, config)
    detail = QueryService(settings, registry).experiment(contract.experiment_id)
    assert detail["symbol_count"] == 7
    assert detail["universe_revision"] is None


def test_no_cases_still_verify_price_context(tmp_path):
    """无代表交易时只校验版本，保留引用并拒绝未绘图的原件被更换。"""
    from qrs.experiment.runs.diagnostics import _load_price_context

    settings = _settings(tmp_path)
    path = _dataset(settings)
    data = _reference("exploration_ready").model_dump(mode="json")
    record = {"resolved_config": {"data": data}}
    daily, context = _load_price_context(settings, record, needs_prices=False)
    assert daily.empty
    assert context == {
        "source_id": "derived",
        "dataset_id": "mixed-fixture",
        "revision": "v1",
        "manifest_sha256": sha256_file(path / "manifest.json"),
    }
    (path / "session_coverage.parquet").unlink()
    with pytest.raises(ValueError, match="缺失"):
        _load_price_context(settings, record, needs_prices=False)


@pytest.mark.parametrize("count", [1, 4, 16])
def test_mixed_batch_projection(tmp_path, monkeypatch, count):
    """批内只读一次同一投影，每个消费者独立持有可写表，批末释放。"""
    import pyarrow.parquet as pq

    settings = _settings(tmp_path)
    path = _dataset(settings)
    ref = _reference("exploration_ready")
    original = pq.ParquetFile.read
    reads = []

    def record(file, **kwargs):
        """记录实际解码列，未选中的分钟表只能检查统计。"""
        reads.append(kwargs["columns"])
        return original(file, **kwargs)

    monkeypatch.setattr(pq.ParquetFile, "read", record)
    columns = {"session_coverage": ["value"]}
    with mixed_input_batch():
        assert load_mixed_dataset(settings, ref, columns={}).tables == {}
        for _ in range(count):
            bundle = load_mixed_dataset(settings, ref, columns=columns)
            assert list(bundle.tables) == ["session_coverage"]
            frame = bundle.tables["session_coverage"]
            assert frame.to_dict("list") == {"value": [1]}
            frame.loc[0, "value"] = -1
        assert reads == [["value"]]
    with mixed_input_batch(0):
        for _ in range(2):
            load_mixed_dataset(settings, ref, columns=columns)
    assert len(reads) == 3
    with mixed_input_batch():
        load_mixed_dataset(settings, ref, columns=columns)
        file = path / "five_minute_bars.parquet"
        data = file.read_bytes()
        other = path / "changed"
        other.write_bytes(data[:-1] + b"!")
        other.replace(file)
        with pytest.raises(ValueError, match="SHA-256"):
            load_mixed_dataset(settings, ref, columns=columns)


@pytest.mark.parametrize("fault", ["missing", "rows", "date", "quality", "digest"])
def test_mixed_rejects_unselected_damage(tmp_path, fault):
    """即使不构造业务表，也须拒绝越界日期、错误行数、文件缺失及审计失效。"""
    settings = _settings(tmp_path)
    path = _dataset(settings)
    ref = _reference("exploration_ready")
    file = path / "five_minute_bars.parquet"
    manifest = read_json(path / "manifest.json")
    report = read_json(path / "quality_report.json")
    if fault == "missing":
        file.unlink()
    elif fault == "rows":
        manifest["files"][0]["rows"] = 3
    elif fault == "date":
        pd.DataFrame({"session_date": [date(2026, 3, 4)]}).to_parquet(file)
        manifest["files"][0]["sha256"] = sha256_file(file)
    elif fault == "quality":
        report["status"] = "rejected"
    write_json(path / "manifest.json", manifest)
    report["manifest_sha256"] = (
        "a" * 64 if fault == "digest" else sha256_file(path / "manifest.json")
    )
    write_json(path / "quality_report.json", report)
    with pytest.raises(
        (RuntimeError, ValueError), match="缺失|行数|实际日期|质量审计|SHA-256"
    ):
        load_mixed_dataset(settings, ref, columns={})


def test_mixed_replacement_after_verification(tmp_path, monkeypatch):
    """读取期间即便路径换成相同字节的新文件，也应拒绝本次发布。"""
    import pyarrow.parquet as pq

    settings = _settings(tmp_path)
    path = _dataset(settings)
    original = pq.ParquetFile.read

    def replace(file, **kwargs):
        """在核验完毕后、列读取前交换未选中的文件。"""
        target = path / "five_minute_bars.parquet"
        other = path / "copy"
        other.write_bytes(target.read_bytes())
        other.replace(target)
        return original(file, **kwargs)

    monkeypatch.setattr(pq.ParquetFile, "read", replace)
    with pytest.raises(ValueError, match="读取时变化"):
        load_mixed_dataset(
            settings,
            _reference("exploration_ready"),
            columns={"session_coverage": None},
        )
