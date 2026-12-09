"""核对真实模块边界，防止恢复旧目录或在中性决策中装载可选券商与撮合引擎。"""

import ast
from pathlib import Path


def test_replay_and_decisions_keep_domain_boundaries():
    """从源码解析静态导入并检查四个领域及可选接入的依赖方向。"""
    package = Path(__file__).resolve().parents[1] / "src/qrs"
    for name in (
        "trading",
        "strategy/alpha",
        "backtest",
        "vnpy",
        "runs",
        "experiments",
        "query",
    ):
        assert not (package / name).exists(), name
    limits = {
        "experiment": ("qrs.deployment", "qrs.api", "qrs.cli"),
        "deployment": ("qrs.api", "qrs.cli"),
        "data": (
            "qrs.experiment",
            "qrs.strategy",
            "qrs.factor",
            "qrs.deployment",
            "qrs.api",
        ),
        "storage": (
            "qrs.experiment",
            "qrs.strategy",
            "qrs.factor",
            "qrs.deployment",
            "qrs.api",
        ),
        "brokers": ("qrs.deployment", "qrs.experiment"),
        "strategy/implementations": (
            "qrs.deployment",
            "vnpy",
            "ibapi",
            "qrs.brokers.adapters",
        ),
    }
    for directory, prefixes in limits.items():
        for path in (package / directory).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                for name in names:
                    assert not any(
                        name == p or name.startswith(p + ".") for p in prefixes
                    ), (path, name)
