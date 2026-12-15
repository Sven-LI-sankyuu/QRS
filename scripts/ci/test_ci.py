"""用小型独立 Git 仓库和合成记录核验快检、工作流选择及官网放行条件。"""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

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
        self.assertEqual(
            report.reason("src/check.ts(1,41): error TS2322: private"),
            "check.ts(1,41): error TS2322",
        )

    def test_workflows(self):
        """核对工作流、作业合同、预览触发条件和证据范围。"""
        workflows = ROOT / ".github/workflows"
        ci = yaml.safe_load((workflows / "ci.yml").read_text())
        pages = yaml.safe_load((workflows / "pages.yml").read_text())
        quick = yaml.safe_load((workflows / "quick.yml").read_text())
        self.assertEqual(set(quick[True]), {"push", "pull_request"})
        self.assertEqual(set(quick["jobs"]), {"quick"})
        self.assertEqual(set(ci["jobs"]), verify_run.JOBS | {"scope"})
        self.assertEqual(len(ci[True]["schedule"]), 1)
        self.assertEqual(ci["permissions"], {"contents": "read"})
        self.assertEqual(quick["permissions"], ci["permissions"])
        self.assertIn("expected_sha", ci[True]["workflow_dispatch"]["inputs"])
        self.assertEqual(
            ci["jobs"]["scope"]["steps"][-1]["name"], verify_run.QUICK_ONLY
        )
        for name in ("verify", "deploy"):
            self.assertTrue(
                any(
                    step.get("run") == "python3 scripts/ci/verify_run.py"
                    for step in pages["jobs"][name]["steps"]
                )
            )
        self.assertEqual(set(pre_push.CORE), verify_run.JOBS)
        self.assertIsNone(ci[True]["push"])
        self.assertEqual(pages[True]["push"]["branches"], ["main"])
        self.assertIn("workflow_dispatch", pages[True])
        self.assertEqual(pages["jobs"]["deploy"]["needs"], ["build", "verify"])
        for name, spec in ci["jobs"].items():
            if name == "scope":
                continue
            self.assertEqual(spec["needs"], "scope")
            self.assertEqual(spec["if"], "needs.scope.outputs.full == 'true'")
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

    def test_scope(self):
        """仅确定范围的单领域改动可免完整验证，未知路径与基点一律扩大。"""
        backend = "backend/src/qrs/factor/evaluation/statistics.py"
        frontend = "frontend/src/component.tsx"
        for path in (backend, frontend, "docs/intro.md"):
            self.assertFalse(pre_push.requires_full({path}, False))
            self.assertTrue(pre_push.requires_full({path}, True))
        for paths in (
            {backend, frontend},
            {backend, "backend/src/qrs/data/io.py"},
            {"backend/src/qrs/data/contracts.py"},
            {"backend/uv.lock"},
            {"frontend/package.json"},
            {"other"},
            {"scripts/ci/pre_push.py"},
        ):
            self.assertTrue(pre_push.requires_full(paths, False))
        self.assertIn("unit", pre_push.jobs_for({backend}))
        self.assertIn("lint", pre_push.jobs_for({frontend}))

    def test_snapshot(self):
        """并发读取必须隔离，工具输入变化、编译文件破损与提交夹带缓存均不能沿用。"""
        (ROOT / "temp").mkdir(exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=ROOT / "temp") as folder,
            contextlib.chdir(folder),
        ):
            root = Path(folder)
            (root / "temp").mkdir()

            def git(*args):
                """构造有索引的最小前端项目。"""
                return subprocess.check_output(["git", *args], text=True).strip()

            git("init", "-q")
            deps = root / "frontend/node_modules"
            for name in (".pnpm/lock.yaml", ".modules.yaml", ".bin/tsc", ".bin/eslint"):
                (deps / name).parent.mkdir(exist_ok=True, parents=True)
                (deps / name).touch()
            src = root / "frontend/src"
            src.mkdir()
            (src / "a.ts").write_text("export const a=1")
            git("add", "frontend/src")
            key = pre_push.cache_key(root)
            (src / "a.ts").write_text("export const a='broken'")
            os.utime(src / "a.ts", (1, 1))
            git("add", "frontend/src")
            self.assertEqual(key, pre_push.cache_key(root))
            git("mv", "frontend/src/a.ts", "frontend/src/b.ts")
            self.assertNotEqual(key, pre_push.cache_key(root))
            git("mv", "frontend/src/b.ts", "frontend/src/a.ts")
            with pre_push.snapshot_path(root, root / "first", True) as (first, cache):
                if os.name == "posix":
                    self.assertIsNotNone(cache)
                with pre_push.snapshot_path(root, root / "second", True) as (
                    second,
                    other,
                ):
                    self.assertNotEqual(first, second)
                    self.assertIsNone(other)
            cache = root / "temp"
            timing = {}
            with pre_push.incremental(root, cache, timing):
                self.assertFalse(timing["incremental"])
                for name in (
                    "tsconfig.app.tsbuildinfo",
                    "tsconfig.node.tsbuildinfo",
                    ".eslintcache",
                ):
                    (root / "frontend" / name).write_text("native")
            with pre_push.incremental(root, cache, timing):
                self.assertTrue(timing["incremental"])
                self.assertLess(
                    (root / "frontend/tsconfig.app.tsbuildinfo").stat().st_mtime, 100
                )
            (cache / ".eslintcache").write_text("corrupt")
            with pre_push.incremental(root, cache, timing):
                self.assertFalse(timing["incremental"])
            (deps / ".pnpm/lock.yaml").write_text("changed")
            self.assertNotEqual(key, pre_push.cache_key(root))
            for name in (".eslintcache", "app.tsbuildinfo"):
                (root / "frontend" / name).touch()
                git("add", "-f", "frontend/" + name)
                git(
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@localhost",
                    "commit",
                    "-qm",
                    "fixture",
                )
                with self.assertRaisesRegex(ValueError, "检查缓存"):
                    pre_push.inputs(git("rev-parse", "HEAD"), {}, root / name, root)
                git("rm", "-q", "frontend/" + name)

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
            for event, payload, expected in (
                ("pull_request", dict(pull_request={"base": {"sha": base}}), base),
                ("pull_request", dict(pull_request={"base": {}}), None),
                ("push", dict(before=base, after=bad), base),
                ("push", dict(before=pre_push.ZERO, after=bad), None),
                ("push", dict(before="f" * 40, after=bad), None),
            ):
                with contextlib.chdir(root):
                    actual, paths = pre_push.event_scope(event, payload, bad)
                    self.assertEqual(actual, expected)
                    self.assertIn("scripts/z.sh", paths)
                    self.assertEqual("scripts/check-ci.sh" in paths, expected is None)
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

    def records(self):
        """建立同一提交的脱敏运行与作业记录。"""
        repo = "example/project"
        sha = "a" * 40
        run = dict(
            id=41,
            run_number=5,
            created_at="now",
            updated_at="now",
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

        return repo, sha, run, jobs

    def test_events(self):
        """主仓可复用计划与手动运行，官网只复核推送，明确免跑仍缺少完整证明。"""
        repo, sha, run, jobs = self.records()

        def validate(record, items):
            """核验固定主分支对应的工作流。"""
            return verify_run.validate(record, items, repo, "main", sha, 42)

        self.assertTrue(validate(run, jobs))
        scheduled = run | dict(event="schedule")
        manual = run | dict(event="workflow_dispatch", run_number=6)
        for record in (scheduled, manual):
            self.assertTrue(
                verify_run.validate(record, jobs, repo, "main", sha, 42, source=True)
            )
            with self.assertRaises(ValueError):
                validate(record, jobs)
        with patch.object(
            verify_run,
            "api",
            return_value={
                "workflow_runs": [
                    manual,
                    scheduled,
                    run | dict(event="pull_request", run_number=7),
                ],
                "total_count": 3,
            },
        ):
            self.assertEqual(
                verify_run.latest(
                    repo, "main", sha, "ci.yml", verify_run.SOURCE_EVENTS
                ),
                manual,
            )
        scope = jobs[0] | dict(
            name="scope", steps=[dict(name=verify_run.QUICK_ONLY, conclusion="success")]
        )
        skipped = [j | dict(conclusion="skipped") for j in jobs]
        self.assertIsNone(
            verify_run.validate(
                run, [scope, *skipped], repo, "main", sha, 42, source=True
            )
        )
        with self.assertRaises(ValueError):
            validate(run, [scope, *skipped])
        with self.assertRaises(ValueError):
            verify_run.validate(
                run,
                [scope | dict(steps=[]), *skipped],
                repo,
                "main",
                sha,
                42,
                source=True,
            )

        with (
            patch.dict(
                os.environ,
                GITHUB_REF="refs/heads/main",
                GITHUB_REPOSITORY=repo,
                GITHUB_SHA=sha,
                EXPECTED="41:1",
            ),
            patch.object(verify_run, "wait_for", return_value=run),
            self.assertRaisesRegex(SystemExit, "批次"),
        ):
            verify_run.pages()

    def test_dispatch(self):
        """缺少验证只触发一次，权限不足、旧成功后失败及主分支漂移停止。"""
        repo, sha, run, jobs = self.records()
        manual = run | dict(event="workflow_dispatch", run_number=6)

        def api(_, path):
            """模拟运行和当前主分支，查询不到的接口直接报错。"""
            if not path:
                return {"default_branch": "main"}
            if path == "git/ref/heads/main":
                return {"object": {"sha": sha}}
            if path.endswith("/ci.yml"):
                return {"id": 42}
            if "/jobs?" in path:
                return {"jobs": jobs, "total_count": len(jobs)}
            raise AssertionError(path)

        trigger = Mock()
        pending = manual | dict(status="in_progress", conclusion=None)
        with (
            patch.object(verify_run, "api", side_effect=api),
            patch.object(
                verify_run,
                "latest",
                side_effect=[None, None, None, pending, manual, manual],
            ),
            patch.object(verify_run.time, "sleep"),
        ):
            result = verify_run.wait_for(
                repo, "main", sha, source=True, dispatch=trigger
            )
            self.assertEqual(result["event"], "workflow_dispatch")
            trigger.assert_called_once_with(sha)
        trigger.reset_mock()
        for record, error in (
            (None, TimeoutError),
            (pending, TimeoutError),
            (manual | dict(conclusion="failure"), ValueError),
            (run | dict(path=".github/workflows/quick.yml"), ValueError),
        ):
            with (
                patch.object(verify_run, "api", side_effect=api),
                patch.object(verify_run, "latest", return_value=record),
                self.assertRaises(error),
            ):
                verify_run.wait_for(
                    repo,
                    "main",
                    sha,
                    source=True,
                    timeout=0,
                    dispatch=trigger if record else None,
                )
        trigger.assert_not_called()
        with (
            patch.object(verify_run, "api", side_effect=api),
            patch.object(verify_run, "latest", return_value=None),
            patch.object(verify_run, "subprocess") as process,
            self.assertRaises(PermissionError),
        ):
            trigger.side_effect = PermissionError()
            verify_run.wait_for(repo, "main", sha, source=True, dispatch=trigger)
        process.run.assert_not_called()
        trigger.assert_called_once_with(sha)
        for moved in (2, 3):
            positions = iter([sha] * (moved - 1) + ["b" * 40])

            def moving(repo, path, positions=positions):
                """分别模拟触发前和触发后分支移动。"""
                return (
                    {"object": {"sha": next(positions)}}
                    if path == "git/ref/heads/main"
                    else api(repo, path)
                )

            dispatch = Mock()
            with (
                patch.object(verify_run, "api", side_effect=moving),
                patch.object(verify_run, "latest", return_value=None),
                self.assertRaisesRegex(ValueError, "已移动"),
            ):
                verify_run.wait_for(repo, "main", sha, source=True, dispatch=dispatch)
            self.assertEqual(dispatch.call_count, moved - 2)

    def test_attempt(self):
        """同名作业、其他仓库、旧提交、缺项及重跑失败均不放行。"""
        repo, sha, run, jobs = self.records()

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
