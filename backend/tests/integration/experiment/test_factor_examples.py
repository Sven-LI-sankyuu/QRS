"""用隔离登记与持久账户库验证公开双因子示例的退出和证据边界。"""

import importlib.util
from datetime import UTC, datetime

import pytest
from support.paths import BACKEND_ROOT

from qrs.config import get_settings
from qrs.deployment.controls.kill_switch import deployment_kill_switch
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.io import read_json, write_json, write_yaml

EXAMPLES = BACKEND_ROOT.parent / "workspaces/examples"


def example(name, file="run"):
    """按路径加载公开脚本，避免两个同名入口相互污染。"""
    spec = importlib.util.spec_from_file_location(file, EXAMPLES / name / f"{file}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def paper(tmp_path, monkeypatch):
    """创建与一次性样例相同的独占登记，不声明任何常驻服务。"""
    run = example("factor_to_deployment")
    monkeypatch.setenv("QRS_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "storage"))
    write_json(tmp_path / "qrs-workspace.json", {"schema_version": "1.0"})
    registry = Deployments(get_settings())
    at = datetime.now(UTC)
    digest = "b" * 20
    item = Deployment(
        deployment_id=run.ACCOUNT,
        name="一次性模拟",
        environment="paper",
        account_digest=digest,
        currency="USD",
        started_at=at,
        baseline_at=at,
        metadata=dict(broker_kind="paper_sim", broker_manifest=run.MANIFEST),
    )
    registry.create(item)
    write_yaml(
        tmp_path / run.MANIFEST,
        dict(
            deployment_id=run.ACCOUNT,
            account_digest=digest,
            release_id="rank-v1",
            broker=dict(
                kind="paper_sim",
                parameters=dict(database="../../storage/rank-paper.db"),
            ),
            risk_limits=dict(max_order_notional=10000, max_quote_age_seconds=300),
        ),
    )
    return run, registry, digest


@pytest.mark.parametrize(
    "fault",
    [
        "active",
        "prepare-release",
        "claim",
        "between",
        "second",
        "verify",
        "halt",
        "paused",
        "kill_switch",
        "lifecycle",
        "stopped",
        "success",
    ],
)
def test_paper_exit(paper, fault, tmp_path, monkeypatch):
    """激活回执丢失、中断和清理失败均以实存终态核验，已有停单不得解锁。"""
    import pandas as pd

    run, registry, digest = paper
    account = run.ACCOUNT
    switch = deployment_kill_switch(registry.settings, account)
    calls = []

    def command(domain, action, *args, **options):
        """用实际控制入口替代子进程，仅在指定阶段注入故障。"""
        assert domain == "deployment"
        step = args[1] if action in {"set-state", "account-owner"} else action
        calls.append(step)
        if step == "active":
            registry.transition(account, "active", "test")
        if step == fault:
            raise RuntimeError(f"故障 {step}")
        if step == "halt":
            switch.halt("退出")
        if step == "paused":
            registry.transition(account, "paused", "test")
        if step == "run-release":
            if calls.count(step) == 1:
                assert switch.status().state == "armed"
                if fault == "between":
                    raise KeyboardInterrupt("第一段后中断")
                if fault == "stopped":
                    switch.halt("原始风控")
            else:
                raise KeyboardInterrupt("第二段中断")
        return {"sha256": "sample"}

    monkeypatch.setattr(run, "cli", command)
    if fault == "success":
        with run.active_paper(tmp_path, digest) as result:
            assert registry.control(account)["state"] == "active"
        assert result["kill_switch"] == "halted" and result["lifecycle"] == "paused"
        return
    with pytest.raises((RuntimeError, KeyboardInterrupt)) as caught:
        with run.active_paper(tmp_path, digest):
            if fault in {"prepare-release", "claim", "between", "second", "stopped"}:
                frame = pd.DataFrame(
                    dict(
                        timestamp=pd.date_range("2025-01-01", periods=4, tz="UTC"),
                        symbol="X",
                        open=1,
                        high=1,
                        low=1,
                        close=1,
                        volume=10,
                    )
                )
                run.simulate(tmp_path, frame, digest, dict(feed_id="x", revision="1"))
            if fault == "kill_switch":
                monkeypatch.setattr(run, "deployment_kill_switch", fail_read)
            if fault == "lifecycle":
                monkeypatch.setattr(run, "checked_registry", lambda *args: registry)
                monkeypatch.setattr(registry, "control", fail_read)
                # 暂停命令独立于调用进程的状态回读。
                monkeypatch.setattr(
                    registry, "transition", Deployments(registry.settings).transition
                )
            raise RuntimeError("验账原错")
    assert calls[-2:] == ["halt", "paused"]
    report = read_json(tmp_path / "cleanup.json")
    actual = deployment_kill_switch(registry.settings, account).status()
    state = Deployments(registry.settings).control(account)["state"]
    assert actual.state == ("armed" if fault == "halt" else "halted")
    assert state == ("active" if fault == "paused" else "paused")
    assert report["kill_switch"] == (
        "unverified" if fault == "kill_switch" else actual.state
    )
    assert report["lifecycle"] == ("unverified" if fault == "lifecycle" else state)
    if fault == "stopped":
        assert actual.reason == "原始风控" and calls.count("run-release") == 1
    if fault in {"halt", "paused", "kill_switch", "lifecycle", "verify"}:
        assert str(caught.value) == "验账原错"
    if fault in {"between", "second"}:
        assert isinstance(caught.value, KeyboardInterrupt)
        assert calls.count("run-release") == (1 if fault == "between" else 2)
    assert bool(report["errors"]) == (
        fault in {"halt", "paused", "kill_switch", "lifecycle"}
    )
    assert not (tmp_path / "result.json").exists()


def fail_read(*args):
    """模拟状态库暂时不可读。"""
    raise OSError("读取失败")


def test_wrong_identity_never_activates(paper, tmp_path, monkeypatch):
    """摘要不符时不接触其他账户。"""
    run, _, _ = paper
    monkeypatch.setattr(run, "cli", lambda *args: pytest.fail("不应发命令"))
    with (
        pytest.raises(ValueError, match="身份不符"),
        run.active_paper(tmp_path, "c" * 20),
    ):
        pytest.fail("不应进入运行段")


@pytest.mark.parametrize("direction", ["净", "Net", "", None, "unknown"])
def test_invalid_directions(direction):
    """净方向、缺失和未知方向不得参与配对。"""
    from qrs.experiment.backtest.contracts import vnpy_order_side

    with pytest.raises(ValueError, match="未知方向"):
        vnpy_order_side(direction)


def test_history_direction_and_expiry(tmp_path):
    """两种语言共用同一组原票，颠倒方向、未知卖出和过期成交均失败。"""
    import json
    from decimal import Decimal

    import pandas as pd

    from qrs.analytics.performance import _trade_roundtrips
    from qrs.experiment.backtest.engines.vnpy.to_bundle import paired_trade_rows

    shadow = example("factor_to_deployment", "shadow")
    verify = example("factor_to_deployment", "verify")
    at = pd.Timestamp("2025-01-02T21:00Z")
    timing = dict(effective_at="2025-01-03T14:30Z", expires_at="2025-01-03T21:00Z")
    pd.DataFrame(
        [dict(datetime=at, target_json=json.dumps(dict(timing=timing)))]
    ).to_parquet(tmp_path / "optimizer_diagnostics.parquet")
    pd.DataFrame([dict(decision_at=at, **timing)]).to_parquet(
        tmp_path / "strategy_targets.parquet"
    )
    for buy, sell in [("多", "空"), ("Long", "Short")]:
        orders = pd.DataFrame(
            dict(order_id=["A", "B"], direction=[sell, buy], datetime=at)
        )
        orders.to_parquet(tmp_path / "orders.parquet")
        trades = orders.assign(
            trade_id=["T1", "T2"],
            price=[11, 10],
            volume=1,
            vt_symbol="X.SMART",
            datetime=pd.Timestamp(timing["effective_at"]),
        )
        assert _trade_roundtrips(trades)[0] == 1
        rows = paired_trade_rows(trades, {"contract_size": 1})
        assert len(rows) == 1 and rows[0]["side"] == "short"
        trades.to_parquet(tmp_path / "trades.parquet")
        assert verify.verify_history_timing(tmp_path) == 2
        for invalid in ["?", buy]:
            broken = trades.copy()
            broken.loc[0, "direction"] = invalid
            with pytest.raises(ValueError, match="T1.*A"):
                shadow.execution_report([], broken, orders, [], Decimal(0))
        trades.loc[0, "datetime"] = pd.Timestamp(timing["expires_at"])
        trades.to_parquet(tmp_path / "trades.parquet")
        with pytest.raises(ValueError, match="过期.*T1"):
            verify.verify_history_timing(tmp_path)


@pytest.mark.parametrize("name", ["factor_research", "factor_to_deployment"])
def test_failure_receipts(name, monkeypatch, tmp_path):
    """两条入口都只摘录失败事实，不泄露命令、凭据或冻结配置。"""
    import json
    import subprocess

    run = example(name)
    monkeypatch.setenv("QRS_WORKSPACE", str(tmp_path))
    log = tmp_path / "storage/experiments/exp-x/runs/run-x/logs.txt"
    log.parent.mkdir(parents=True)
    log.touch()
    record = dict(
        run_id="run-x",
        experiment_id="exp-x",
        failure_stage="calculation",
        status="failed",
        error="缺少依赖 token=secret1",
        resolved_config={"value": "secret2"},
    )
    receipt = subprocess.CompletedProcess([], 1, json.dumps([record]), "")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: receipt)
    args = ("experiment", "run", "--password", "secret3")
    if name == "factor_research":
        args = ("qrs", {"QRS_WORKSPACE": str(tmp_path)}, *args)
    with pytest.raises(RuntimeError) as error:
        run.cli(*args)
    assert all(
        t in str(error.value) for t in ["run-x", "calculation", "缺少依赖", str(log)]
    )
    assert "secret" not in str(error.value)
    receipt.stdout, receipt.stderr = "", "普通错误 https://example.org/secret4"
    with pytest.raises(RuntimeError, match="普通错误") as error:
        run.cli(*args)
    assert "secret" not in str(error.value)


def test_activity_direction_and_evidence(tmp_path):
    """平空对应买入，平多对应卖出，方向损坏只影响相应的证据表。"""
    from types import SimpleNamespace

    import pandas as pd

    from qrs.experiment.query.activity import run_activity
    from qrs.io import sha256_file

    query = SimpleNamespace(registry=SimpleNamespace(get_run_path=lambda _: tmp_path))
    write_json(
        tmp_path / "backtest-facts.json",
        dict(
            run_id="r",
            schema_version="1",
            activity=dict(fills="vnpy_execution", scope="single"),
        ),
    )
    orders = pd.DataFrame(
        dict(
            order_id=["o1", "o2"],
            vt_symbol="X.SMART",
            volume=1,
            price=10,
            datetime="2025-01-03T16:00:00Z",
            direction=["多", "Short"],
            offset=["平", "Close"],
            status="All Traded",
        )
    )
    fills = orders.drop(columns="status").assign(
        trade_id=["t1", "t2"], direction=["Long", "空"]
    )
    orders.to_parquet(tmp_path / "orders.parquet")

    def read():
        """按实际文件大小与摘要登记样本，确保读取的是内容校验结果。"""
        fills.to_parquet(tmp_path / "trades.parquet")
        files = [
            dict(path=p.name, sha256=sha256_file(p), bytes=p.stat().st_size)
            for p in tmp_path.iterdir()
            if p.name in {"trades.parquet", "orders.parquet", "backtest-facts.json"}
        ]
        write_json(tmp_path / "manifest.json", dict(run_id="r", files=files))
        return run_activity(query, "r", detail=True).model_dump()

    result = read()
    assert {
        item["event_id"]: (item["side"], item["position_effect"])
        for item in result["items"]
    } == {
        "t1": ("buy", "平空"),
        "o1": ("buy", "平空"),
        "t2": ("sell", "平多"),
        "o2": ("sell", "平多"),
    }
    fills.loc[1, "direction"] = "净"
    damaged = read()
    assert damaged["evidence"]["fills"]["state"] == "corrupt"
    assert damaged["evidence"]["orders"]["state"] == "complete"


def test_cleanup_failure_blocks_success(paper, tmp_path, monkeypatch):
    """验账成功后停单失败也必须拒绝整次成功，仍然尝试暂停。"""
    run, registry, digest = paper

    def control(domain, action, account, *args):
        """让停单执行失败，保留启停登记。"""
        if action == "halt":
            raise OSError("停单执行失败")
        registry.transition(account, args[0], "test")

    monkeypatch.setattr(run, "cli", control)
    with (
        pytest.raises(RuntimeError, match="停单执行失败"),
        run.active_paper(tmp_path, digest),
    ):
        write_json(tmp_path / "verification.json", dict(status="verified"))
    report = read_json(tmp_path / "cleanup.json")
    assert (report["kill_switch"], report["lifecycle"]) == ("armed", "paused")


def test_missing_research_dependency_stops_before_init(tmp_path, monkeypatch):
    """仅装交易扩展时，给出本地安装组合并保证目标目录未创建。"""
    import sys

    from qrs import optional_dependencies

    run = example("factor_to_deployment")
    directory = tmp_path / "new"
    monkeypatch.setattr(sys, "argv", ["run.py", str(directory)])
    monkeypatch.setattr(
        optional_dependencies,
        "find_spec",
        lambda module: None if module == "alphalens" else object(),
    )
    monkeypatch.setattr(run, "cli", lambda *args: pytest.fail("不得初始化工作区"))
    with pytest.raises(optional_dependencies.MissingOptionalDependency) as caught:
        run.main()
    assert "alphalens" in str(caught.value)
    assert "./backend[vnpy,research]" in str(caught.value)
    assert sys.executable in str(caught.value)
    assert not directory.exists()
