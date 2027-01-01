"""独立执行入口，与 qrs execution 共用命令合同。"""

from .cli import app

if __name__ == "__main__":
    app()
