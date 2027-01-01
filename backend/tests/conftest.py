"""测试使用隔离的主机账户登记与临时存储，避免连接开发者工作区。"""

import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


def pytest_collection_finish(session):
    """完整作业先执行可选依赖边界测试，运行前保存全部带参数标识。"""
    if directory := os.getenv("QRS_CI_REPORT"):
        session.items.sort(
            key=lambda item: (
                item.name
                != "test_core_commands_and_query_do_not_import_optional_engines"
            )
        )
        (Path(directory) / "collected.txt").write_text(
            "".join(f"{item.nodeid}\n" for item in session.items)
        )


def pytest_runtest_logreport(report):
    """每个测试写一次实际结果，及时记录准备阶段的失败或跳过。"""
    if directory := os.getenv("QRS_CI_REPORT"):
        if report.failed:
            failure = Path(directory) / "first-failure.log"
            if not failure.exists():
                failure.write_text(report.longreprtext)
        if report.when == "call" or not report.passed:
            with (Path(directory) / "results.tsv").open("a") as stream:
                print(report.nodeid, report.outcome, report.when, sep="\t", file=stream)


@pytest.fixture(scope="session")
def demo_settings(tmp_path_factory):
    """需要演示数据时才加载生成器。"""
    from support.data_fixtures import demo_settings

    return demo_settings(tmp_path_factory)


@pytest.fixture(scope="session")
def measure_stage():
    """细分共享样本和单个重型用例的准备与计算耗时。"""

    @contextmanager
    def measure(name):
        """记录固定阶段名和耗时，即使中途失败也保留证据。"""
        start = time.monotonic()
        try:
            yield
        finally:
            if directory := os.getenv("QRS_CI_REPORT"):
                with (Path(directory) / "durations.tsv").open("a") as stream:
                    print(
                        name, round(time.monotonic() - start, 3), sep="\t", file=stream
                    )

    return measure


@pytest.fixture(scope="session")
def full_research_cases(tmp_path_factory, measure_stage):
    """按会话共享正式研究样本。"""
    from support.replay_fixtures import full_research_cases

    with measure_stage("shared-research"):
        return full_research_cases(tmp_path_factory)


@pytest.fixture
def runtime_factory(tmp_path, replay_strategy):
    """仅在回放测试中加载模拟部署。"""
    from support.replay_fixtures import runtime_factory

    return runtime_factory(tmp_path, replay_strategy)


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch, request):
    """每个场景共享自己的主机账户归属，同一场景内可创建多个工作区。"""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "host-state"))
    # 独立执行样本从冻结的隔离配置解析发送锁，旧运行器只服务仍需它的用例。
    if not request.path.is_relative_to(Path(__file__).parent / "integration/execution"):
        from qrs.brokers.accounts import ownership

        monkeypatch.setattr(
            ownership, "host_state_root", lambda: Path(os.environ["XDG_STATE_HOME"])
        )
    for key in (
        "QRS_WORKSPACE",
        "QRS_PROJECT_ROOT",
        "QRS_PLUGIN_PATHS",
        "QRS_PROXY_CONFIG",
        "QRS_FEED_SCHEDULES_CONFIG",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("QRS_STORAGE_ROOT", str(tmp_path / "qrs-storage"))
    monkeypatch.setenv("QRS_RUNTIME_ROOT", str(tmp_path / "runtime"))


@pytest.fixture
def replay_strategy(monkeypatch):
    """仅为受控回放验账登记合成样本的测试策略。"""
    from support.replay.multifactor import _register_multifactor_portfolio_core

    from qrs.strategy.definition.registry import STRATEGIES

    monkeypatch.setitem(
        STRATEGIES, "multifactor_portfolio_core", _register_multifactor_portfolio_core
    )
