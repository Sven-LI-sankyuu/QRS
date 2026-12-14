"""只读核验当前分支最近一次推送的完整作业。拒绝其他来源、旧批次和未完成的结果。"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, urlencode

JOBS = {"python-style", "core-tests", "minimal-wheel", "frontend"}


def api(repo, path):
    """只从指定仓库读取记录，权限或读取失败直接中止。"""
    return json.loads(
        subprocess.check_output(
            ["gh", "api", "--hostname", "github.com", f"repos/{repo}/{path}"],
            timeout=40,
        )
    )


def latest(repo, branch, workflow="ci.yml"):
    """只看目标分支推送，按工作流序号选最新记录，同一运行重跑沿用其最新批次。"""
    query = urlencode(dict(branch=branch, event="push", per_page=100))
    rows = api(repo, f"actions/workflows/{workflow}/runs?{query}")["workflow_runs"]
    return max(rows, key=lambda row: row["run_number"], default=None)


def validate(run, jobs, repo, branch, sha, workflow_id, workflow="ci.yml"):
    """严格匹配仓库、推送分支、提交、工作流与运行批次，失败立即报告。"""
    expected = JOBS if workflow == "ci.yml" else {"build", "verify", "deploy"}
    if (
        run["repository"]["full_name"] != repo
        or run["head_repository"]["full_name"] != repo
        or run["head_sha"] != sha
        or run["head_branch"] != branch
        or run["event"] != "push"
        or run["workflow_id"] != workflow_id
        or run["path"] != f".github/workflows/{workflow}"
        or run["html_url"] != f"https://github.com/{repo}/actions/runs/{run['id']}"
    ):
        raise ValueError("工作流来源、分支或提交不匹配")
    names = set()
    for job in jobs:
        if (
            job["run_id"] != run["id"]
            or job["run_attempt"] != run["run_attempt"]
            or job["head_sha"] != sha
            or job["head_branch"] != branch
            or job["name"] in names
            or job["name"] not in expected
        ):
            raise ValueError("作业身份或批次不匹配")
        names.add(job["name"])
        if job["conclusion"] not in (None, "success"):
            raise ValueError(f"{job['name']} {job['conclusion']} {run['html_url']}")
    if run["status"] != "completed":
        return False
    if (
        run["conclusion"] != "success"
        or names != expected
        or any(j["status"] != "completed" or j["conclusion"] != "success" for j in jobs)
    ):
        raise ValueError(f"验证失败或作业不完整 {run['html_url']}")
    return True


def wait_for(repo, branch, sha, *, after=0, timeout=1800, workflow="ci.yml"):
    """核对指定推送之后的结果，返回前再次确认当前指向与批次。"""
    deadline = time.monotonic() + timeout
    ref = f"git/ref/heads/{quote(branch, safe='/')}"
    workflow_id = api(repo, f"actions/workflows/{workflow}")["id"]
    while True:
        if api(repo, ref)["object"]["sha"] != sha:
            raise ValueError(f"{repo} {branch} 已移动")
        run = latest(repo, branch, workflow)
        if run and run["run_number"] > after and run["head_sha"] == sha:
            url = (
                f"actions/runs/{run['id']}/attempts/"
                f"{run['run_attempt']}/jobs?per_page=100"
            )
            result = api(repo, url)
            jobs = result["jobs"]
            if result["total_count"] != len(jobs):
                raise ValueError("作业记录不完整")
            if validate(run, jobs, repo, branch, sha, workflow_id, workflow):
                current = latest(repo, branch, workflow)
                fields = ("id", "run_attempt", "status", "conclusion", "head_sha")
                if not current or any(run[k] != current[k] for k in fields):
                    raise ValueError("放行前运行已变化")
                if api(repo, ref)["object"]["sha"] != sha:
                    raise ValueError("放行前分支已移动")
                print(repo, branch, run["html_url"], run["run_attempt"], flush=True)
                return {
                    k: run[k]
                    for k in (
                        *fields,
                        "html_url",
                        "run_number",
                        "created_at",
                        "updated_at",
                    )
                }
        if time.monotonic() >= deadline:
            raise TimeoutError(f"未取得完整验证 {repo} {branch} {sha}")
        print(repo, branch, workflow, "等待全部作业", flush=True)
        time.sleep(15)


if __name__ == "__main__":
    if os.environ["GITHUB_REF"] != "refs/heads/main":
        raise SystemExit("仅允许当前主分支部署")
    record = wait_for(os.environ["GITHUB_REPOSITORY"], "main", os.environ["GITHUB_SHA"])
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        print(f"run={record['id']}:{record['run_attempt']}", file=stream)
