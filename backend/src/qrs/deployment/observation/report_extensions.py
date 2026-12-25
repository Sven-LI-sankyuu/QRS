"""从正式登记的只读快照运行账户报告摘要；扩展只追加内容，不修改资金事实。"""

import json
import subprocess
import sys
from dataclasses import asdict

from pydantic import BaseModel, ConfigDict, Field

from qrs.plugins import RegisteredEntry
from qrs.storage.workspace_sources import records


class ReportFragment(BaseModel):
    """限制工作区扩展输出为摘要和小表格，公共数值留在标准报告中。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    summary: str = Field(default="", max_length=2000)
    tables: list[dict] = Field(default_factory=list, max_length=3)


def append_extension(settings, report, name: str | None, state: dict) -> None:
    """保存所选快照及输出，失败独立可查，通用账户报告仍保留。"""
    if not name:
        return
    try:
        row = records(settings, "qrs.report_extensions")[name]
        result = subprocess.run(
            [sys.executable, "-m", __name__],
            input=json.dumps(
                dict(
                    settings=asdict(settings),
                    row=row,
                    report=report.model_dump(mode="json"),
                ),
                default=str,
            ),
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        fragment = ReportFragment.model_validate_json(result.stdout)
        if fragment.summary:
            report.summary += " 工作区摘要：" + fragment.summary
        report.tables.extend(
            {**table, "title": "工作区摘要 · " + table.get("title", "补充")}
            for table in fragment.tables
        )
        report.source_refs.append(
            dict(
                scope="report_extension",
                name=name,
                snapshot=row["snapshot"],
                fragment=fragment.model_dump(mode="json"),
            )
        )
        state["extension"] = dict(state="healthy", name=name, snapshot=row["snapshot"])
    except Exception as exc:
        state["extension"] = dict(
            state="failed", name=name, error_type=type(exc).__name__, message=str(exc)
        )
        report.source_refs.append(dict(scope="report_extension", **state["extension"]))


def main():
    """在限时子进程内加载冻结扩展，只有有效的摘要可以返回。"""
    from pathlib import Path

    from qrs.config import Settings

    args = json.load(sys.stdin)
    settings = Settings(
        **{k: Path(v) if v else None for k, v in args["settings"].items()}
    )
    renderer = RegisteredEntry(settings, args["row"]).load()()
    print(ReportFragment.model_validate(renderer(args["report"])).model_dump_json())


if __name__ == "__main__":
    main()
