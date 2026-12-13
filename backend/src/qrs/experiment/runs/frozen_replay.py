"""使用经过校验的冻结源码在隔离子进程重算，避免当前代码改变历史结果。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from qrs.config import Settings
from qrs.experiment.definition.contracts import RunRecord
from qrs.io import sha256_file
from qrs.storage.plugin_snapshots import frozen_plugin_environment
from qrs.storage.source_snapshots import (
    frozen_source_tree,
    resolve_source,
    source_namespace,
)

REPLAY_SCRIPT = """
import sys
from importlib import import_module
from inspect import signature
from pathlib import Path
sys.path.insert(0, sys.argv[1] + '/src')
namespace=sys.argv[5]
Settings=import_module(namespace+'.config').Settings
RunRecord=import_module(namespace+'.experiment.definition.contracts').RunRecord
read_yaml=import_module(namespace+'.io').read_yaml
settings = Settings(
    backend_root=Path(sys.argv[1]), storage_root=Path(sys.argv[2]),
    workspace_root=Path(sys.argv[6]) if sys.argv[6] else None,
)
record = RunRecord.model_validate(read_yaml(Path(sys.argv[3]) / 'run.yaml'))
if sys.argv[4] != '-':
    service=import_module(namespace+'.experiment.runs.service')
    scope=import_module(namespace+'.config').settings_scope
    with scope(settings):
        result, benchmark, factor = service._calculate_run_artifacts(
            settings, record.resolved_config,
        )
        options = {}
        if 'settings' in signature(service._write_success_artifacts).parameters:
            options['settings'] = settings
        if getattr(record, 'artifact_profile', 'full') == 'compact':
            options['artifact_profile'] = 'full'
        service._write_success_artifacts(
            Path(sys.argv[4]), record, result, benchmark, factor, **options,
        )
"""


def verified_source(
    settings: Settings, run_path: Path, record: RunRecord
) -> Path | None:
    """验证完整源码和依赖锁；运行环境缺少相同锁时明确拒绝删除。"""
    return resolve_source(
        settings,
        run_path.parents[1],
        record.resolved_config.code_revision,
        expected_lock_sha256=sha256_file(settings.backend_root / "uv.lock"),
    )


def replay_frozen(
    settings: Settings, run_path: Path, record: RunRecord, destination: Path
) -> None:
    """归档 Git 源码或复用只读快照，子进程仅向临时结果目录写入。"""
    with (
        frozen_source_tree(
            settings,
            run_path.parents[1],
            record.resolved_config.code_revision,
            expected_lock_sha256=sha256_file(settings.backend_root / "uv.lock"),
        ) as source,
        tempfile.TemporaryDirectory(prefix="qrs-frozen-replay-") as temporary,
    ):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-X",
                f"pycache_prefix={Path(temporary) / 'bytecode'}",
                "-c",
                REPLAY_SCRIPT,
                str(source.resolve()),
                str(settings.storage_root.resolve()),
                str(run_path.resolve()),
                str(destination.resolve()),
                source_namespace(source),
                str(settings.workspace_root.resolve())
                if settings.workspace_root
                else "",
            ],
            cwd=source,
            env=dict(
                os.environ,
                QRS_STORAGE_ROOT=str(settings.storage_root.resolve()),
                **frozen_plugin_environment(settings, run_path.parents[1]),
            ),
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError(f"冻结源码重算失败: {result.stderr[-12000:]}")
