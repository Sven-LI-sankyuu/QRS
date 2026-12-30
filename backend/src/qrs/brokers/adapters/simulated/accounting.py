"""模拟账户的独立十进制会计函数；现金与净额保证金共享平仓成本计算。"""

from decimal import Decimal

ZERO = Decimal(0)


def liquidation_mark(symbol, quantity, quote):
    """模拟权益、持仓与结算都用同一标的的清仓侧报价。"""
    if quote.symbol != symbol:
        raise ValueError("模拟估值报价的标的与持仓不符")
    return quote.bid if quantity > 0 else quote.ask


def position_change(held, average, delta, price, multiplier):
    """计算加减仓后的均价和已实现盈亏，穿零时按剩余新仓重建成本。"""
    new = held + delta
    closed = min(abs(held), abs(delta)) if held * delta < 0 else ZERO
    realized = closed * (price - average) * (1 if held > 0 else -1) * multiplier
    if not new:
        new_average = ZERO
    elif held * delta >= 0:
        new_average = (abs(held) * average + abs(delta) * price) / abs(new)
    elif held * new < 0:
        new_average = price
    else:
        new_average = average
    return new, new_average, realized


def account_values(cash, positions, marks, specs, account_type, short_collateral_rate):
    """按清仓侧报价估值，返回权益、初始保证金和维持保证金。"""
    equity, initial, maintenance = cash, ZERO, ZERO
    for symbol, (quantity, average) in positions.items():
        if not quantity:
            continue
        spec = specs[symbol]
        price = liquidation_mark(symbol, quantity, marks[symbol])
        notional = abs(quantity) * price * spec.contract_size
        if account_type == "margin_netting":
            equity += quantity * (price - average) * spec.contract_size
            initial += notional * spec.initial_margin_rate
            maintenance += notional * spec.maintenance_margin_rate
        else:
            equity += quantity * price * spec.contract_size
            if quantity < 0:
                initial += notional * short_collateral_rate
                maintenance += notional * short_collateral_rate
    return equity, initial, maintenance
