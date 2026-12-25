"""用独立的运行与实验响应验证本机链接选择、必需字段及工作区映射。"""

import json

import pytest

from qrs.config import get_settings
from qrs.ops.research_web import review_reason


@pytest.fixture
def facts(tmp_path):
    """创建一个有两个方案和一次历史执行的因子实验。"""
    run = dict(
        run_id="current",
        experiment_id="study",
        status="completed",
        manifest=dict(
            mode="research",
            run_id="current",
            files=[{"path": "factor_observations.parquet"}],
        ),
        metrics={"n": 1},
        artifact_state=None,
        extra=True,
    )
    experiment = dict(
        experiment_id="study",
        mode="research",
        variants=[
            dict(
                result_run_id="other",
                executions=[dict(run_id="other", status="completed")],
            ),
            dict(
                result_run_id="current",
                executions=[
                    dict(run_id="old", status="completed"),
                    dict(run_id="current", status="completed"),
                ],
            ),
        ],
    )
    for name in (
        "manifest.json",
        "metrics.json",
        "factor_metrics.json",
        "factors.parquet",
        "factor_observations.parquet",
    ):
        (tmp_path / name).touch()
    return run, experiment, tmp_path


def test_exact_result(facts):
    """网页只选择精确匹配的当前结果，历史执行与缺失工件保留原因。"""
    run, experiment, path = facts
    assert review_reason(*facts) is None
    assert "当前结果" in review_reason(run | {"run_id": "old"}, experiment, path)
    (path / "factor_observations.parquet").unlink()
    assert "缺少" in review_reason(*facts)
    experiment["variants"][0]["result_run_id"] = "current"
    with pytest.raises(ValueError, match="方案"):
        review_reason(*facts)


@pytest.mark.parametrize("state", ["failed", "cancelled", "running"])
def test_non_results(facts, state):
    """失败、取消和执行中的记录都不能指向图表。"""
    run, experiment, _ = facts
    run["status"] = state
    experiment["variants"][1]["executions"][1]["status"] = state
    assert state in review_reason(*facts)


def test_broken_contract(facts):
    """返回字段缺失或实验身份错误时停止。"""
    run, experiment, _ = facts
    del experiment["variants"][1]["result_run_id"]
    with pytest.raises(KeyError, match="result_run_id"):
        review_reason(*facts)
    run["experiment_id"] = "mismatch"
    with pytest.raises(ValueError, match="身份"):
        review_reason(*facts)


def test_resolve_is_readonly(tmp_path, monkeypatch):
    """路径核对保留显式覆盖的优先级，检查时不创建存储。"""
    root = tmp_path / "本地 工作区"
    (root / ".qrs").mkdir(parents=True)
    (root / "qrs-workspace.json").write_text('{"schema_version":"1.0"}')
    mapping = root / ".qrs/paths.json"
    mapping.write_text(
        json.dumps(
            {"runtime": str(tmp_path / "run"), "storage": str(tmp_path / "store")}
        )
    )
    monkeypatch.setenv("QRS_WORKSPACE", str(root))
    monkeypatch.delenv("QRS_STORAGE_ROOT", raising=False)
    monkeypatch.delenv("QRS_RUNTIME_ROOT", raising=False)
    settings = get_settings(read_only=True)
    assert settings.runtime_root == tmp_path / "run"
    assert settings.storage_root == tmp_path / "store"
    assert not settings.storage_root.exists()
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "explicit"))
    assert get_settings(read_only=True).storage_root == tmp_path / "explicit"
    mapping.write_text('{"runtime":"relative"}')
    with pytest.raises(ValueError, match="绝对路径"):
        get_settings(read_only=True)


def test_shared_observations(facts):
    """已发布共享值可代替原始观察，清单中声明的明细也须存在。"""
    run, _, path = facts
    names = run["manifest"]["files"]
    names[0]["path"] = "factor_value_refs.json"
    (path / "factor_observations.parquet").rename(path / "factor_value_refs.json")
    assert review_reason(*facts) is None
    names.append({"path": "factor_periods.parquet"})
    assert "缺少" in review_reason(*facts)
    names.append({"path": "../foreign"})
    with pytest.raises(ValueError, match="路径"):
        review_reason(*facts)
