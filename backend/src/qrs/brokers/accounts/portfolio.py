"""从最新账户、持仓与换汇事实构造策略可见组合。"""

from decimal import Decimal

from qrs.strategy.definition.core import PortfolioView


def account_portfolio(session, *, decision_batch=None):
    """每次从券商事实重建真实组合，禁止按提交单估算现金。"""
    batch = getattr(session.broker, "portfolio_snapshot", None)
    if decision_batch is not None:
        session.broker.require_portfolio_current()
        snapshot, positions, orders = decision_batch
    elif callable(batch):
        snapshot, positions, orders = batch()
    else:
        snapshot = session.broker.account_snapshot()
        positions = session.broker.positions()
        orders = session.broker.open_orders()
    quantities, values = {}, {}
    for position in positions:
        symbol = position.symbol
        contract = session.broker.symbol_spec(symbol)
        if position.market_price is not None:
            if (
                position.valuation_currency != contract.currency
                or position.valuation_at > session.clock.now()
            ):
                raise ValueError("持仓账户估值币种或时刻不符")
            value = position.market_value
        else:
            quote = session.broker.latest_quote(symbol)
            price = quote.bid if position.quantity >= 0 else quote.ask
            value = position.quantity * price * contract.contract_size
        rate = Decimal(1)
        if contract.currency != snapshot.currency:
            from qrs.brokers.contracts import BrokerCurrencyQuote

            conversion = BrokerCurrencyQuote.model_validate(
                session.broker.currency_quote(contract.currency, snapshot.currency)
            )
            if (conversion.base, conversion.counter) != (
                contract.currency,
                snapshot.currency,
            ) or not 0 <= (
                session.clock.now() - conversion.observed_at
            ).total_seconds() <= session.limits.max_quote_age_seconds:
                raise ValueError("unverified_currency_conversion")
            rate = conversion.bid if position.quantity >= 0 else conversion.ask
        quantities[symbol] = quantities.get(symbol, Decimal(0)) + position.quantity
        values[symbol] = values.get(symbol, Decimal(0)) + value * rate
    return PortfolioView(
        equity=snapshot.equity,
        cash=snapshot.cash,
        available_funds=snapshot.available_funds,
        currency=snapshot.currency,
        positions=tuple(positions),
        quantities=quantities,
        position_values=values,
        cash_by_currency=snapshot.cash_by_currency,
        settled_by_currency=snapshot.settled_by_currency,
        open_orders=tuple(orders),
    )
