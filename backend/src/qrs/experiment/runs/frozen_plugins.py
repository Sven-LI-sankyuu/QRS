"""在独立进程装载随实验冻结的用户插件与代码。"""

import json
import tempfile
from pathlib import Path

from qrs.io import read_json
from qrs.storage.plugin_snapshots import frozen_plugin_environment


def execute_frozen_plugins(
    settings, experiment: Path, artifact_profile: str
) -> list[str] | None:
    """在独立进程执行冻结核心和插件，应用服务与全部 CLI 调用共享同一入口。"""
    import os
    import subprocess
    import sys

    from qrs.storage.source_snapshots import frozen_source_tree, source_namespace

    environment = frozen_plugin_environment(settings, experiment)
    if (
        not environment
        or os.environ.get("QRS_FROZEN_PLUGIN_SNAPSHOT")
        == environment["QRS_FROZEN_PLUGIN_SNAPSHOT"]
    ):
        return None
    reference = read_json(experiment / "source_ref.json")
    script = """
import json,sys
from importlib import import_module
from pathlib import Path
sys.path.insert(0, sys.argv[1] + '/src')
namespace=sys.argv[5]
get_settings=import_module(namespace+'.config').get_settings
Registry=import_module(namespace+'.experiment.definition.index').Registry
execute_experiment=import_module(namespace+'.experiment.runs.service').execute_experiment
settings=get_settings()
records=execute_experiment(settings,Registry(settings),sys.argv[2],artifact_profile=sys.argv[3])
Path(sys.argv[4]).write_text(json.dumps([record.run_id for record in records]))
"""
    with (
        frozen_source_tree(settings, experiment, reference["code_revision"]) as source,
        tempfile.TemporaryDirectory(prefix="qrs-plugin-run-") as temporary,
    ):
        result_file = Path(temporary) / "results.json"
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                script,
                str(source),
                experiment.name,
                artifact_profile,
                str(result_file),
                source_namespace(source),
            ],
            env=dict(
                os.environ,
                **(
                    {"QRS_WORKSPACE": str(settings.workspace_root)}
                    if settings.workspace_root
                    else {}
                ),
                QRS_STORAGE_ROOT=str(settings.storage_root.resolve()),
                **environment,
                OMP_NUM_THREADS="1",
                OPENBLAS_NUM_THREADS="1",
                MKL_NUM_THREADS="1",
                NUMEXPR_NUM_THREADS="1",
                POLARS_MAX_THREADS="1",
            ),
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise RuntimeError("冻结插件运行失败: " + result.stderr[-12000:])
        identities = json.loads(result_file.read_text())
        if not isinstance(identities, list) or not all(
            isinstance(item, str) for item in identities
        ):
            raise ValueError("冻结执行没有返回有效运行身份")
        return identities
