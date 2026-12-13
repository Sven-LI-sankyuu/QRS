"""补充 Canonical v1.1 的组合、委托、能力声明和原生指标物理校验。"""

from collections import defaultdict
from decimal import Decimal

from qrs.experiment.artifacts import validate_bundle as v

CAPABILITIES = {
    "has_daily_equity",
    "has_daily_cost_breakdown",
    "has_portfolio_weights",
    "has_intraday_orders",
    "has_tick_drawdown",
}
DAILY_COSTS = {"total_pnl", "commission", "slippage", "net_pnl"}


def symbols(meta):
    """读取唯一品种集合，禁止单品种与组合声明产生歧义。"""
    values = meta.get("symbols", meta.get("universe"))
    if values is None:
        return [v.text(meta.get("symbol"), "symbol")]
    if not isinstance(values, list) or not values or len(values) != len(set(values)):
        v.fail("symbols", "组合品种须为非空且无重复的数组。")
    for value in values:
        v.text(value, "symbols")
    if "symbols" in meta and "universe" in meta and meta["universe"] != values:
        v.fail("symbols", "symbols 与 universe 声明不同。")
    if "symbol" in meta and values != [meta["symbol"]]:
        v.fail("symbols", "单品种与组合声明不同。")
    return values


def portfolio_weights(table, meta, days):
    """核对每日期望敞口、权重有限性与组合品种归属。"""
    if table is None:
        return
    limits = meta["cost_model"].get("weights_constraints", {})
    gross_limit = v.positive(limits.get("gross_limit", 1), "gross_limit")
    net_limit = v.positive(limits.get("net_limit", gross_limit), "net_limit")
    values = defaultdict(dict)
    previous = None
    for row in table.itertuples(index=False):
        day = v.date_key(row.session_date, "weights.session_date")
        if day not in days or row.symbol not in symbols(meta):
            v.fail("weights", "权重日期或品种不属于冻结合同。")
        key = (day, row.symbol)
        v.ordered(previous, key, "weights")
        previous = key
        values[day][row.symbol] = v.decimal(row.weight, "weights.weight")
    if set(values) != set(days):
        v.fail("weights", "权重表未覆盖全部日终日期。")
    for weights in values.values():
        net = sum(weights.values(), Decimal(0))
        gross = sum(map(abs, weights.values()), Decimal(0))
        if gross > gross_limit or abs(net) > net_limit:
            v.fail("weights", "每日权重超过冻结的总敞口或净敞口约束。")
        if "target_sum" in limits and abs(
            net - v.decimal(limits["target_sum"], "target_sum")
        ) > Decimal("1e-12"):
            v.fail("weights", "每日权重之和不符合冻结目标。")


def orders(table, meta, bounds):
    """核对委托状态、数量与委托到成交的时间包含关系。"""
    if table is None:
        return
    clock, start, end, _ = bounds
    seen = set()
    previous = None
    for row in table.itertuples(index=False):
        identity = v.ident(row.order_id, "orders.order_id")
        if identity in seen or row.symbol not in symbols(meta):
            v.fail("orders", "委托编号重复或品种不符。")
        seen.add(identity)
        submitted = v.timestamp(row.submitted_at, clock, "orders.submitted_at")
        v.in_window(submitted, start, end, "orders.submitted_at")
        v.ordered(previous, (submitted, identity), "orders")
        previous = (submitted, identity)
        quantity = v.positive(row.quantity, "orders.quantity")
        filled = v.decimal(row.filled_quantity, "orders.filled_quantity")
        if not 0 <= filled <= quantity or row.status not in {
            "submitted",
            "filled",
            "partial",
            "cancelled",
            "rejected",
        }:
            v.fail("orders", "委托状态或成交数量无效。")
        if (row.status == "filled" and filled != quantity) or (
            row.status == "partial" and not 0 < filled < quantity
        ):
            v.fail("orders", "委托状态与成交数量不同。")
        if row.status in {"submitted", "rejected"} and filled:
            v.fail("orders", "未成交状态含成交数量。")
        missing = v.pd.isna(row.filled_at)
        if bool(filled) == missing:
            v.fail("orders", "成交时刻与成交数量不同。")
        if not missing:
            at = v.timestamp(row.filled_at, clock, "orders.filled_at")
            v.in_window(at, start, end, "orders.filled_at")
            if at < submitted:
                v.fail("orders", "委托成交早于提交。")


def validate(meta, data, bounds):
    """返回实际能力与无定义原因，矛盾能力或物理不等式直接拒收。"""
    native = meta["native_metrics"]
    trades = data[v.TRADES]
    n = bounds[3]
    totals = {
        "net_pnl": sum(v.money(x, n, "net_pnl") for x in trades.net_pnl),
        "total_commission": sum(
            v.money(x, n, "commission") for x in trades.commission.dropna()
        ),
        "total_financing": sum(
            v.money(x, n, "financing") for x in trades.financing.dropna()
        ),
        "ending_balance": v.money(meta["initial_capital"], n, "initial_capital")
        + sum(v.money(x, n, "net_pnl") for x in trades.net_pnl),
    }
    if v.OPEN_LOTS in data:
        paid = sum(v.money(x, n, "commission") for x in data[v.OPEN_LOTS].commission)
        floating = v.money(data[v.EQUITY].iloc[-1].unrealized_pnl, n, "unrealized_pnl")
        totals["net_pnl"] += floating - paid
        totals["ending_balance"] += floating - paid
        totals["total_commission"] += paid
    for key, total in totals.items():
        if (
            native.get(key) is not None
            and abs(v.money(native[key], n, key) - total) > 1
        ):
            v.fail("native_metrics", "原生报告总量与规范事实相差超过一个最小货币单位。")
    model = meta["cost_model"]
    if "commission_rate" in model and "contract_size" in model:
        rate = v.decimal(model["commission_rate"], "commission_rate")
        size = v.positive(model["contract_size"], "contract_size")
        places = model.get("commission_rounding_decimals", n)
        if rate < 0 or type(places) is not int or not 0 <= places <= n:
            v.fail("cost_model", "费率或费用舍入精度无效。")
        quantum = Decimal(1).scaleb(-places)
        for row in trades.itertuples(index=False):
            quantity = v.positive(row.quantity, "quantity")
            expected = sum(
                (v.positive(price, "price") * quantity * size * rate).quantize(quantum)
                for price in (row.entry_price, row.exit_price)
            )
            if v.money(row.commission, n, "commission") != v.money(
                expected, n, "expected_commission"
            ):
                v.fail(
                    "cost_model",
                    "逐笔佣金与冻结费率、乘数及舍入规则不同，可能漏记费用。",
                )
    daily = data.get(v.EQUITY)
    tick = native.get("tick_max_drawdown_percent")
    drawdowns = []
    returns = []
    if daily is not None:
        peak = previous = v.decimal(meta["initial_capital"], "initial_capital")
        for value in daily.equity:
            level = v.decimal(value, "equity")
            peak = max(peak, level)
            drawdowns.append((peak - level) / peak * 100)
            returns.append(level / previous - 1 if previous else Decimal(0))
            previous = level
        if DAILY_COSTS <= set(daily.columns):
            previous = v.money(meta["initial_capital"], n, "initial_capital")
            for row in daily.itertuples(index=False):
                equity = v.money(row.equity, n, "equity")
                net = v.money(row.net_pnl, n, "daily.net_pnl")
                if net != equity - previous or net != v.money(
                    row.total_pnl, n, "daily.total_pnl"
                ) - v.money(row.commission, n, "daily.commission") - v.money(
                    row.slippage, n, "daily.slippage"
                ):
                    v.fail("daily_cost", "逐日费用、净盈亏与权益变化不对平。")
                previous = equity
        if tick is not None and (
            v.decimal(tick, "tick_max_drawdown_percent") < max(drawdowns)
        ):
            v.fail("drawdown_inequality", "原生逐 tick 最大回撤小于日终最大回撤。")
    undefined = {}
    if trades.empty:
        undefined.update(
            win_rate="零成交，胜率无定义。", profit_factor="零成交，盈亏比无定义。"
        )
    if drawdowns and max(drawdowns) == 0:
        undefined["calmar_ratio"] = "零回撤，卡玛比率无定义。"
    if returns and not any(value < 0 for value in returns):
        undefined["sortino_ratio"] = "没有负收益样本，索提诺比率无定义。"
    for key in undefined:
        if native.get(key) is not None:
            v.fail("undefined_metric", "数学无定义的原生指标须为空值。")
    actual = {
        "has_daily_equity": daily is not None,
        "has_daily_cost_breakdown": daily is not None
        and DAILY_COSTS <= set(daily.columns)
        and daily[list(DAILY_COSTS)].notna().all().all(),
        "has_portfolio_weights": v.WEIGHTS in data or v.POSITIONS in data,
        "has_intraday_orders": v.ORDERS in data,
        "has_tick_drawdown": tick is not None,
    }
    actual = {key: bool(value) for key, value in actual.items()}
    declared = meta.get("capabilities")
    if meta["schema_version"] in {"1.1", "1.2"}:
        if (
            not isinstance(declared, dict)
            or set(declared) != CAPABILITIES
            or any(type(x) is not bool for x in declared.values())
        ):
            v.fail("capabilities", "v1.1 须完整声明五项布尔能力。")
        if declared != actual:
            v.fail("capabilities", "声明能力与实际规范事实不符。")
    portfolio_weights(data.get(v.WEIGHTS), meta, meta.get("expected_sessions", []))
    orders(data.get(v.ORDERS), meta, bounds)
    return actual, undefined
