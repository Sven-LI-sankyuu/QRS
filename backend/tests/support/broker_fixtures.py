"""提供阶段四隔离账户、模拟报价与真实环回 HTTP 所需的假 MT5 后端。"""

import hashlib
from datetime import UTC, datetime

from qrs.brokers.contracts import BrokerSymbolSpec
from qrs.config import Settings
from qrs.deployment.definition.deployment_registry import Deployment, Deployments
from qrs.deployment.definition.manifest import DeploymentManifest


def symbol_spec():
    """使用整数单位和一分钱报价步长。"""
    return BrokerSymbolSpec(
        symbol="TEST",
        contract_size=1,
        volume_min=1,
        volume_step=1,
        price_tick="0.01",
        currency="USD",
    )


def registered_manifest(tmp_path, *, account_id=None):
    """只在临时存储创建可交易模拟部署，复用正式策略登记。"""
    settings = Settings(tmp_path / "backend", tmp_path / "storage")
    settings.backend_root.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    account_id = account_id or "stage4-" + tmp_path.name
    digest = hashlib.sha256(account_id.encode()).hexdigest()[:20]
    deployment = Deployment(
        deployment_id="stage4-paper",
        name="阶段四模拟验收",
        strategy_id="multi_factor_rank",
        environment="paper",
        account_digest=digest,
        currency="USD",
        started_at=now,
        baseline_at=now,
    )
    registry = Deployments(settings)
    registry.create(deployment)
    registry.transition(deployment.deployment_id, "active", "隔离模拟测试")
    manifest = DeploymentManifest(
        deployment_id=deployment.deployment_id,
        strategy_id=deployment.strategy_id,
        release_id="stage4-test",
        account_digest=digest,
        broker={
            "kind": "paper_sim",
            "parameters": {
                "database": str(tmp_path / "paper.sqlite3"),
                "account_id": account_id,
                "initial_cash": "1000",
                "symbols": {"TEST": symbol_spec().model_dump(mode="json")},
            },
        },
        risk_limits={"max_order_notional": 500},
        execution_policy={"allow_order_submission": True},
        observation_only=False,
    )
    return settings, manifest


class FakeMT5:
    """保持官方函数签名和关键原生字段，不替代 HTTP 协议。"""

    def __init__(self):
        """预置同账户两个 magic 的持仓、委托和成交。"""
        self.mode, self.login = 2, 12345
        self.server = "Demo-A"
        self.trade_mode = 0
        self.now_ms = int(datetime.now(UTC).timestamp() * 1000)
        self.sent = []
        self.positions = [
            dict(
                ticket=1,
                identifier=1,
                magic=71,
                symbol="TEST",
                type=0,
                volume=0.2,
                price_open=100,
                profit=2,
            ),
            dict(
                ticket=2,
                identifier=2,
                magic=99,
                symbol="TEST",
                type=1,
                volume=0.3,
                price_open=100,
                profit=3,
            ),
        ]
        self.orders = [
            dict(
                ticket=11,
                magic=71,
                symbol="TEST",
                type=2,
                comment="limit-1",
                volume_initial=0.3,
                volume_current=0.2,
                price_open=90,
                type_time=0,
            ),
            dict(
                ticket=12,
                magic=99,
                symbol="TEST",
                type=3,
                comment="foreign",
                volume_initial=0.2,
                volume_current=0.2,
                price_open=110,
                type_time=0,
            ),
        ]
        self.deals = [
            dict(
                ticket=21,
                magic=71,
                symbol="TEST",
                type=1,
                volume=0.1,
                price=101,
                profit=10,
                commission=-1,
                swap=-2,
                fee=-0.5,
                time_msc=self.now_ms,
                position_id=1,
            ),
            dict(
                ticket=22,
                magic=99,
                symbol="TEST",
                type=0,
                volume=0.2,
                price=100,
                profit=0,
                commission=0,
                swap=0,
                fee=0,
                time_msc=self.now_ms,
                position_id=2,
            ),
            dict(
                ticket=23,
                magic=0,
                symbol="",
                type=2,
                volume=0,
                price=0,
                profit=1000,
                commission=0,
                swap=0,
                fee=0,
                time_msc=self.now_ms,
                position_id=0,
            ),
        ]

    def account_info(self):
        """返回账户身份、模式和真实权限字段。"""
        return dict(
            login=self.login,
            server=self.server,
            trade_mode=self.trade_mode,
            margin_mode=self.mode,
            currency="USD",
            balance=1000,
            equity=1005,
            margin_free=900,
            trade_allowed=True,
            trade_expert=True,
        )

    def terminal_info(self):
        """返回终端连接和自动交易权限。"""
        return dict(connected=True, trade_allowed=True, tradeapi_disabled=False)

    def symbol_select(self, symbol, selected):
        """只有测试标的存在。"""
        return symbol == "TEST" and selected

    def symbol_info(self, symbol):
        """包含最小手数、步长、上限、乘数及填充位掩码。"""
        return dict(
            volume_min=0.1,
            volume_max=10,
            volume_step=0.1,
            trade_tick_size=0.01,
            trade_contract_size=100,
            filling_mode=2,
            trade_exemode=2,
            currency_profit="USD",
        )

    def symbol_info_tick(self, symbol):
        """毫秒时间用于检验行情新鲜度。"""
        return dict(bid=100, ask=101, time_msc=self.now_ms)

    def positions_get(self, symbol=None, ticket=None):
        """按官方可选参数返回原生完整仓位。"""
        return [
            r
            for r in self.positions
            if (symbol is None or r["symbol"] == symbol)
            and (ticket is None or r["ticket"] == ticket)
        ]

    def orders_get(self, ticket=None, symbol=None):
        """模拟终端返回不同 magic 的委托。"""
        return [
            r
            for r in self.orders
            if (ticket is None or r["ticket"] == ticket)
            and (symbol is None or r["symbol"] == symbol)
        ]

    def history_deals_get(self, *args, position=None):
        """持仓历史查询独立于日期查询。"""
        return [
            r for r in self.deals if position is None or r["position_id"] == position
        ]

    def history_orders_get(self, start, end):
        """历史订单保留原生时间字段。"""
        return [{**r, "time_setup_msc": self.now_ms} for r in self.orders]

    def order_send(self, request):
        """记录真实桥接映射后的原生请求，返回已成交结果。"""
        self.sent.append(request)
        return dict(
            retcode=10009,
            order=31,
            deal=41,
            volume=request.get("volume", 0),
            price=request.get("price", 0),
        )
