"""两资产定时轮换。只在已完成分钟中选强者，用成交净量维护保护，反转后平仓。"""

from datetime import timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from qrs.brokers.contracts import EntryCondition
from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.adapters.vnpy.signals import SignalPortfolio
from qrs.strategy.definition.contracts import StrategyCompatibility, StrategyDefinition


class Parameters(BaseModel):
    """合成数据使用整股和统一的保护价。"""

    model_config = ConfigDict(extra="forbid")
    quantity: int = Field(default=5, gt=0, description="合成资产单笔买入股数")
    stop: int = Field(default=9, gt=0, description="保护性止损价格，单位为美元")


class Rotation:
    """同一份规则用于冻结事件实验与本地模拟部署。"""

    def __init__(self, **settings):
        """只持有规则所需状态，没有券商连接。"""
        self.params = Parameters(**settings)
        self.state = dict(
            previous={},
            held=None,
            quantity=0,
            stop=None,
            sequence=0,
            entry=None,
            exiting=False,
        )

    @staticmethod
    def vnpy_template():
        """声明原生组合与订单能力。"""
        return Portfolio

    @staticmethod
    def run_sparse_backtest(settings, config):
        """选择合成分钟独立撮合，历史成交量模型与持续模拟分开核对。"""
        from qrs.data.research.mixed import load_mixed_dataset
        from qrs.experiment.backtest.engines.vnpy.signals import run_account_events

        rows = load_mixed_dataset(settings, config.data).tables["events"]
        return run_account_events(
            rows, config, Portfolio, exchange="SMART", currency="USD"
        )

    def dump_state(self):
        """平台保存订单和成交，规则只保存业务状态。"""
        return self.state.copy()

    def load_state(self, state):
        """中断后复用检查点。"""
        if state:
            if state.keys() != self.state.keys():
                raise ValueError("轮换检查点缺项")
            self.state = state.copy()

    def quote_symbols(self, features):
        """只需当前两只合约。"""
        return tuple(features["closes"])

    def identity(self, kind):
        """每个动作仅分配一次确定性身份。"""
        self.state["sequence"] += 1
        return f"{kind}-{self.state['sequence']}"

    def on_bar(self, context):
        """两只资产均有完整收盘价时比较收益率，反转后只减仓。"""
        st = self.state
        at = context.decision_at
        prices = context.features["closes"]
        previous, st["previous"] = st["previous"], prices
        if len(prices) != 2 or min(prices.values()) <= 0:
            raise ValueError("需要两只资产的正价格")
        if not previous or st["exiting"] or st["entry"]:
            return []
        scores = {k: v / previous[k] for k, v in prices.items()}
        if len(set(scores.values())) == 1:
            return []
        leader = max(scores, key=scores.get)
        if st["held"] == leader:
            return []
        if st["quantity"]:
            st["exiting"] = True
            cancel = self.identity("cancel")
            common = dict(
                symbol=st["held"],
                quantity=st["quantity"],
                side="sell",
                reduce_only=True,
                effective_at=at,
                expires_at=at + timedelta(minutes=2),
            )
            return [
                OrderIntent(
                    **common,
                    client_order_id=cancel,
                    action="cancel",
                    target_client_order_id=st["stop"],
                    order_type="stop",
                    stop_price=self.params.stop,
                ),
                OrderIntent(
                    **common,
                    client_order_id=self.identity("exit"),
                    order_type="limit",
                    limit_price=prices[st["held"]],
                    after_client_order_ids=(cancel,),
                ),
            ]
        if scores[leader] <= 1:
            return []
        quote = context.quotes.get(leader)
        if (
            quote is None
            or quote.ask < Decimal(str(prices[leader]))
            or quote.bid <= self.params.stop
        ):
            return []
        client = self.identity("entry")
        st["entry"] = client
        # 最后一段短窗口故意使用被动报价，等待自然到期。
        expires = at + timedelta(seconds=context.features["valid_seconds"])
        return [
            OrderIntent(
                client_order_id=client,
                symbol=leader,
                side="buy",
                quantity=self.params.quantity,
                order_type="limit",
                limit_price=prices[leader],
                effective_at=at,
                expires_at=expires,
                condition=EntryCondition(
                    identity=client,
                    symbol=leader,
                    eligible_at=context.available_at,
                    expires_at=expires,
                    minimum_ask=prices[leader],
                    protective_stop=self.params.stop,
                ),
            )
        ]

    def on_order(self, order, *, at):
        """原始入场终结前不启动第二笔入场。"""
        if order.request.client_order_id == self.state["entry"] and order.state in {
            "canceled",
            "filled",
            "rejected",
        }:
            self.state["entry"] = None
        return []

    def on_fill(self, entry, *, at):
        """以实际累计股数建立或修改同一张保护票。"""
        st = self.state
        st["quantity"] += int(entry.quantity)
        if not st["quantity"]:
            st.update(held=None, stop=None, exiting=False)
            return []
        if entry.quantity < 0:
            return []
        prior = st["stop"]
        st.update(held=entry.symbol, stop=self.identity("stop"))
        return [
            OrderIntent(
                client_order_id=st["stop"],
                symbol=st["held"],
                side="sell",
                quantity=st["quantity"],
                order_type="stop",
                stop_price=self.params.stop,
                reduce_only=True,
                time_in_force="gtc",
                effective_at=at,
                expires_at=at + timedelta(days=1),
                action="replace" if prior else "submit",
                target_client_order_id=prior,
            )
        ]


class Portfolio(SignalPortfolio):
    """两端均要求限价、止损与同票修改。"""

    required_order_types = ("limit", "stop")
    requires_order_modification = True
    rule_factory = staticmethod(Rotation)


def register():
    """通过工作区策略登记入口声明能力。"""
    return (
        StrategyDefinition(
            strategy_id="timed_rotation",
            name="定时轮换",
            description="用已完成的两资产分钟比较收益。限价入场，保护已成交净量，强弱反转后先撤保护再平仓。仅用于合成账户验收，行情跳空或委托未成交会造成偏差。",
            strategy_functional_kind="independent",
            strategy_business_family="trend",
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["mixed", "1m"],
                modes=["backtest", "paper"],
            ),
            data_requirements=["两只资产的完整分钟和显式双边报价"],
            default_parameters=Parameters().model_dump(),
            backtest_engines=("vnpy",),
        ),
        Rotation,
        Parameters,
    )
