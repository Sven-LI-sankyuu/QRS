"""在空目录初始化独立工作区，以显式配置隔离源码、存储与账户凭据。

初始化只创建本地骨架；可选演示通过正式数据发布服务保存固定种子的合成样本。
"""

import hashlib
import secrets
from pathlib import Path

from qrs.config import Settings, get_settings
from qrs.io import write_json, write_private_bytes, write_yaml

ENVIRONMENT_EXAMPLE = """# 数据源按需申请，空值表示未配置；合成演示无需密钥。
# Massive: https://massive.com/dashboard/api-keys
MASSIVE_API_KEY=
# Alpaca: https://app.alpaca.markets/
ALPACA_API_KEY=
ALPACA_API_SECRET=
ALPACA_API_ENDPOINT=
# FRED: https://fred.stlouisfed.org/docs/api/api_key.html
FRED_API_KEY=
# SEC: https://www.sec.gov/about/developer-resources
SEC_USER_AGENT=
# IBKR: https://www.interactivebrokers.com/en/trading/ib-api.php
IBKR_PAPER_ACCOUNT=
IBKR_PAPER_HOST=127.0.0.1
IBKR_PAPER_PORT=4002
IBKR_LIVE_ACCOUNT=
IBKR_LIVE_HOST=127.0.0.1
IBKR_LIVE_PORT=4001
IBKR_FLEX_TOKEN=
IBKR_FLEX_QUERY_ID=
# 可选 MT5 桥接，终端和行情使用条件由供应商决定。
MT5_LOGIN=
MT5_PASSWORD=
MT5_SERVER=
"""


def initialize_workspace(directory: Path, *, with_demo: bool = False) -> dict:
    """拒绝覆盖非空目录，完整写出配置后再执行显式请求的演示发布。"""
    directory = directory.expanduser().resolve()
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        raise FileExistsError("初始化目标必须为空目录")
    directory.mkdir(parents=True, exist_ok=True)
    installed = get_settings()
    settings = Settings(
        installed.backend_root, directory / "storage", workspace_root=directory
    )
    settings.ensure_directories()
    write_json(directory / "qrs-workspace.json", {"schema_version": "1.0"})
    (directory / ".env.example").write_text(ENVIRONMENT_EXAMPLE)
    (directory / ".gitignore").write_text(".env\n.qrs/\nstorage/\n")
    write_private_bytes(
        directory / ".qrs/control-token", secrets.token_hex(32).encode() + b"\n"
    )
    write_yaml(
        directory / "configs/network/proxy.yaml.example",
        {"enabled": False, "profiles": {}},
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
        write_yaml(directory / "deployment.yaml", demo_manifest())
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
                "database": "storage/demo-paper.sqlite3",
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
