"""由整户持仓构建估值事实，保留价格来源、币种和时点。"""


def valued_positions(broker, snapshot, positions, *, scoped):
    """优先使用券商估值，只有不含估值的持仓需要额外报价。"""
    position_view = []
    for position in positions:
        spec = broker.symbol_spec(position.symbol)
        if position.market_price is not None:
            if position.valuation_currency != spec.currency:
                raise ValueError("持仓账户估值与合约币种不符")
            price = position.market_price
            price_at = position.valuation_at
            value = (
                position.market_value if spec.currency == snapshot.currency else None
            )
            valuation_source = "broker_account"
        else:
            quote = broker.latest_quote(position.symbol)
            price = quote.bid if position.quantity >= 0 else quote.ask
            price_at = quote.observed_at
            value = (
                position.quantity * price * spec.contract_size
                if spec.currency == snapshot.currency
                else None
            )
            valuation_source = "broker_quote"
        exposure = (
            position.quantity * price * spec.contract_size
            if spec.currency == snapshot.currency
            else None
        )
        position_view.append(
            dict(
                instrument_id=position.symbol,
                position_id=position.position_id,
                ownership="strategy" if scoped else "unknown",
                quantity_unit="手" if spec.volume_unit == "lot" else "单位",
                unrealized_pnl=float(position.unrealized_pnl)
                if position.unrealized_pnl is not None
                else None,
                symbol=position.symbol,
                quantity=float(position.quantity),
                average_cost=float(position.average_price)
                if position.average_price is not None
                else None,
                price=float(price),
                price_at=price_at.isoformat(),
                valuation_source=valuation_source,
                currency=spec.currency,
                multiplier=float(spec.contract_size),
                market_value=float(value) if value is not None else None,
                notional_exposure=float(exposure) if exposure is not None else None,
                weight_percent=float(exposure / snapshot.equity * 100)
                if exposure is not None and snapshot.equity
                else None,
            )
        )
    return position_view
