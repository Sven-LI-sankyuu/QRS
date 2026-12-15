"""只读核对指定提交的最新完整验证和重跑批次。官网只接受公开主分支的推送。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlencode

JOBS = {"python-style", "core-tests", "minimal-wheel", "frontend"}
SOURCE_EVENTS = {"push", "schedule", "workflow_dispatch"}
QUICK_ONLY = "Quick checks only"


def api(repo, path):
    """只从指定仓库读取记录，权限或读取失败直接中止。"""
    return json.loads(
        subprocess.check_output(
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                f"repos/{repo}/{path}".rstrip("/"),
            ],
            timeout=40,
        )
    )


def latest(repo, branch, sha, workflow, events):
    """按同一工作流的运行号排序，先限定提交和事件，绝不按成功状态过滤。"""
    query = urlencode(dict(branch=branch, head_sha=sha, per_page=100))
    page = api(repo, f"actions/workflows/{workflow}/runs?{query}")
    rows = page["workflow_runs"]
    if len(rows) != page["total_count"]:
        raise ValueError("运行记录不完整，无法确认最新批次")
    return max(
        (row for row in rows if row["event"] in events),
        key=lambda row: row["run_number"],
        default=None,
    )


def validate(
    run, jobs, repo, branch, sha, workflow_id, workflow="ci.yml", *, source=False
):
    """区分运行中、只选快检和完整成功。只有受信来源仓允许定时和手动触发。"""
    events = SOURCE_EVENTS if source else {"push"}
    if (
        workflow not in {"ci.yml", "pages.yml"}
        or (source and workflow != "ci.yml")
        or branch != "main"
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or run["repository"]["full_name"] != repo
        or run["head_repository"]["full_name"] != repo
        or run["head_sha"] != sha
        or run["head_branch"] != branch
        or run["event"] not in events
        or run["workflow_id"] != workflow_id
        or run["path"] != f".github/workflows/{workflow}"
        or run["html_url"] != f"https://github.com/{repo}/actions/runs/{run['id']}"
    ):
        raise ValueError("工作流来源、分支或提交不匹配")
    url = f"{run['html_url']}/attempts/{run['run_attempt']}"
    expected = JOBS if workflow == "ci.yml" else {"build", "verify", "deploy"}
    by_name = {}
    for job in jobs:
        if (
            job["run_id"] != run["id"]
            or job["run_attempt"] != run["run_attempt"]
            or job["head_sha"] != sha
            or job["head_branch"] != branch
            or job["name"] in by_name
        ):
            raise ValueError(f"作业身份或批次不匹配 {url}")
        by_name[job["name"]] = job
    if run["status"] != "completed":
        return False
    scope = by_name.get("scope") if workflow == "ci.yml" else None
    if scope:
        expected = expected | {"scope"}
    if by_name.keys() != expected:
        raise ValueError(f"作业不完整 {by_name.keys() ^ expected} {url}")
    if scope and any(
        step["name"] == QUICK_ONLY and step["conclusion"] == "success"
        for step in scope["steps"]
    ):
        if (
            source
            and run["event"] == "push"
            and run["conclusion"] == "success"
            and scope["status"] == "completed"
            and scope["conclusion"] == "success"
            and all(by_name[name]["conclusion"] == "skipped" for name in JOBS)
        ):
            return None
        raise ValueError(f"快检范围与完整作业不符 {url}")
    for job in jobs:
        if job["status"] != "completed" or job["conclusion"] != "success":
            raise ValueError(f"{job['name']} {job['conclusion']} {url}")
    if run["conclusion"] != "success":
        raise ValueError(f"验证失败 {run['conclusion']} {url}")
    return True


def wait_for(
    repo, branch, sha, *, timeout=1800, workflow="ci.yml", source=False, dispatch=None
):
    """只在主仓授权同步首次缺失时调用一次触发函数，其他场景保持只读。"""
    if branch != "main" or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("必须指定 main 的完整提交")
    if source and (workflow != "ci.yml" or api(repo, "")["default_branch"] != branch):
        raise ValueError("主仓完整验证仅接受默认分支")
    deadline = time.monotonic() + timeout
    workflow_id = api(repo, f"actions/workflows/{workflow}")["id"]
    events = SOURCE_EVENTS if source else {"push"}
    fields = (
        "id",
        "run_number",
        "run_attempt",
        "status",
        "conclusion",
        "head_sha",
        "event",
    )

    def check_tip():
        """每次触发和放行前后核实远端位置。"""
        if api(repo, "git/ref/heads/main")["object"]["sha"] != sha:
            raise ValueError(f"{repo} {branch} 已移动")

    def read():
        """仅查询目标提交的受信事件。"""
        return latest(repo, branch, sha, workflow, events)

    requested = False
    observed = False
    while True:
        check_tip()
        run = read()
        state = None
        if run:
            result = api(
                repo,
                f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100",
            )
            jobs = result["jobs"]
            if result["total_count"] != len(jobs):
                raise ValueError("作业记录不完整")
            state = validate(
                run, jobs, repo, branch, sha, workflow_id, workflow, source=source
            )
        if state is True:
            current = read()
            if not current or any(run[k] != current[k] for k in fields):
                raise ValueError("放行前运行已变化")
            check_tip()
            print(repo, branch, run["html_url"], run["run_attempt"], flush=True)
            return {
                k: run[k] for k in (*fields, "html_url", "created_at", "updated_at")
            }
        if state is None and source:
            if observed:
                raise ValueError("已观察到的完整验证消失，停止放行")
            if not dispatch:
                raise TimeoutError(f"主仓缺少完整验证，未触发 {sha}")
            if not requested:
                check_tip()
                confirmed = read()
                if (confirmed is None) != (run is None) or (
                    run and any(confirmed[k] != run[k] for k in fields)
                ):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("触发前运行不断变化")
                    continue
                requested = True
                dispatch(sha)
                check_tip()
        elif state is False and run["event"] != "push":
            observed = True
        if time.monotonic() >= deadline:
            raise TimeoutError(f"未取得完整验证 {repo} {branch} {sha}")
        print(repo, branch, workflow, "等待全部作业", flush=True)
        time.sleep(15)


def pages():
    """构建时等待完整成功，部署前再核对同一运行和批次。"""
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise SystemExit("仅允许当前主分支部署")
    expected = os.getenv("EXPECTED")
    record = wait_for(
        os.environ["GITHUB_REPOSITORY"],
        "main",
        os.environ["GITHUB_SHA"],
        timeout=0 if expected is not None else 1800,
    )
    identity = f"{record['id']}:{record['run_attempt']}"
    if expected is not None and expected != identity:
        raise SystemExit("部署前验证批次已变化")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        print(f"run={identity}", file=stream)


if __name__ == "__main__":
    pages()
