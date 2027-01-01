"""匿名双端样本。依据已知现金和逐笔反馈，从建仓到同票保护、减仓和退出。"""

from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from pydantic import BaseModel, ConfigDict, Field

from qrs.execution.contracts import OrderIntent, RaiseStop
from qrs.strategy.definition.contracts import StrategyCompatibility, StrategyDefinition


class Parameters(BaseModel):
    """每次入场的最大股数、止损与费用准备。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    units: int = Field(2, gt=0, description="每次买入股数")
    stop: Decimal | None = Field(
        Decimal("95"), gt=0, description="固定止损，空值按入场时买一的 98% 冻结"
    )
    symbol: str = Field("XYZ", description="交易证券")
    reserve: Decimal = Field(Decimal("1"), ge=0, description="单票费用预留")
    window: tuple[datetime, datetime, datetime, datetime] | None = Field(
        None, description="分钟演练各阶段的授权边界"
    )

    def validate_scope(self, scope):
        """同一套规则只接受逐笔保护与约定费用。"""
        if (
            self.symbol not in scope.symbols
            or self.symbol in scope.base_symbols
            or scope.protection != "required"
            or self.reserve != scope.fee_reserve
            or scope.tick != Decimal(".01")
        ):
            raise ValueError("样本证券、保护、费用或价格档位不符")
        if self.window and self.window != (
            scope.start,
            scope.stop_entry,
            scope.exit_only,
            scope.end,
        ):
            raise ValueError("样本时钟与账户授权不匹配")


class Rule:
    """公开整数股策略，在下一次判断中显示真实仓位与保护。"""

    def __init__(self, **kwargs):
        """全部业务状态显式持久化。"""
        self.params = Parameters(**kwargs)
        self.data = dict(
            filled=0,
            decisions=0,
            fees="0",
            nights=0,
            receipts=0,
            last=None,
            peak=0,
            stop=None,
            passive=False,
            done=False,
        )

    def dump_state(self):
        """提交复算依据。"""
        return self.data.copy()

    def load_state(self, state):
        """缺字段阻止继续决策。"""
        if state.keys() != self.data.keys():
            raise ValueError("检查点不兼容")
        self.data = state.copy()

    def on_fill(self, fill, *, at):
        """按逐笔扣减仓位。"""
        self.data["receipts"] += 1
        self.data["filled"] += fill.quantity
        if fill.symbol != self.params.symbol or self.data["filled"] < 0:
            raise ValueError("逐笔与当前持仓不符")
        self.data["peak"] = max(self.data["peak"], self.data["filled"])
        if self.params.window and fill.order_source == "protection":
            # 止损成交结束本轮入场。已受理买单仍可送达，余仓按实际逐笔处理。
            self.data["done"] = True
        if not self.data["filled"]:
            self.data["done"] = True
            self.data["stop"] = None

    def on_fee(self, fee, *, at):
        """费用可在平仓后独立补记。"""
        self.data["fees"] = str(Decimal(self.data["fees"]) + fee.amount)

    def on_bar(self, ctx):
        """整股向下取整，已占用额度及未结原票须在决策前可见。"""
        s = self.params.symbol
        acct = ctx.portfolio
        q = ctx.quotes.get(s)
        held = acct.managed.get(s, 0)
        if self.data["filled"] != held:
            raise ValueError("策略已消费的仓位与账户归属不符")
        stop = acct.stops.get(s)
        if (
            held
            and stop
            and (self.data["stop"] is None or stop.price != Decimal(self.data["stop"]))
        ):
            self.data["stop"] = str(stop.price.quantize(Decimal(".01")))
        self.data["decisions"] += 1
        self.data["last"] = [
            held,
            acct.protected.get(s, 0),
            str(acct.free),
            str(acct.remaining),
        ]
        op = ctx.features["signal"]
        if op == "close":
            self.data["nights"] += int(held > 0)
        if not q or not q.fresh(ctx.decision_at, 10):
            return []
        if op == "step":
            op = self.cycle(ctx, held)
        elif op == "residual":
            # 只处置已经触发保护后的裸露余仓。活动的止损或退出单先等归属核清。
            if not self.params.window or not self.data["done"] or acct.open_orders:
                return []
            op = "sell"
        if op == "raise":
            price = Decimal(ctx.features["price"])
            if not stop or not stop.price < price < q.bid:
                return []
            return [
                RaiseStop(
                    client_order_id="rule-" + ctx.input_version,
                    symbol=s,
                    stop_ref=stop.ref,
                    quantity=stop.quantity,
                    price=price,
                    effective_at=ctx.decision_at,
                    expires_at=ctx.decision_at + timedelta(seconds=20),
                )
            ]
        if op not in ("buy", "sell", "add", "trim", "passive"):
            return []
        side = "buy" if op in {"buy", "add", "passive"} else "sell"
        tick = Decimal(".01")
        price = (
            q.ask.quantize(tick, rounding=ROUND_CEILING)
            if side == "buy"
            else q.bid.quantize(tick, rounding=ROUND_FLOOR)
        )
        # 退出未成交时，原仓还要在三十秒内撤回并重新发出保护。
        until = ctx.decision_at + timedelta(seconds=30 if side == "buy" else 15)
        if self.params.window:
            until = min(
                until,
                self.params.window[1 if side == "buy" else 3] - timedelta(seconds=5),
            )
            if until <= ctx.decision_at:
                return []
        if side == "buy":
            if (
                held
                and op != "add"
                or len(acct.open_orders) > int(bool(held))
                or (held and acct.protected.get(s, 0) != held)
                or (self.params.window and q.ask - q.bid > q.bid * Decimal(".002"))
            ):
                return []
            if op == "passive":
                price = (q.bid * Decimal(".995")).quantize(tick, rounding=ROUND_FLOOR)
                self.data["passive"] = True
            if not held:
                self.data["stop"] = str(
                    self.params.stop
                    or (q.bid * Decimal(".98")).quantize(tick, rounding=ROUND_FLOOR)
                )
            if not self.data["stop"] or min(q.bid, price) <= Decimal(self.data["stop"]):
                return []
            qty = min(
                self.params.units,
                int((min(acct.free, acct.remaining) - self.params.reserve) / price),
            )
        else:
            qty = held if op == "sell" else held // 2
        if qty <= 0:
            return []
        return [
            OrderIntent(
                client_order_id="rule-" + ctx.input_version,
                symbol=s,
                quantity=qty,
                side=side,
                limit_price=price,
                effective_at=ctx.decision_at,
                expires_at=until,
                protect_at=Decimal(self.data["stop"]) if side == "buy" else None,
            )
        ]

    def cycle(self, ctx, held):
        """纸盘先以较低价等待一次，再分两次建仓。达到上限后分批退出，不反复追单。"""
        if not self.params.window:
            return None
        start, stop, _, end = self.params.window
        if not start <= ctx.decision_at < end:
            return None
        if self.data["done"]:
            return "sell" if held else None
        if ctx.decision_at >= stop:
            return "sell" if held else None
        if not held:
            return "buy" if self.data["passive"] else "passive"
        if self.data["peak"] < 2 * self.params.units:
            return "add"
        return "trim" if held == 2 * self.params.units else "sell"


def register():
    """提供具有完整状态的匿名策略。"""
    return (
        StrategyDefinition(
            strategy_id="protected_equity",
            name="双端样本",
            description="依据外部可知信号、余额与原单持有两股。",
            strategy_functional_kind="independent",
            strategy_business_family="other",
            compatibility=StrategyCompatibility(
                markets=["us_equity"],
                asset_types=["equity"],
                frequencies=["tick"],
                modes=["paper", "backtest"],
            ),
            data_requirements=["双边及深度"],
            default_parameters={},
        ),
        Rule,
        Parameters,
    )


def alternate():
    """同一份代码的另一独立归属，用于核实换策略留仓。"""
    definition, rule, parameters = register()
    return (
        definition.model_copy(update={"strategy_id": "second_equity"}),
        rule,
        parameters,
    )
