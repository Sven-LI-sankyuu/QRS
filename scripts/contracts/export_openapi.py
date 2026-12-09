"""从实际 FastAPI 路由导出确定性 OpenAPI 合同，不启动监听或连接券商。"""

import argparse
import json
from pathlib import Path

from qrs.api.app import create_app


def main() -> None:
    """写入完整接口合同，排序字段保证同一源码产生相同工件。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(create_app().openapi(), ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )


if __name__ == "__main__":
    main()
