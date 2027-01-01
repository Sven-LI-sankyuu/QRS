"""在空目录初始化独立工作区，以显式配置隔离源码、存储与账户凭据。

初始化只创建本地骨架；可选演示通过正式数据发布服务保存固定种子的合成样本。
"""

import hashlib
import os
import re
import secrets
import shutil
from pathlib import Path

from qrs.config import Settings, get_settings
from qrs.io import read_yaml, write_json, write_yaml
from qrs.workspace_git import initialize_git, provenance

ENVIRONMENT_EXAMPLE = """# 零密钥源说明
# 离线演示和本地文件无需外部密钥。公开归档仍需核对网络、使用条款和版本覆盖。

# 合规标识 · SEC 通用请求填写应用名和联系邮箱，具体任务另核对 contact_email
SEC_USER_AGENT=

# 免费与分级注册 · 仅填所需用途，进程环境优先
FRED_API_KEY=
MASSIVE_API_KEY=
# Alpaca 历史行情需要成对密钥，当前资产目录另需官方 v2 端点
ALPACA_API_KEY=
ALPACA_API_SECRET=
ALPACA_API_ENDPOINT=

# 券商与客户端 · 下列名称仅供参考，在对应进程中设置
# IBKR 历史行情使用模拟网关或 TWS，端口按客户端实际设置
# QRS_IBKR_PAPER_HOST QRS_IBKR_PAPER_PORT
# QRS_IBKR_PAPER_CLIENT_ID QRS_IBKR_PAPER_ACCOUNT
# Alpaca 实时流在进程中读取 ALPACA_API_KEY 和 ALPACA_API_SECRET
# MT5 已有回测包无需登录。仅桥接服务进程读取 QRS_MT5_BRIDGE_TOKEN
# 连接档案、Flex 对账和实盘授权独立管理，勿在这里保存交易密码。

# 消息通知 · 默认关闭，核对 configs/notifications 的开关和渠道引用
# 启用签名时在渠道声明 secret_env: FEISHU_BOT_SECRET
FEISHU_BOT_WEBHOOK=
FEISHU_BOT_SECRET=
"""


def initialize_workspace(
    directory: Path, *, with_demo: bool = False, with_examples: bool = False
) -> dict:
    """拒绝覆盖非空目录，完整写出配置后再执行显式请求的演示发布。"""
    directory = directory.expanduser().resolve()
    installed = get_settings(for_init=True)
    samples = (
        installed.backend_root / "examples"
        if installed.backend_root.name == "_distribution"
        else installed.backend_root.parent / "workspaces/examples"
    )
    if directory.is_relative_to(samples) or any(
        parent.parts[-2:] == ("workspaces", "examples")
        and (parent.parents[1] / "release/public-manifest.yaml").is_file()
        for parent in (directory, *directory.parents)
    ):
        raise ValueError("请在公开案例目录之外初始化用户工作区")
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise FileExistsError("初始化目标必须为空目录")
    if not shutil.which("git"):
        raise RuntimeError("初始化独立工作区需要 Git，请安装后重试")
    directory.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        installed.backend_root, directory / "storage", workspace_root=directory
    )
    settings.ensure_directories()
    write_json(
        directory / "qrs-workspace.json", {"schema_version": "1.0", "entries": {}}
    )
    directories = (
        "strategies",
        "factors",
        "experiments",
        "deployments",
        "data_sources",
        "extensions",
        "configs/accounts",
    )
    for name in directories:
        (directory / name).mkdir(parents=True)
    (directory / "pyproject.toml").write_text(
        """[project]
name = "qrs-workspace"
version = "0.1.0"
requires-python = ">=3.13"
dependencies = []
"""
    )
    (directory / "uv.lock").write_text(
        """version = 1
revision = 3
requires-python = ">=3.13"

[[package]]
name = "qrs-workspace"
version = "0.1.0"
source = { virtual = "." }
"""
    )
    (directory / ".env.example").write_text(ENVIRONMENT_EXAMPLE)
    (directory / ".gitignore").write_text(
        ".env\n.env.*\n!.env.example\n/configs/network/proxy.yaml\n*.env\n.qrs/\n.runtime/\nstorage/\n.venv/\n__pycache__/\n*.pyc\n*.log\n*.sqlite*\n*.db\n*.pem\n*.key\n*.p12\n*.pfx\nid_rsa\nid_ed25519\nsecrets/\ncredentials/\n"
    )
    write_yaml(
        directory / "configs/network/proxy.yaml.example",
        {"enabled": False, "profiles": {}},
    )
    write_yaml(
        directory / "configs/notifications/settings.yaml",
        {
            "enabled": False,
            "site_url": None,
            "delivery_since": None,
            "data_alerts": True,
            "market_watch": True,
            "service_alerts": True,
            "display_timezone": "Asia/Shanghai",
            "defaults": {
                "enabled": True,
                "fills": True,
                "risk": True,
                "runtime": True,
                "premarket": True,
                "close": True,
            },
        },
    )
    write_yaml(
        directory / "configs/notifications/channels.yaml",
        {
            "channels": [
                {
                    "channel_id": "feishu-default",
                    "adapter": "feishu_webhook",
                    "webhook_env": "FEISHU_BOT_WEBHOOK",
                }
            ]
        },
    )
    write_yaml(
        directory / "configs/notifications/routes.yaml",
        {
            "routes": [
                {
                    "environment": ["paper", "live", "platform"],
                    "alert_tier": ["L0", "L1", "L2"],
                    "channel_ids": ["feishu-default"],
                    "silent_when_paused": True,
                }
            ]
        },
    )
    result = {
        "status": "initialized",
        "workspace": str(directory),
        "synthetic": with_demo,
        "activate": {"QRS_WORKSPACE": str(directory)},
    }
    if with_demo:
        from qrs.data.assets.demo.demo_fixture import seed_demo

        result["demo"] = seed_demo(settings)
        write_yaml(
            directory / "deployments/demo-paper/deployment.yaml", demo_manifest()
        )
    if with_examples:
        copies = {
            "classic_channel/strategy.py": "strategies/channel/strategy.py",
            "custom_factor_plugin/src/qrs_example_factor/__init__.py": (
                "factors/momentum.py"
            ),
            "classic_channel/run.py": "examples/classic_channel/run.py",
            "classic_channel/prices.csv": "examples/classic_channel/prices.csv",
            **{
                f"protected_equity/{file}": f"examples/protected_equity/{file}"
                for file in ("strategy.py", "clock.py", "continuity.py", "run.py")
            },
        }
        for template, relative in copies.items():
            dest = directory / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(samples / template, dest)
        paper = read_yaml(samples / "classic_channel/deployment.yaml")
        account = "channel-" + secrets.token_hex(12)
        paper["broker"]["parameters"]["account_id"] = account
        paper["account_digest"] = hashlib.sha256(account.encode()).hexdigest()[:20]
        write_yaml(directory / "deployments/channel_paper/deployment.yaml", paper)
        write_json(
            directory / "qrs-workspace.json",
            {
                "schema_version": "1.0",
                "entries": {
                    "strategy": {
                        "example_channel": {"source": "strategies/channel/strategy.py"}
                    },
                    "factor": {"example_momentum": {"source": "factors/momentum.py"}},
                },
            },
        )
    # 占位符只属于用户仓，使本地 Git 检出首个提交后仍有完整的目录骨架。
    for name in directories:
        folder = directory / name
        if not any(folder.iterdir()):
            (folder / ".gitkeep").touch()
    result["git"] = initialize_git(directory)
    return result


def demo_manifest() -> dict:
    """生成只能连接工程模拟账户的部署清单，订单授权默认关闭。"""
    return {
        "deployment_id": "demo-paper",
        "release_id": "synthetic-demo-v1",
        "environment": "paper",
        "account_digest": hashlib.sha256(b"qrs-demo-paper").hexdigest()[:20],
        "broker": {
            "kind": "paper_sim",
            "parameters": {
                "database": "../../storage/demo-paper.sqlite3",
                "initial_cash": "10000",
                "account_id": "qrs-demo-paper",
                "symbols": {
                    "SYN00": {
                        "symbol": "SYN00",
                        "contract_size": 1,
                        "volume_min": 1,
                        "volume_step": 1,
                        "price_tick": "0.01",
                        "currency": "USD",
                    }
                },
            },
        },
        "risk_limits": {"max_order_notional": 1000},
        "execution_policy": {"allow_order_submission": False},
        "observation_only": True,
    }


def register(settings, kind, name):
    """显式发布一个独立版本；失败保留既有描述和冻结版本。"""
    from qrs.io import file_lock, read_json
    from qrs.plugins import _discover
    from qrs.storage.plugin_snapshots import freeze_plugins, verify_plugin_snapshot
    from qrs.storage.workspace_sources import DOMAINS, local_snapshot, snapshot_root

    if kind not in DOMAINS or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
        raise ValueError("登记类型或身份无效")
    domain, group = DOMAINS[kind]
    if kind == "broker":
        from qrs.brokers.registry import ADAPTERS

        if name in ADAPTERS:
            raise ValueError("扩展身份与内置实现冲突")
    if kind == "engine" and name in {"vnpy", "qrs_parity", "mt5"}:
        raise ValueError("扩展身份与内置实现冲突")
    if kind == "factor":
        from qrs.factor.definition.registry import FACTORS

        if name in FACTORS:
            raise ValueError("登记身份与内置实现冲突")
    if kind == "strategy":
        from qrs.strategy.definition.registry import STRATEGIES, mt5_registrations

        if name in STRATEGIES or name in mt5_registrations(settings):
            raise ValueError("登记身份与内置实现冲突")
    root = settings.workspace_root
    if root is None:
        raise ValueError("请先选择已初始化的 QRS_WORKSPACE")
    spec = (
        read_json(root / "qrs-workspace.json")
        .get("entries", {})
        .get(kind, {})
        .get(name)
    )
    installed = _discover(os.environ.get("QRS_PLUGIN_PATHS", ""), "")[group].get(name)
    if (spec is None) == (installed is None):
        raise ValueError("入口缺失或工作区与已安装插件身份冲突")
    dest = settings.storage_root / domain / "registrations" / name
    with file_lock(dest / ".register.lock"):
        ref = (
            local_snapshot(settings, group, name, spec)
            if spec is not None
            else freeze_plugins(
                settings,
                identities={name},
                deployment_hook=name if kind == "hook" else None,
                explicit_entries=[installed],
            )
        )
        manifest = verify_plugin_snapshot(
            snapshot_root(settings) / ref["sha256"] / "manifest.json"
        )
        descriptor = next(
            i for i in manifest["plugins"] if i["name"] == name and i["group"] == group
        )
        row = {"snapshot": ref["sha256"], "plugin": descriptor}
        version = dest / "versions" / (ref["sha256"] + ".json")
        if version.exists() and read_json(version) != row:
            raise ValueError("已有登记版本与内容不一致")
        if not version.exists():
            write_json(version, row)
        row["registered_git"] = provenance(
            root, ["qrs-workspace.json", *descriptor.get("workspace_files", {})]
        )
        from qrs.storage.atomic import atomic_json

        atomic_json(dest / "current.json", row)
        return {"kind": kind, "name": name, "version": ref["sha256"]}


def retire(settings, kind, name, version):
    """按版本撤下工作区当前入口，历史登记、实验和发布继续引用既有快照。"""
    from qrs.io import file_lock, read_json
    from qrs.plugins import _discover
    from qrs.storage.plugin_snapshots import verify_plugin_snapshot
    from qrs.storage.workspace_sources import DOMAINS, snapshot_root

    if kind not in DOMAINS or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name):
        raise ValueError("登记类型或身份无效")
    domain, group = DOMAINS[kind]
    if name in _discover(os.environ.get("QRS_PLUGIN_PATHS", ""), "")[group]:
        raise ValueError("请先卸载声明同名入口的插件")
    dest = settings.storage_root / domain / "registrations" / name
    from qrs.storage.locking import exclusive_lock

    with (
        file_lock(dest / ".register.lock"),
        exclusive_lock(settings.storage_root / "deployments/registry.lock"),
    ):
        if kind == "strategy":
            from qrs.deployment.definition.deployment_registry import Deployments

            if any(
                item.environment == "live" and item.strategy_id == name
                for item in Deployments(settings).all()
            ):
                raise ValueError("实盘部署仍引用该策略，不能撤下当前登记")
        current, retired = dest / "current.json", dest / "retired.json"
        row = read_json(current if current.is_file() else retired)
        if row["snapshot"] != version:
            raise ValueError("当前入口版本与指定版本不符")
        history = read_json(dest / "versions" / (version + ".json"))
        if any(history[key] != row[key] for key in ("snapshot", "plugin")):
            raise ValueError("归档入口的历史版本与当前记录不符")
        verify_plugin_snapshot(
            snapshot_root(settings) / version / "manifest.json",
            expected_digest=version,
            verify_dependencies=False,
        )
        if current.is_file():
            current.replace(retired)
    return {"kind": kind, "name": name, "version": version, "status": "retired"}
