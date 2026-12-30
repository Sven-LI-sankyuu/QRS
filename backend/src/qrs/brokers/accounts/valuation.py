"""仅用本次已取得的持仓及本地合约事实生成兼容视图。不得为展示发起券商查询。"""


def valued_positions(broker, snapshot, positions, *, scoped):
    """保留账户给出的估值。无来源时间的价格及无法计算的敞口保持未知。"""
    position_view = []
    local = getattr(type(broker), "recorded_spec", None)
    for position in positions:
        spec = local(broker, position.symbol) if local else None
        currency = position.valuation_currency
        if spec and currency and currency != spec.currency:
            raise ValueError("持仓账户估值与合约币种不符")
        price = position.market_price
        value = position.market_value if currency == snapshot.currency else None
        exposure = (
            position.quantity * price * spec.contract_size
            if spec and price is not None and currency == snapshot.currency
            else None
        )
        position_view.append(
            dict(
                instrument_id=position.symbol,
                position_id=position.position_id,
                ownership="strategy" if scoped else "unknown",
                quantity_unit="手" if spec and spec.volume_unit == "lot" else "单位",
                unrealized_pnl=float(position.unrealized_pnl)
                if position.unrealized_pnl is not None
                else None,
                symbol=position.symbol,
                quantity=float(position.quantity),
                average_cost=float(position.average_price)
                if position.average_price is not None
                else None,
                price=float(price) if price is not None else None,
                price_at=position.valuation_at.isoformat()
                if position.valuation_at
                else None,
                valuation_source="broker_account" if price is not None else None,
                currency=currency or (spec.currency if spec else None),
                multiplier=float(spec.contract_size) if spec else None,
                market_value=float(value) if value is not None else None,
                notional_exposure=float(exposure) if exposure is not None else None,
                weight_percent=float(exposure / snapshot.equity * 100)
                if exposure is not None and snapshot.equity
                else None,
            )
        )
    return position_view
