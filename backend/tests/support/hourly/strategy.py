"""小时双均线。历史和持续部署共用收盘输入、成交反馈与固定标的单位。"""

from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from qrs.brokers.orders.intent import OrderIntent
from qrs.strategy.adapters.vnpy.signals import SignalPortfolio
from qrs.strategy.decision_cores import dual_moving_average_weights
from qrs.strategy.definition.contracts import StrategyCompatibility, StrategyDefinition


class Parameters(BaseModel):
    """窗口以已收盘小时柱计，数量以标的单位计。"""

    model_config = ConfigDict(extra="forbid")
    fast: int = Field(default=3, gt=0, description="快速均线窗口")
    slow: int = Field(default=8, gt=1, description="慢速均线窗口")
    units: int = Field(default=1, gt=0, description="持有的标准标的单位")


class Hourly:
    """单品种净多头。持有时不追单，回报与实仓不符时禁止新增动作。"""

    supports_linear_contract = True

    def __init__(self, **settings):
        """初始化空仓和价格窗口。"""
        self.params = Parameters(**settings)
        if self.params.fast >= self.params.slow:
            raise ValueError("均线窗口顺序错误")
        self.state = dict(
            closes=[],
            last=None,
            quantity="0",
            target=0,
            pending=None,
            fills=[],
            fees=[],
            cash=None,
            observations=[],
        )

    @staticmethod
    def vnpy_template():
        """选择同一原生组合模板。"""
        return Portfolio

    @staticmethod
    def run_sparse_backtest(settings, config):
        """在真实输入时刻推进历史引擎，按冻结数量规格记账。"""
        from qrs.data.research.mixed import load_mixed_dataset
        from qrs.experiment.backtest.engines.vnpy.signals import run_account_events

        rows = load_mixed_dataset(settings, config.data).tables["events"]
        return run_account_events(
            rows,
            config,
            Portfolio,
            exchange="LOCAL"
            if config.execution.contract.volume_unit == "lot"
            else "SMART",
            currency="USD",
        )

    def bind_execution(self, specs, method):
        """接受事前允许的执行方式。定仓必须能精确映射到原生数量。"""
        (self.spec,) = specs.values()
        self.quantity = self.spec.native_quantity(Decimal(self.params.units))
        self.method = method

    def quote_symbols(self, features):
        """只取冻结标的报价。"""
        return [self.spec.symbol]

    def dump_state(self):
        """保存进度和实际回报。"""
        return self.state.copy()

    def load_state(self, state):
        """仅从完整检查点接续。"""
        if state:
            if state.keys() != self.state.keys():
                raise ValueError("小时检查点不完整")
            self.state = state.copy()

    def on_fill(self, entry, *, at):
        """只按真实成交更新所属数量。"""
        self.state["quantity"] = str(Decimal(self.state["quantity"]) + entry.quantity)
        self.state["fills"].append(
            [entry.entry_id, str(entry.quantity), str(entry.price)]
        )
        return []

    def on_fee(self, entry, *, at):
        """保留按原成交关联的独立费用。"""
        self.state["fees"].append([entry.linked_entry_id, str(entry.cash_amount)])

    def on_order(self, order, *, at):
        """仅在本次动作终结后释放在途状态。"""
        if order.request.client_order_id == self.state["pending"] and order.state in {
            "filled",
            "canceled",
            "rejected",
        }:
            self.state["pending"] = None
        return []

    def on_bar(self, context):
        """相等持平。可知后下一秒生效，过两分钟失效。"""
        st = self.state
        bar = context.features
        at = datetime.fromisoformat(bar["closed"])
        if (
            bar["interval"] != "1h"
            or bar["symbol"] != self.spec.symbol
            or at > context.available_at
            or at - datetime.fromisoformat(bar["opened"]) != timedelta(hours=1)
        ):
            raise ValueError("需要已知的完整小时柱")
        if st["last"] and at <= datetime.fromisoformat(st["last"]):
            raise ValueError("小时重复或倒序")
        if st["last"] and at != datetime.fromisoformat(st["last"]) + timedelta(hours=1):
            raise ValueError("缺少预期小时柱")
        price = Decimal(str(bar["close"]))
        if price <= 0 or price % self.spec.price_tick:
            raise ValueError("收盘价不在价格档位")
        st.update(
            last=bar["closed"],
            closes=(st["closes"] + [str(price)])[-self.params.slow :],
            cash=str(context.portfolio.cash),
        )
        values = list(map(Decimal, st["closes"]))
        if len(values) < self.params.slow:
            return []
        symbol = self.spec.symbol
        long = (
            dual_moving_average_weights(
                {symbol: values}, self.params.fast, self.params.slow
            )[symbol]
            > 0
        )
        st["target"] = self.params.units if long else 0
        held = context.portfolio.quantities.get(symbol, Decimal(0))
        effective = context.available_at + timedelta(seconds=1)
        expires = context.available_at + timedelta(minutes=2)
        st["observations"].append(
            [
                st["last"],
                str(sum(values[-self.params.fast :]) / self.params.fast),
                str(sum(values) / self.params.slow),
                st["target"],
                str(held),
                st["cash"],
                effective.isoformat(),
                context.available_at.isoformat(),
                expires.isoformat(),
            ]
        )
        if (
            st["pending"]
            or context.portfolio.open_orders
            or context.decision_at >= expires
        ):
            return []
        if held != Decimal(st["quantity"]) or not 0 <= held <= self.quantity:
            raise ValueError("账户持仓与本策略成交不符")
        if bool(held) == long:
            return []
        quote = context.quotes[symbol]
        ticket = None
        if not long and self.method == "market":
            (position,) = context.portfolio.positions
            if position.quantity != held or position.symbol != symbol:
                raise ValueError("原票不符")
            ticket = position.position_id
        st["pending"] = f"h-{int(at.timestamp())}-{int(long)}"
        return [
            OrderIntent(
                client_order_id=st["pending"],
                symbol=symbol,
                side="buy" if long else "sell",
                quantity=self.quantity if long else held,
                reduce_only=not long,
                position_id=ticket,
                effective_at=effective,
                expires_at=expires,
                order_type=self.method,
                limit_price=(quote.ask if long else quote.bid)
                if self.method == "limit"
                else None,
            )
        ]


class Portfolio(SignalPortfolio):
    """允许双边限价或按票市价。没有保护和同票修改需求。"""

    required_order_types = ()
    execution_choices = ("limit", "market")
    supports_ticket_exit = True
    bar_interval = "1h"
    rule_factory = staticmethod(Hourly)


def register():
    """独立登记小时固定数量规则。"""
    return (
        StrategyDefinition(
            strategy_id="hourly_units",
            name="小时均线固定单位",
            description="每根已收盘小时柱比较快慢均线，快线严格较高时持有固定标的单位，否则清仓。要求连续小时及唯一所属持仓。委托过期不追单，成交受流动性限制。",
            strategy_functional_kind="independent",
            strategy_business_family="trend",
            compatibility=StrategyCompatibility(
                markets=["us_equity", "mt5"],
                asset_types=["equity", "cfd"],
                frequencies=["mixed", "1h"],
                modes=["backtest", "paper"],
            ),
            data_requirements=["已收盘小时柱、可知时刻和双边报价"],
            default_parameters=Parameters().model_dump(),
            backtest_engines=("vnpy",),
        ),
        Hourly,
        Parameters,
    )
