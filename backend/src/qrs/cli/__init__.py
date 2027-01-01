"""人类与 Agent 共用的命令行控制面。"""

import sys


def main() -> None:
    """账户控制独立启动，避免研究目录、旧券商或网页依赖阻塞停单。"""
    if sys.argv[1:2] == ["execution"]:
        from qrs.execution.cli import app

        app(args=sys.argv[2:], prog_name="qrs execution")
        return
    from .app import main as control

    control()
