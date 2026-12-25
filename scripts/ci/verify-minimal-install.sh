#!/usr/bin/env bash
# 构建实际 wheel，在全新核心环境核验离线研究与模拟闭环，保留每条命令回执。
set -Eeuo pipefail

script_root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
project_root="$(cd "${script_root}/../.." && pwd)"
output="${1:-${project_root}/temp/minimal-install-pit/install-$(date +%Y%m%dT%H%M%S)-$$}"
mkdir -p "${output}"
output="$(cd "${output}" && pwd)"
if [[ -e "${output}/venv" ]]; then
  echo "验收环境已存在，请选择新的输出目录：${output}" >&2
  exit 2
fi
launcher=()
if [[ "${QRS_DOWNLOAD_LAUNCHER:-}" == "none" ]]; then
  launcher=()
elif [[ -n "${QRS_DOWNLOAD_LAUNCHER:-}" ]]; then
  if [[ ! -x "${QRS_DOWNLOAD_LAUNCHER}" ]]; then
    echo "下载启动器不存在或不可执行：${QRS_DOWNLOAD_LAUNCHER}" >&2
    exit 2
  fi
  launcher=("${QRS_DOWNLOAD_LAUNCHER}")
fi
command -v uv >/dev/null
df -Pk "${output}" > "${output}/disk-before.txt"
"${launcher[@]}" uv venv --python "${QRS_VERIFY_PYTHON:-3.13}" "${output}/venv" > "${output}/venv.log" 2>&1
"${launcher[@]}" uv build --project "${project_root}/backend" --wheel --out-dir "${output}/dist" > "${output}/build.log" 2>&1
wheels=("${output}"/dist/qrs_sven-*.whl)
if [[ ${#wheels[@]} != 1 || ! -f "${wheels[0]}" ]]; then
  echo "构建未交付唯一 qrs-sven wheel" >&2
  exit 2
fi
"${launcher[@]}" uv export --project "${project_root}/backend" --frozen --no-dev --no-emit-project --no-hashes --format requirements-txt > "${output}/constraints.txt" 2> "${output}/constraints.log"
"${launcher[@]}" uv pip install --python "${output}/venv/bin/python" --constraint "${output}/constraints.txt" --dry-run "${wheels[0]}" > "${output}/dependency-plan.log" 2>&1
"${launcher[@]}" uv pip install --python "${output}/venv/bin/python" --constraint "${output}/constraints.txt" "${wheels[0]}" > "${output}/install.log" 2>&1

cd "${output}"
env -u PYTHONPATH -u PYTHONHOME "${output}/venv/bin/python" - "${output}" <<'PY'
"""用实际安装入口逐条验证核心能力，任何输出或依赖边界错误均停止验收。"""

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

from qrs import __version__

root = Path(sys.argv[1])
forbidden = {'vnpy', 'vnpy_ib', 'vnpy_portfoliostrategy', 'qlib', 'torch', 'lightgbm'}
assert all(importlib.util.find_spec(name) is None for name in forbidden)
packages = {d.metadata['Name']: d.version for d in importlib.metadata.distributions()}
assert importlib.metadata.version('qrs-sven') == __version__
wheel = next((root / 'dist').glob('*.whl'))
with zipfile.ZipFile(wheel) as archive:
    assert archive.testzip() is None
(root / 'installed-packages.json').write_text(json.dumps(packages, indent=2, sort_keys=True))
guard = root / 'guard'
guard.mkdir()
(guard / 'sitecustomize.py').write_text('''"""在核心命令子进程中拦截交易及模型模块的任何导入尝试。"""
import importlib.abc
import socket
import sys
class OptionalImportGuard(importlib.abc.MetaPathFinder):
    """核心路径不能隐式调用可选模块，显式能力探针在独立进程验证。"""
    def find_spec(self, fullname, path=None, target=None):
        """只拒绝可选模块，正常核心导入继续标准查找。"""
        if fullname.split('.')[0] in {'vnpy','vnpy_ib','vnpy_portfoliostrategy','qlib','torch','lightgbm'}:
            raise AssertionError('核心路径尝试导入可选模块: ' + fullname)
sys.meta_path.insert(0, OptionalImportGuard())
def refuse_network(*args, **kwargs):
    """依赖安装之后的验收只允许离线读写。"""
    raise AssertionError('离线核心验收尝试建立网络连接')
socket.socket.connect = refuse_network
''')
environment = dict(os.environ, QRS_WORKSPACE=str(root / 'workspace'), QRS_STORAGE_ROOT=str(root / 'workspace/storage'), XDG_STATE_HOME=str(root / 'host-state'), PYTHONPATH=str(guard))
for key in ('QRS_PROJECT_ROOT', 'QRS_RUNTIME_ROOT'):
    environment.pop(key, None)
for key in list(environment):
    if key == 'QRS_PROXY_CONFIG' or key.startswith('QRS_TRANSPORT_'):
        environment.pop(key)
results = {}


def run(name, arguments, *, guarded=True):
    """保存完整标准输出与错误，核验退出码后再交给业务断言。"""
    print(f'[minimal] {name}', flush=True)
    configured = dict(environment)
    if not guarded:
        configured.pop('PYTHONPATH', None)
    # 消融需要逐一重算基线与所有候选，共享开发机上可能超过单条命令的十分钟上限。
    timeout = 1800 if name == 'ablation' else 600
    try:
        result = subprocess.run(
            arguments, env=configured, text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(f'{name} 超时 {timeout}s') from None
    (root / (name + '.stdout')).write_text(result.stdout)
    (root / (name + '.stderr')).write_text(result.stderr)
    if result.returncode:
        raise RuntimeError(f'{name} 失败，退出码 {result.returncode}，详见 {root / (name + ".stderr")}')
    results[name] = {'exit_code': result.returncode}
    return result.stdout


qrs = str(root / 'venv/bin/qrs')
assert 'QRS' in run('help', [qrs, '--help'])
run('init', [qrs, 'init', '--dir', environment['QRS_WORKSPACE']])
doctor = json.loads(run('doctor', [qrs, 'data', 'doctor', '--json']))
assert doctor['network_proxies']['status'] == 'disabled'
assert {'vnpy', 'vnpy_ib'} <= set(doctor['access']['checks']['ibkr']['missing_packages'])
seed = json.loads(run('seed', [qrs, 'demo', 'seed']))
assert seed['synthetic'] is True and seed['universe'] and seed['feeds']
screen = json.loads(run('screen', [qrs, 'factor', 'screen', '--demo', '--json']))
assert screen['status'] == 'completed' and len(screen['factors']) == 5
assert screen['audit']['synthetic'] is True and screen['audit']['lineage']
ablation = json.loads(run('ablation', [qrs, 'factor', 'ablation', '--demo', '--json']))
assert ablation['status'] == 'completed' and ablation['audit']['synthetic'] is True
assert ablation['ablation']['baseline_keys'] and len(ablation['ablation']['candidates']) == 4
demo_help = run('demo-help', [qrs, 'demo', '--help'])
assert 'seed' in demo_help and 'stage3' not in demo_help
network = json.loads(run('network', [qrs, 'network', 'status', '--json']))
assert network['enabled'] is False and network['profiles'] == []
probe = textwrap.dedent('''
    """零外部账户核验正式模拟部署、成交与持久停单。"""
    import hashlib,json,sys
    from datetime import UTC,datetime
    from pathlib import Path
    import yaml
    from typer.testing import CliRunner
    from qrs.cli.app import app
    from qrs.brokers.contracts import BrokerOrderRequest,BrokerQuote
    from qrs.config import get_settings
    from qrs.deployment.runtime.broker_runtime import BrokerDeploymentSession
    from qrs.deployment.definition.deployment_registry import Deployments
    from qrs.deployment.definition.manifest import load_deployment_manifest
    root=Path(sys.argv[1])
    raw=dict(deployment_id='minimal-paper',strategy_id='donchian_breakout',release_id='minimal-core',account_digest=hashlib.sha256(b'minimal-paper').hexdigest()[:20],broker=dict(kind='paper_sim',parameters=dict(database=str(root/'storage/paper.sqlite3'),initial_cash='1000',account_id='minimal-paper',symbols={'TEST':dict(symbol='TEST',contract_size=1,volume_min=1,volume_step=1,price_tick='0.01',currency='USD')})),risk_limits=dict(max_order_notional=200),execution_policy=dict(allow_order_submission=True),observation_only=False)
    path=root/'deployments/minimal-paper/deployment.yaml'
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(raw))
    runner=CliRunner()
    created=runner.invoke(app,['deployment','register-manifest',str(path),'--name','最小安装模拟验收'])
    assert created.exit_code==0,created.output
    settings=get_settings()
    Deployments(settings).transition('minimal-paper','active','隔离工程模拟')
    owner=runner.invoke(app,['deployment','account-owner',str(path),'claim','--confirm'])
    assert owner.exit_code==0,owner.output
    broker=BrokerDeploymentSession(settings,load_deployment_manifest(path))
    broker.connect()
    broker.arm(confirm=True)
    broker.broker.process_quote(BrokerQuote(symbol='TEST',bid=99,ask=100,observed_at=datetime.now(UTC)))
    fill=broker.submit_order(BrokerOrderRequest(client_order_id='minimal-buy',symbol='TEST',side='buy',quantity=1,order_type='market'))
    assert fill.state=='filled' and broker.broker.account_snapshot().cash==900
    halted=runner.invoke(app,['deployment','halt','minimal-paper','--reason','最小安装验收'])
    assert halted.exit_code==0 and json.loads(halted.stdout)['state']=='halted'
    broker.disconnect()
    restored=BrokerDeploymentSession(settings,load_deployment_manifest(path))
    restored.connect()
    assert restored.kill_switch.status().state=='halted' and restored.broker.positions()[0].quantity==1
    resumed=runner.invoke(app,['deployment','resume','minimal-paper','--confirm'])
    assert resumed.exit_code==0 and json.loads(resumed.stdout)['state']=='armed'
    restored.disconnect()
    print(json.dumps(dict(cash='900',quantity='1',halt_persisted=True)))
''')
paper = json.loads(run('paper', [sys.executable, '-c', probe, environment['QRS_WORKSPACE']]))
assert paper == {'cash': '900', 'quantity': '1', 'halt_persisted': True}
negative = textwrap.dedent('''
    """显式选择 VN.py 策略时必须给出可操作的安装指引。"""
    from qrs.strategy.definition.registry import get_strategy
    from qrs.brokers.registry import create_broker
    actions = [
        (lambda: get_strategy('multi_factor_rank')[1].vnpy_template(), 'vnpy'),
        (lambda: create_broker('ibkr'), 'ibkr'),
    ]
    for action, extra in actions:
        try:
            action()
        except ImportError as error:
            assert 'qrs-sven[' + extra + ']' in str(error), str(error)
            print(str(error))
        else:
            raise AssertionError('缺少交易扩展时错误启用能力')
''')
run('optional-error', [sys.executable, '-c', negative], guarded=False)
report = dict(status='passed', distribution='qrs-sven', wheel_size=wheel.stat().st_size, wheel_sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(), package_count=len(packages), forbidden_modules_absent=sorted(forbidden), commands=results, paper=paper, experiment_id=screen['experiment_id'], run_id=screen['run_id'])
(root / 'receipt.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
print(json.dumps({'status':'passed','receipt':str(root/'receipt.json')}, ensure_ascii=False))
PY
