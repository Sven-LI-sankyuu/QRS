"""从独立作业目录提取可发布证据。原始命令输出、配置与失败堆栈只留在运行器。"""

import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

GROUPS = ("serial", "rest", "e2e", "factor", "native")


def clean(text):
    """保留正常参数标识，遮蔽地址中的凭据、本机用户目录和敏感参数。"""
    text = re.sub(r"(?i)(https?://)[^/\s]+@", r"\1***@", text)
    text = re.sub(r"/(?:home|Users)/[^/\s]+/", "<user>/", text)
    return re.sub(
        r"(?i)(token|secret|password|api[_-]?key)([=: ]+)\S+", r"\1\2***", text
    )


def reason(text):
    """只公开可识别的诊断类别与位置，不回显命令参数、环境或任意异常正文。"""
    frames = re.findall(
        r"(?am)^(?:backend/)?tests/(?:\w+/)*(test_\w+\.py:\d+):(?: |$)",
        text,
    )
    if frames and re.search(r"(?m)^E +(?:assert |AssertionError\b)", text):
        return f"{frames[-1]} AssertionError"
    for pattern in (
        r"unexpected_optional_import:[\w.]+",
        r"核心路径尝试导入可选模块: [\w.]+",
        r"No module named '[\w.]+'",
        r"[\w.-]+ 超时 \d+s",
        r"ERR_PNPM_[A-Z_]+",
        r"Could not resolve '[.\w/?-]+' in [\w./-]+",
        r"[\w.-]+ 失败，退出码 \d+",
        r"[\w./-]+\.(?:py|ts|tsx):\d+(?::\d+)?:? (?:error TS\d+|[A-Z]+\d+)",
        r"[\w.-]+\.tsx?\(\d+,\d+\): error TS\d+",
        r"line \d+: syntax error",
        r"\b(?:[A-Z]\w*(?:Error|Exception|Expired)|FAILED)\b",
    ):
        if match := re.search(pattern, text):
            return clean(match[0])
    return frames[-1] if frames else "命令或断言失败"


def progress(root):
    """汇总各组进度，并将首个失败用例及时送到作业控制台。"""
    for name in GROUPS:
        directory = root / name
        results = directory / "results.tsv"
        if results.exists():
            rows = results.read_text().splitlines()
            count = len((directory / "collected.txt").read_text().splitlines())
            print(f"{name} {len(rows)}/{count}")
            for row in rows:
                if "\tfailed\t" in row:
                    print(
                        "失败",
                        clean(row.split("\t")[0]),
                        reason((directory / "first-failure.log").read_text()),
                    )
                    break


def publish(root, job, status):
    """保留测试身份、耗时、跳过原因、构建包和白名单阶段记录。"""
    dest = root / "report"
    dest.mkdir()
    summary = [f"{job} exit={status}", f"bash scripts/ci/check-ci.sh {job}"]
    if os.getenv("GITHUB_ACTIONS") == "true":
        summary.append(
            f"commit={os.environ['GITHUB_SHA']} run={os.environ['GITHUB_RUN_ID']} "
            f"attempt={os.environ['GITHUB_RUN_ATTEMPT']} "
            f"event={os.environ['GITHUB_EVENT_NAME']}"
        )
    for name in GROUPS:
        directory = root / name
        durations = directory / "durations.tsv"
        if durations.is_file():
            for row in durations.read_text().splitlines():
                stage, seconds = row.split("\t")
                if stage not in {
                    "screen",
                    "ablation",
                    "shared-research",
                    "native",
                    "showcase",
                }:
                    raise ValueError("未登记的测试计时项")
                summary.append(f"{name} {stage} {float(seconds):.3f}s")
        native = directory / "native-channel/storage/classic-channel/result.json"
        if native.is_file():
            result = json.loads(native.read_text())
            summary.append(
                f"原生回测权益 {result['backtest']['equity']} "
                f"模拟权益 {result['paper']['equity']} "
                f"模拟成交 {len(result['paper']['fills'])} 笔"
            )
        for filename in ("results.tsv", "collected.txt"):
            if (directory / filename).is_file():
                (dest / f"{name}-{filename}").write_text(
                    clean((directory / filename).read_text())
                )
        xml = directory / "pytest.xml"
        if not xml.exists():
            continue
        tree = ET.parse(xml)
        for suite in tree.iter("testsuite"):
            suite.attrib.pop("hostname", None)
            fields = ("tests", "failures", "errors", "skipped", "time")
            summary.append(name + " " + " ".join(f"{k}={suite.get(k)}" for k in fields))
        for case in tree.iter("testcase"):
            for key in ("classname", "name"):
                case.set(key, clean(case.get(key, "")))
            for child in list(case):
                if child.tag in ("failure", "error"):
                    detail = reason(child.text or "")
                    child.clear()
                    child.set("message", detail)
                    summary.append(
                        f"{case.get('classname')}.{case.get('name')} {detail}"
                    )
                elif child.tag == "skipped":
                    message = clean(child.get("message", ""))
                    child.clear()
                    child.set("message", re.sub(r"(?:/\S+|\S*[=:]\S*)", "***", message))
                else:
                    case.remove(child)
        tree.write(dest / f"{name}-pytest.xml", encoding="utf-8")
    if (root / "stages.log").is_file():
        summary.extend((root / "stages.log").read_text().splitlines())
    if job == "minimal-wheel":
        receipt = root / "install/receipt.json"
        if receipt.is_file():
            data = json.loads(receipt.read_text())
            safe = {
                k: data[k]
                for k in (
                    "status",
                    "wheel_sha256",
                    "wheel_size",
                    "package_count",
                    "commands",
                    "paper",
                )
            }
            (dest / "minimal.json").write_text(json.dumps(safe, indent=2) + "\n")
    for wheel in [
        *root.glob("dist/qrs_sven-*.whl"),
        *root.glob("install/dist/qrs_sven-*.whl"),
    ]:
        shutil.copyfile(wheel, dest / wheel.name)
    text = "\n".join(summary) + "\n"
    (dest / "summary.txt").write_text(text)
    print(text, end="")


if __name__ == "__main__":
    path = Path(sys.argv[2])
    if sys.argv[1] == "progress":
        progress(path)
    elif sys.argv[1] == "error":
        print(reason(path.read_text(errors="replace")))
    else:
        publish(path, *sys.argv[3:])
