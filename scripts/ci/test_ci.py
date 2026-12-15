"""用小型独立 Git 仓库和合成记录核验快检、工作流选择及官网放行条件。"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pre_push
import report
import verify_run
import yaml

ROOT = Path(__file__).resolve().parents[2]


class Validation(unittest.TestCase):
    """公开仓只需要自身文件和现有开发环境。"""

    def test_assertion_location(self):
        """保留最内层测试位置，断言数据、路径和调用正文不得进入公开摘要。"""
        trace = """backend/tests/e2e/test_synthetic.py:12: in test_read
backend/tests/e2e/test_synthetic.py:34: in _compare
    assert actual == expected
E   assert 'fixtures/private/hidden.csv' == 'token=example'
"""
        self.assertEqual(report.reason(trace), "test_synthetic.py:34 AssertionError")
        self.assertEqual(report.reason(trace.split("E   ")[0]), "test_synthetic.py:34")
        self.assertEqual(report.reason("E   assert 1 == 2"), "命令或断言失败")
        self.assertEqual(report.reason("ValueError: private"), "ValueError")

    def test_workflows(self):
        """核对工作流、作业合同、预览触发条件和证据范围。"""
        workflows = ROOT / ".github/workflows"
        ci = yaml.safe_load((workflows / "ci.yml").read_text())
        pages = yaml.safe_load((workflows / "pages.yml").read_text())
        self.assertEqual(set(ci["jobs"]), verify_run.JOBS)
        self.assertEqual(set(pre_push.CORE), verify_run.JOBS)
        self.assertIsNone(ci[True]["push"])
        self.assertEqual(pages[True]["push"]["branches"], ["main"])
        self.assertIn("workflow_dispatch", pages[True])
        self.assertEqual(pages["jobs"]["deploy"]["needs"], ["build", "verify"])
        for name, spec in ci["jobs"].items():
            path = spec["steps"][-1]["with"]["path"]
            self.assertEqual(path, f"temp/ci-{name}/report/")
        with patch.object(
            pre_push,
            "git",
            side_effect=lambda _, p: (ROOT / p.split(":")[1]).read_text(),
        ):
            for pattern in pages[True]["push"]["paths"]:
                path = pattern.replace("*", "example")
                for branch in ("main", "feature"):
                    messages = pre_push.forecast(
                        "HEAD",
                        f"refs/heads/{branch}",
                        "https://github.com/Sven-LI-sankyuu/QRS",
                        {path},
                        False,
                    )
                    self.assertEqual("预计触发" in messages[-1], branch == "main")
        self.assertEqual(set(pre_push.jobs_for({"docs/notes.md"})), {"boundary"})
        self.assertIn(
            "entry", pre_push.jobs_for({"backend/src/qrs/data/query/doctor.py"})
        )
        self.assertIn("types", pre_push.jobs_for({"docs/manual/guide.md"}))

    def test_push(self):
        """第二个脚本的错误不能被工作树修复、其他引用或未跟踪文件掩盖。"""
        (ROOT / "temp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT / "temp") as directory:
            root = Path(directory)

            def git(*args):
                """操作合成仓库，绝不依赖开发者提交历史。"""
                return subprocess.check_output(
                    ["git", *args], cwd=root, text=True
                ).strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "fixture")
            git("config", "user.email", "fixture@localhost")
            for folder in (".github/workflows", "scripts/ci"):
                shutil.copytree(
                    ROOT / folder,
                    root / folder,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
            shutil.copy(ROOT / "scripts/check-ci.sh", root / "scripts")
            script = root / "scripts/z.sh"
            script.write_text("#!/bin/sh\ntrue\n")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            script.write_text("#!/bin/sh\nif\n")
            git("commit", "-qam", "bad")
            bad = git("rev-parse", "HEAD")
            git("branch", "-f", "base", base)
            git("checkout", "-q", "base")
            script.write_text("#!/bin/sh\necho fixed\n")
            git("add", "scripts/z.sh")
            script.write_text("#!/bin/sh\necho dirty\n")
            (root / "scripts/untracked.sh").write_text("true")
            zero = pre_push.ZERO
            rows = f"local {bad} refs/heads/a {base}\nlocal {bad} refs/heads/b {zero}\n"
            command = [
                sys.executable,
                "scripts/ci/pre_push.py",
                "--hook",
                "origin",
                str(root),
            ]
            result = subprocess.run(
                command, cwd=root, input=rows, text=True, capture_output=True
            )
            records = list((root / "temp").glob("*/targets.json"))
            self.assertEqual(len(records), 1, result.stdout + result.stderr)
            target = json.loads(records[0].read_text())[bad]
            self.assertEqual(len(target["refs"]), 2)
            self.assertEqual(target["refs"][1]["base"], bad)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(target["results"]["syntax"], "失败")
            self.assertIn(
                "z.sh",
                (records[0].parent / bad / "syntax/shell-syntax.log").read_text(),
            )
            self.assertIn("dirty", script.read_text())
            self.assertIn("fixed", git("show", ":scripts/z.sh"))
            subprocess.run(
                command,
                cwd=root,
                input=f"delete {zero} refs/heads/a {bad}\n",
                text=True,
                check=True,
            )
            self.assertEqual(list((root / "temp").glob("*/targets.json")), records)

            # 在纯本地远端执行真实推送，旧标记和已暂存修复都不能给坏提交放行。
            remote = root / "temp/remote.git"
            git("clone", "-q", "--bare", str(root), str(remote))
            git("-C", str(remote), "update-ref", "refs/heads/main", base)
            hooks = root / ".git/hooks"
            hooks.mkdir(exist_ok=True)
            shutil.copy(ROOT / ".githooks/pre-push", hooks)
            git("config", "core.hooksPath", str(hooks))
            (records[0].parent / "passed").touch()
            with self.assertRaises(subprocess.CalledProcessError):
                git("push", str(remote), f"{bad}:refs/heads/main")
            self.assertEqual(git("-C", str(remote), "rev-parse", "main"), base)
            git("commit", "-qm", "fix")
            git("push", str(remote), "HEAD:refs/heads/main")
            self.assertEqual(
                git("-C", str(remote), "rev-parse", "main"), git("rev-parse", "HEAD")
            )
            self.assertEqual(len(list((root / "temp").glob("*/targets.json"))), 3)
            self.assertFalse(list((root / "temp").glob("release-*")))

    def test_attempt(self):
        """同名作业、其他仓库、旧提交、缺项及重跑失败均不放行。"""
        repo = "example/project"
        sha = "a" * 40
        run = dict(
            id=41,
            repository={"full_name": repo},
            head_repository={"full_name": repo},
            head_sha=sha,
            head_branch="main",
            event="push",
            workflow_id=42,
            path=".github/workflows/ci.yml",
            run_attempt=2,
            status="completed",
            conclusion="success",
            html_url=f"https://github.com/{repo}/actions/runs/41",
        )
        jobs = [
            dict(
                name=name,
                run_id=41,
                head_sha=sha,
                head_branch="main",
                run_attempt=2,
                status="completed",
                conclusion="success",
            )
            for name in verify_run.JOBS
        ]

        def validate(record, items):
            """核验固定主分支对应的工作流。"""
            return verify_run.validate(record, items, repo, "main", sha, 42)

        self.assertTrue(validate(run, jobs))
        # 初次读取时全绿，放行前出现失败的重跑，同一提交也必须拒绝。
        changed = run | dict(run_attempt=3, conclusion="failure")
        with (
            patch.object(verify_run, "latest", side_effect=[run, changed]),
            patch.object(
                verify_run,
                "api",
                side_effect=[
                    {"id": 42},
                    {"object": {"sha": sha}},
                    {"jobs": jobs, "total_count": len(jobs)},
                ],
            ),
            self.assertRaisesRegex(ValueError, "放行前运行已变化"),
        ):
            verify_run.wait_for(repo, "main", sha, timeout=0)
        for change in (
            dict(event="pull_request"),
            dict(head_sha="b" * 40),
            dict(workflow_id=43),
            dict(head_repository={"full_name": "fork/project"}),
            dict(run_attempt=3),
            dict(head_branch="feature"),
            dict(conclusion="failure"),
        ):
            with self.assertRaises(ValueError):
                validate(run | change, jobs)
        for outcome in ("cancelled", "failure", "skipped", None):
            with self.assertRaises(ValueError):
                validate(run, [*jobs[1:], jobs[0] | dict(conclusion=outcome)])
        for items in (jobs[1:], jobs + [jobs[0]]):
            with self.assertRaises(ValueError):
                validate(run, items)


if __name__ == "__main__":
    unittest.main()
