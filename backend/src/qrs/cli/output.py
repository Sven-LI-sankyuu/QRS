"""统一CLI的UTF-8结构化输出，扩展命令复用同一序列化格式。"""

import json
import re
from pathlib import Path

import typer


def print_json(value: object) -> None:
    """向标准输出写入稳定格式的JSON结果。"""
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def failure_summary(stdout: str, stderr: str, workspace: Path, code: int) -> str:
    """从失败回执提取可定位的原因，忽略命令参数和冻结配置。"""
    try:
        records = json.loads(stdout)
    except ValueError:
        records = None
    lines = []
    if isinstance(records, list):
        for row in records:
            if not isinstance(row, dict) or row.get("status") != "failed":
                continue
            run = row.get("run_id")
            stage = row.get("failure_stage")
            reason = row.get("error") or "未提供失败原因"
            detail = f"运行 {run} 阶段 {stage} {reason}"
            experiment = row.get("experiment_id")
            if all(
                isinstance(v, str)
                and re.fullmatch(r"[\w.-]+", v)
                and v not in {".", ".."}
                for v in (experiment, run)
            ):
                log = (
                    workspace
                    / "storage/experiments"
                    / experiment
                    / "runs"
                    / run
                    / "logs.txt"
                )
                if log.is_file():
                    detail += f" 日志 {log}"
            lines.append(detail)
    if not lines:
        message = stderr.strip() or (stdout.strip() if records is None else "")
        # 命令行异常栈中可能包含参数和配置，只摘取末尾原因。
        lines.append(message.splitlines()[-1] if message else "未提供错误详情")
    text = "\n".join(lines)
    text = re.sub(r"(?i)\b(?:https?|socks5h?)://\S+", "[URL]", text)
    text = re.sub(
        r"""(?ix)(?:--)?[\w-]*(?:token|secret|password|api[_-]?key|authorization|credential)
        [\w-]*['"]?\s*(?:[:=]\s*|\s+)(?:bearer\s+)?(?:"[^"]*"|'[^']*'|[^,\s}]+)""",
        "[redacted]",
        text,
    )
    return f"qrs 退出码 {code} {text}"
