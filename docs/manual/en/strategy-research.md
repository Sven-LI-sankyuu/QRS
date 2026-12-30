# Strategy Research

Test the trading rule after costs. Asset allocation sizes each holding. A strategy portfolio divides the budget among strategies and combines their targets in one account before execution.

> Every ten trading days, pick the top four stocks from the same forecast. Compare equal and inverse-volatility weights. Show fills and costs.

Daily momentum and moving averages first evaluate at the close of the first complete window by default. Each rule counts its own intervals from that point. Unused budget stays in cash. Open activity to check scores or strategy budgets, prior and target quantities, and linked fills. Follow the source link for a published score and check the forecast horizon in each report.

## The research process

The same sequence applies to the primary VN.py (VeighNa) framework and imported results from MetaTrader 5 (MT5) or another tester.

```mermaid
flowchart LR
    A["Define the rules<br/>Explain parameters"] --> B["Freeze the experiment<br/>Data, dates, parameters, costs"]
    B --> C["Run VN.py or reconcile<br/>an external bundle"]
    C --> D["Review in the browser<br/>Compare and attribute results by period"]
```

## Brief your coding agent

The research instructions cover registration, freezing the inputs, charging costs and checking results. Start with a short idea or specify in-sample and out-of-sample windows, fees, slippage and risk filters.

### Start with a simple idea

```text
Test a classic Turtle channel breakout on daily US equity or commodity bars. Show the last three years of returns and the main drawdowns.
```

### Compare parameter sets

```text
Keep the original experiment. Test 20, 40 and 55 days for entry on the same data at the same costs. Which return-to-drawdown ratio is most stable?
```

### Machine learning and multiple factors

A strategy can select stocks using a factor score or predictions from a model such as LightGBM. Specify inputs, training windows and rebalancing frequency. Use only predictions available at each decision. Test forecast accuracy in [factor research](../factor-research.md).

## Reconcile external backtests

Futures, foreign exchange and contract for difference (CFD) strategies often run in a broker tester. Use a standard bundle to bring those results into the same strategy library and review.

### Freeze the plan first

Have the agent register the experiment and obtain its ID before starting the tester. Keep the original report, individual fills, closing account snapshots and matching price files. Convert the files and reconcile the accounting identities before linking the result to the strategy.

### Two levels of evidence

- **Closed trades only.** Review realized profit and loss and trade statistics. Missing closing drawdowns and equity risk metrics carry a reason.
- **Complete daily equity.** Daily account snapshots and matching prices support equity, underwater drawdowns and position structure.

Give the agent the location of the local files.

```text
Reconcile my six-month, one-year and three-year MT5 Bollinger breakout results in the specified folder and import them under the matching strategy.
```

## Read the review

Open [Strategies](/strategies) and select a strategy to see its experiments and deployments. Select experiments to compare them, or open one for a detailed review.

1. **Identity and hypothesis.** Check the strategy, dates, instrument count and engine. Expand the contract to see the rationale, code and data versions.
2. **Metrics and analysis.** Review cumulative and annualized returns, Sharpe ratio, maximum drawdown, fill count and cost ratio. The side tables detail risk, turnover and fees. Compare native results alongside common closing measures across engines.
3. **Market and account.** The first row shows candles for one instrument or percentage changes for a portfolio. Blue upward arrows mark actual purchases and amber downward arrows mark sales. Gaps indicate incomplete prices. Inspect shorter intervals if available. Select a line to open candles, choose a tab by symbol or add another by searching. Returning to the comparison preserves the range.

   The second row shows account return above drawdown. Select a benchmark to load its curve and retry each failure separately. Amber ticks along the top mark days with sales. Blue ticks below mark purchases. Both can appear on the same day. Open activity for quantities, orders and decisions.

   Drag horizontally to pan past either end. Drag any time axis to scale all rows. Drag the right axis to adjust the scale, then drag vertically to move just that chart. Double-click the right axis for automatic scaling. Right-click and reset to restore all three rows.
4. **Positions.** Read total exposure and holding count first. Match the table colors to the weight bands or search by symbol. Single-instrument futures show net contracts and notional exposure. Restore warm details from the frozen snapshot when available.
5. **Diagnostics.** Expand the return path, trading performance, execution risk or individual trades.
6. **Frozen parameters.** Check effective values and the descriptions supplied in Chinese.
7. **Audit.** Inspect run logs, experiment configuration and the file inventory.

For single futures or continuous contracts, request attribution by period and market regime.

```text
Break the imported three-year commodity trend test down by year and quarter. Explain the market conditions during the largest drawdown.
```

Move the crosshair to read all three rows. Click to pin a time, preview another, then move into the sidebar to restore the pinned readings. Click the same point or press Esc to unlock. Expand to full screen and drag dividers to resize. Press Esc after unlocking to leave full screen. Indicators show channels or averages saved during execution. Temporary references are for comparison when an older experiment lacks frozen values.

Ask the agent to translate a TradingView Pine formula into a Python factor. Check availability times before statistics, backtesting and deployment validation. Add published raw values matching this run as temporary references in a separate pane.

### Custom charts and HTML reports

Ask for trade annotations, monthly heatmaps, breakdowns by regime or a report across many experiments.

```text
Add annual excess returns and mark the maximum drawdown period. Put all findings, tables and charts in one standalone HTML report.
```

Next, test the predictive value of a feature in [Factor Research](/docs/factor-research).
