"""核对真实模块边界，防止恢复旧目录或在中性决策中装载可选券商与撮合引擎。"""

import ast

from support.paths import BACKEND_ROOT


def test_replay_and_decisions_keep_domain_boundaries():
    """从源码解析静态导入并检查四个领域及可选接入的依赖方向。"""
    package = BACKEND_ROOT / "src/qrs"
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


def _trading_dependencies(path, package):
    """解析相对导入、别名和模块属性，按实际使用识别共享模块里的展示入口。"""
    from importlib.util import resolve_name

    tree = ast.parse(path.read_text())
    parent = ".".join(path.relative_to(package.parent).parts[:-1])
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), parent)
            for item in node.names:
                target = module + "." + item.name
                aliases[item.asname or item.name] = target
                yield target
        if isinstance(node, ast.Import):
            for item in node.names:
                root = item.name.split(".")[0]
                aliases[item.asname or root] = item.name if item.asname else root
                yield item.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            attrs = []
            while isinstance(node, ast.Attribute):
                attrs.append(node.attr)
                node = node.value
            if isinstance(node, ast.Name) and node.id in aliases:
                yield ".".join([aliases[node.id], *reversed(attrs)])


def test_trading_paths_do_not_publish_views_or_deliver_notifications():
    """交易仍能访问账户事实、停单和巡查职责，禁止重新引入展示、复盘与投递。"""
    package = BACKEND_ROOT / "src/qrs"
    forbidden = (
        "qrs.deployment.query",
        "qrs.deployment.observation.broker_observation.publish_broker_observation",
        "qrs.deployment.observation.broker_observation.*",
        "qrs.deployment.observation.broker_schedule",
        "qrs.deployment.observation.review_index",
        "qrs.deployment.observation.review_schedule",
        "qrs.deployment.observation.notification_events",
        "qrs.ops.notification_maintenance",
        "qrs.notifications.worker",
        "qrs.notifications.adapters",
        "qrs.notifications.emit_notification",
    )
    for source in (
        "deployment/controls",
        "deployment/runtime",
        "brokers",
        "strategy/implementations",
    ):
        for path in (package / source).rglob("*.py"):
            for target in _trading_dependencies(path, package):
                assert not any(
                    target == name or target.startswith(name + ".")
                    for name in forbidden
                ), (path, target)
