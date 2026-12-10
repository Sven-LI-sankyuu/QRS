"""从最新账户、持仓与换汇事实构造策略可见组合。"""

from decimal import Decimal

from qrs.strategy.definition.core import PortfolioView


def account_portfolio(session):
    """每次从券商事实重建真实组合，禁止按提交单估算现金。"""
    snapshot = session.broker.account_snapshot()
    positions = session.broker.positions()
    quantities, values = {}, {}
    for position in positions:
        symbol = position.symbol
        quote = session.broker.latest_quote(symbol)
        contract = session.broker.symbol_spec(symbol)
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
        price = quote.bid if position.quantity >= 0 else quote.ask
        quantities[symbol] = quantities.get(symbol, Decimal(0)) + position.quantity
        values[symbol] = (
            values.get(symbol, Decimal(0))
            + position.quantity * price * contract.contract_size * rate
        )
    return PortfolioView(
        equity=snapshot.equity,
        cash=snapshot.cash,
        available_funds=snapshot.available_funds,
        currency=snapshot.currency,
        positions=tuple(positions),
        quantities=quantities,
        position_values=values,
        cash_by_currency=snapshot.cash_by_currency,
        open_orders=tuple(session.broker.open_orders()),
    )
