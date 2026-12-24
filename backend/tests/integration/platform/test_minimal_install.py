"""验证核心公共导入、显式扩展错误和正式 wheel 分发合同，禁止交易依赖预加载。"""

import json
import os
import subprocess
import sys
import textwrap
import tomllib

from support.paths import BACKEND_ROOT


def test_core_commands_and_query_do_not_import_optional_engines(tmp_path):
    """即使开发环境已装 VN.py，核心 CLI 与查询构造也不能尝试加载它。"""
    script = textwrap.dedent('''
        import importlib.abc,json,sys
        class Block(importlib.abc.MetaPathFinder):
            """阻止任意可选交易或模型导入尝试。"""
            def find_spec(self, fullname, path=None, target=None):
                """核心命令中的一次越界导入也应使测试失败。"""
                forbidden = {
                    'vnpy', 'vnpy_ib', 'vnpy_portfoliostrategy',
                    'qlib', 'torch', 'lightgbm',
                }
                if fullname.split('.')[0] in forbidden:
                    raise AssertionError('unexpected_optional_import:' + fullname)
        sys.meta_path.insert(0,Block())
        from typer.testing import CliRunner
        from qrs.cli.app import app
        from qrs.config import get_settings
        from qrs.api.queries.service import QueryService
        from qrs.experiment.definition.index import Registry
        from qrs.brokers.adapters.simulated.broker import PaperSimBroker
        from qrs.strategy.definition.registry import get_strategy
        settings=get_settings()
        query=QueryService(settings,Registry(settings))
        assert query.strategies()
        assert query.strategy('multi_factor_rank')['parameter_schema']
        engines = get_strategy('donchian_breakout')[0].backtest_engines
        assert engines == ('vnpy',)
        assert 'factor_evaluation' not in {r['strategy_id'] for r in query.strategies()}
        runner=CliRunner()
        commands = [
            ['--help'], ['data', 'doctor', '--json'],
            ['network', 'status', '--json'],
        ]
        for args in commands:
            result=runner.invoke(app,args)
            assert result.exit_code==0,(args,result.output,result.exception)
        forbidden = {'vnpy', 'vnpy_ib', 'vnpy_portfoliostrategy'}
        assert not any(name.split('.')[0] in forbidden for name in sys.modules)
        print(json.dumps({'status':'passed','forbidden_loaded':False}))
    ''')
    environment = {**os.environ, "QRS_STORAGE_ROOT": str(tmp_path / "storage")}
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"status": "passed", "forbidden_loaded": False}


def test_explicit_engine_import_has_installation_guidance():
    """缺少可选模块时，所选回测策略的错误须指出正式分发名与扩展。"""
    script = textwrap.dedent('''
        import importlib.abc,sys
        class Missing(importlib.abc.MetaPathFinder):
            """模拟本地完全未安装交易扩展。"""
            def find_spec(self, fullname, path=None, target=None):
                """只模拟缺少 VN.py，不隐藏程序其他错误。"""
                forbidden = {'vnpy','vnpy_ib','vnpy_portfoliostrategy','ibapi'}
                if fullname.split('.')[0] in forbidden:
                    raise ModuleNotFoundError('not_installed',name=fullname)
        sys.meta_path.insert(0,Missing())
        from qrs.strategy.definition.registry import get_strategy
        from qrs.brokers.registry import create_broker
        actions = [
            (lambda: get_strategy('multi_factor_rank')[1].vnpy_template(), 'vnpy'),
            (lambda: create_broker('ibkr'), 'ibkr'),
        ]
        for action, extra in actions:
            try: action()
            except ImportError as error:
                assert 'qrs-sven['+extra+']' in str(error),str(error)
            else: raise AssertionError('缺依赖时错误成功')
        print('passed')
    ''')
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "passed"


def test_distribution_and_extras_are_declared_once():
    """核心无交易、QLib 或 Torch 依赖，扩展组与新旧命令入口真实声明。"""
    backend = BACKEND_ROOT
    project = tomllib.loads((backend / "pyproject.toml").read_text())["project"]
    assert project["name"] == "qrs-sven"
    assert project["scripts"] == {
        "qrs": "qrs.cli.app:main",
        "qrs-account": "qrs.brokers.accounts.control:main",
    }
    assert not any(
        dep.startswith(("vnpy", "qlib", "torch", "lightgbm"))
        for dep in project["dependencies"]
    )
    extras = project["optional-dependencies"]
    assert {"vnpy", "ibkr", "ml", "full"} <= set(extras)
    assert any(dep.startswith("lightgbm") for dep in extras["ml"])
    assert any(dep.startswith("scikit-learn") for dep in extras["ml"])
