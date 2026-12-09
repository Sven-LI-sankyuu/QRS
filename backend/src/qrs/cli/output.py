"""统一CLI的UTF-8结构化输出，扩展命令复用同一序列化格式。"""

import json

import typer


def print_json(value: object) -> None:
    """向标准输出写入稳定格式的JSON结果。"""
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
