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
from unittest.mock import patch

import inputs
import pre_push
import report
import verify_run
import yaml

ROOT = Path(__file__).resolve().parents[2]


class Validation(unittest.TestCase):
    """公开仓只需要自身文件和现有开发环境。"""

    def test_skill_document_links(self):
        """白名单漏发、裁剪掉的章节和代码块中的伪标题都不能通过检查。"""
        parent = ROOT / "temp"
        parent.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent)))
        skill = root / ".agents/skills/example/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("[操作](../../../guide.md#21-接管账户)\n")
        guide = root / "guide.md"
        guide.write_text("## 2.1 接管账户\n")
        files = {skill.relative_to(root).as_posix()}
        with self.assertRaisesRegex(ValueError, "未公开的文件"):
            inputs.check_skill_links(root, files)
        inputs.check_skill_links(root, files | {"guide.md"})
        guide.write_text("## 运行状态\n\n```md\n## 2.1 接管账户\n```\n")
        with self.assertRaisesRegex(ValueError, "不存在的章节"):
            inputs.check_skill_links(root)
        guide.unlink()
        with self.assertRaisesRegex(ValueError, "未公开的文件"):
            inputs.check_skill_links(root)

    def test_release_locks(self):
        """开发组变更、记录丢失或新增未核验路径均需在导出前发现。"""
        locks = json.loads((ROOT / "release/sbom.json").read_text())["locks"]
        self.assertEqual(inputs.changed_locks(ROOT, locks), [])
        for name in ("backend/uv.lock", "frontend/pnpm-lock.yaml"):
            changed = {**locks, name: "stale"}
            self.assertEqual(inputs.changed_locks(ROOT, changed), [name])
            changed.pop(name)
            self.assertEqual(inputs.changed_locks(ROOT, changed), [name])
        self.assertEqual(inputs.changed_locks(ROOT, {**locks, "extra": ""}), ["extra"])

    def test_public_commands(self):
        """主仓存在但白名单漏掉的启动器、共享脚本、案例和运维测试也必须失败。"""
        files = set(
            json.loads((ROOT / "release/public-manifest.yaml").read_text())["files"]
        )
        inputs.check_public_commands(ROOT, files)
        for name in (
            "scripts/web/start-web-stack.sh",
            "scripts/web/web-start-common.sh",
            "frontend/server/serve.mjs",
            "workspaces/examples/classic_channel/run.py",
            "backend/tests/integration/data/test_pit_real_slice_integration.py",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                inputs.check_public_commands(ROOT, files - {name})
        with patch.object(
            Path, "stat", autospec=True, side_effect=self._mode_without_execute
        ):
            with self.assertRaisesRegex(ValueError, "启动器缺少执行权限"):
                inputs.check_public_commands(ROOT, files)

    @staticmethod
    def _mode_without_execute(path, *args, **kwargs):
        """保留文件类型，仅模拟检出时丢失执行位。"""
        info = os.stat(path, *args, **kwargs)
        return os.stat_result([info.st_mode & ~0o111, *info[1:]])

    def test_gateway_entry(self):
        """新打包的启动代码和构建入口不得依赖过渡脚本。"""
        previous = "scripts/" + "start-ibkr-gateway.sh"
        for folder in ("backend/src", "scripts/operations", "backend/configs"):
            for path in (ROOT / folder).rglob("*"):
                if path.suffix in {".py", ".sh", ".yaml", ".json"}:
                    self.assertNotIn(previous, path.read_text(), path)
        for name in (
            "Dockerfile",
            "docker-compose.yml",
            "release/public-manifest.yaml",
        ):
            if (ROOT / name).exists():
                self.assertNotIn(previous, (ROOT / name).read_text(), name)

    def test_readme_animation(self):
        """四语首页保留内嵌动图和直达入口，防止同名静态预览通过检查。"""
        for name in inputs.READMES:
            with self.subTest(name=name):
                path = ROOT / name
                filename = (
                    "qrs-teaser-20s.webp"
                    if name == "README.md"
                    else "qrs-teaser-en-20s.webp"
                )
                preview = ROOT / "docs/assets" / filename
                html = path.read_text()
                self.assertIn(
                    f'<img src="{os.path.relpath(preview, path.parent)}"', html
                )
                self.assertIn(f"/main/docs/assets/{filename}", html)
                data = preview.read_bytes()
                self.assertEqual(data[:4], b"RIFF")
                self.assertEqual(int.from_bytes(data[4:8], "little") + 8, len(data))
                self.assertEqual(data[8:12], b"WEBP")
                chunks = []
                offset = 12
                while offset < len(data):
                    chunks.append(data[offset : offset + 4])
                    size = int.from_bytes(data[offset + 4 : offset + 8], "little")
                    offset += 8 + size + size % 2
                self.assertEqual(offset, len(data))
                self.assertIn(b"ANIM", chunks)
                self.assertGreater(chunks.count(b"ANMF"), 1)

    def test_readme_links(self):
        """四语导航彼此可达，图片与文档按各自文件位置解析。"""
        readmes = {ROOT / name for name in inputs.READMES}
        for path in readmes:
            with self.subTest(path=path):
                targets = inputs.readme_targets(path.read_text())
                local = {
                    (path.parent / target).resolve()
                    for target in targets
                    if "://" not in target and not target.startswith(("#", "mailto:"))
                }
                self.assertTrue(readmes - {path} <= local)
                self.assertIn(ROOT / "docs/assets/qrs-banner-dark.svg", local)
                self.assertIn(ROOT / "docs/assets/qrs-banner-light.svg", local)
                self.assertIn(ROOT / "docs/GettingStarted.md", local)
                self.assertIn(ROOT / "CONTRIBUTING.md", local)

    def test_suite_marks_only_failed_commands(self):
        """成功测试中出现的跳过原因不得成为另一个示例的报错。"""
        parent = ROOT / "temp"
        parent.mkdir(exist_ok=True)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=parent)))
        runner = root / "run"
        runner.write_text(
            """#!/bin/sh
case "$1" in
  -m) echo "SKIPPED No module named 'optional'" ;;
  *quickstart_showcase*) echo 'ValidationError: private' >&2; exit 7 ;;
esac
"""
        )
        runner.chmod(0o700)
        for mode, group, status in (("serial", "serial", 7), ("parallel", "native", 1)):
            with self.subTest(mode=mode):
                path = root / mode
                result = subprocess.run(
                    ["bash", "scripts/ci/core-tests.sh", runner, path, mode],
                    cwd=ROOT,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, status)
                logs = list(path.glob("*/*.failed.log"))
                self.assertEqual(logs, [path / group / "showcase.failed.log"])
                self.assertEqual(report.reason(logs[0].read_text()), "ValidationError")
                self.assertTrue(list(path.glob("*/pytest.log")))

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
        """核对工作流、作业合同、官网触发条件和证据范围。"""
        workflows = ROOT / ".github/workflows"
        ci = yaml.safe_load((workflows / "ci.yml").read_text())
        pages = yaml.safe_load((workflows / "pages.yml").read_text())
        self.assertEqual(set(ci[True]), {"push", "pull_request"})
        self.assertEqual(ci[True]["push"], {"branches": ["main"]})
        self.assertEqual(set(ci["jobs"]), verify_run.JOBS)
        self.assertEqual(ci["permissions"], {"contents": "read"})
        self.assertFalse((workflows / "quick.yml").exists())
        for name in ("verify", "deploy"):
            self.assertTrue(
                any(
                    step.get("run") == "python3 scripts/ci/verify_run.py"
                    for step in pages["jobs"][name]["steps"]
                )
            )
        self.assertEqual(pages[True]["push"]["branches"], ["main"])
        self.assertIn("workflow_dispatch", pages[True])
        self.assertEqual(pages["jobs"]["deploy"]["needs"], ["build", "verify"])
        for name, spec in ci["jobs"].items():
            self.assertNotIn("if", spec)
            self.assertNotIn("needs", spec)
            path = spec["steps"][-1]["with"]["path"]
            self.assertEqual(path, f"temp/ci-{name}/report/")

    def test_boundaries(self):
        """用户配置、缓存和常用凭据不进平台，普通示例不受影响。"""
        for path in (
            "workspace/rule.py",
            "workspaces/local/rule.py",
            "workspaces/lab/rule.py",
            "workspaces/examples-copy/rule.py",
            "tmp/qrs-workspace.json",
            ".env.local",
            "frontend/.eslintcache",
            ".cache/mypy/3.13/cache.db",
            "a.tsbuildinfo",
            "deploy/token.key",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                pre_push.check_path("100644", path)
        pre_push.check_path("100644", "workspaces/examples/classic_channel/run.py")
        with self.assertRaises(ValueError):
            pre_push.check_path("120000", "workspaces/examples/link")
        pre_push.check_path("100644", "backend/.env.example")
        with self.assertRaises(ValueError):
            pre_push.check_path("160000", "module")
        for path, data in [("script.py", b"def bad("), ("file.json", b"{")]:
            with self.assertRaises(ValueError):
                pre_push.inspect_blob(path, data, True)

    def test_invalid_json_encoding_names_the_file(self):
        """编码错误应报告文件位置，而非仅报告解码器异常。"""
        for prefix in (b"", b"\xef\xbb\xbf"):
            with (
                self.subTest(prefix=prefix),
                self.assertRaisesRegex(
                    ValueError,
                    rf"JSON 编码错误 配置/sample\.json:字节 {11 + len(prefix)}",
                ),
            ):
                pre_push.inspect_blob(
                    "配置/sample.json", prefix + b'{"field":"\xff"}', True
                )
        # JSON 支持的其他编码保持不变；历史对象仍只查凭据。
        for encoding in ("utf-8", "utf-16"):
            pre_push.inspect_blob(
                "配置/sample.json", '{"field":"值"}'.encode(encoding), True
            )
        pre_push.inspect_blob("old.json", b'{"field":"\xff"}', False)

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
            self.assertIsNone(target["refs"][1]["base"])
            self.assertEqual(result.returncode, 1)
            self.assertEqual(target["status"], "失败")
            self.assertIn("z.sh", result.stderr)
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

            # 旧版本夹带令牌，即使本次提交已删除也不能把它推入目标历史。
            clean = git("rev-parse", "HEAD")
            secret = "ghp_" + "x" * 36
            (root / "temporary.txt").write_text(secret)
            git("add", "temporary.txt")
            git("commit", "-qm", "add")
            git("rm", "-q", "temporary.txt")
            git("commit", "-qm", "remove")
            rejected = subprocess.run(
                ["git", "push", str(remote), "HEAD:main"],
                cwd=root,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("temporary.txt", rejected.stderr)
            self.assertNotIn(secret, rejected.stdout + rejected.stderr)
            self.assertEqual(git("-C", str(remote), "rev-parse", "main"), clean)
            (root / "alias").symlink_to("../outside")
            git("add", "alias")
            git("commit", "-qm", "alias")
            with contextlib.chdir(root), self.assertRaisesRegex(ValueError, "链接越界"):
                pre_push.tree(git("rev-parse", "HEAD"))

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
        """合并请求、定时、手工验证均不能为官网部署放行。"""
        repo, sha, run, jobs = self.records()
        for event in ("schedule", "workflow_dispatch", "pull_request"):
            other = run | dict(event=event, run_number=6)
            with self.assertRaises(ValueError):
                verify_run.validate(other, jobs, repo, "main", sha, 42)
            with patch.object(
                verify_run,
                "api",
                return_value={"workflow_runs": [other, run], "total_count": 2},
            ):
                self.assertEqual(verify_run.latest(repo, "main", sha, "ci.yml"), run)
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

    def test_pending(self):
        """缺少、未完成和远端漂移均不得视作成功或触发新运行。"""
        repo, sha, run, jobs = self.records()
        for record in (None, run | dict(status="in_progress", conclusion=None)):
            with (
                patch.object(
                    verify_run,
                    "api",
                    side_effect=[
                        {"id": 42},
                        {"object": {"sha": sha}},
                        {"jobs": jobs, "total_count": len(jobs)},
                    ],
                ),
                patch.object(verify_run, "latest", return_value=record),
                self.assertRaises(TimeoutError),
            ):
                verify_run.wait_for(repo, "main", sha, timeout=0)
        with (
            patch.object(
                verify_run,
                "api",
                side_effect=[{"id": 42}, {"object": {"sha": "a" * 39 + "b"}}],
            ),
            self.assertRaisesRegex(ValueError, "已移动"),
        ):
            verify_run.wait_for(repo, "main", sha, timeout=0)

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
