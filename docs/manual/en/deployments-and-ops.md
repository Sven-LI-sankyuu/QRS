# Strategy Deployment

After backtesting, keep account access separate from permission to submit orders. Reconcile actual funds and returns. Check that disconnections and faults produce understandable alerts.

## From local simulation to live trading

1. **Local paper account.** Test continuous prices, decisions, order reports and reconciliation after a restart without connecting to a broker.
2. **Broker paper account.** Check position updates and slippage using subscribed quotes and simulated execution at Interactive Brokers (IBKR) or Alpaca.
3. **Live account.** After paper verification, use a separately authorized account with the same review and ledger conventions.

One strategy can have several deployments. A real account has a single deployment until it ends. Each launch or parameter change creates an immutable release. Keep the backtest rules and configure capital limits, position size and risk thresholds per account.

For overnight local paper positions on the New York Stock Exchange calendar, set `execution_policy.session_scoped` for an explicit event stream or frozen continuous input. Specify manual enablement and authorization expiry. Freeze the release. Use `qrs deployment publish-inputs` to publish the day’s package under `session-inputs` in the deployment directory. Set `publish_before` to the actual exchange open. The receipt must precede the open.

`qrs deployment authorize-paper-session DIRECTORY SHA256 YYYY-MM-DD DIGEST --confirm` binds the release and package to one day. This grants session permission only. Execution still requires exclusive account ownership, an active lifecycle and manual enablement. Register `deployment_hook` with the release for continuous input. Start with `qrs deployment run-release DIRECTORY SHA256 --continuous --confirm`. Omit `--continuous` for explicit input. For a no-send rehearsal freeze `allow_order_submission: false`, use continuous input, preview-capable rules and an empty isolated paper ledger. Check lifecycle, session permission and previews. Verify zero fills and no sender.

Ordinary orders stop at close. Continuous input allows one minute for that day’s closing evidence. Check `session_pending` for gaps, `session_reconciled` for the account and `session_closed` where closing decisions are required. On `session_restricted`, check missing dates and remaining protective quantities. Keep new risk blocked. Check original orders next day and use the same release with a fresh package and permit. The page checks `input_directory: session-inputs` in `configs/deployments/<id>.yaml` and `release_bundles/<release>` in the deployment directory.

```text
Observe the validated trend strategy on a paper account at half the position limit. Keep submission disabled while I check data and alerts.
```

### Separate paper accounts

Use `qrs execution` for local matching and separately authorized broker paper accounts. Check resources with `inspect`, register and freeze the strategy and clock, then use the read-only `check` for an external paper account. One process sends orders per account. `status` shows processes, revision and restrictions. `audit` shows orders, fills and gaps in protection.

Suppose a strategy buys two shares and pauses after one fills. The account protects the filled share under the agreed terms. When the second fill arrives, it checks the original order and increases coverage. Count only protection confirmed active by the broker. Reconnecting preserves the ledger, restrictions and used limits.

`ACTIVE` allows authorized trades. `REDUCE_ONLY` limits ordinary trades to reductions. `HALTED` blocks ordinary strategy trades. All three retain agreed protection and separately authorized manual cancellations and reductions. Specify the holding owner for a reduction. Verify halts, cancellations and liquidation separately. `control --all-stopped` blocks all order writes, including protection and manual changes or cancellations. Reports and reconciliation continue. Lifting a restriction requires new authorization at the current revision.

Before taking over positions, verify ownership, confirmed protection and control of each original order. `check --offline` verifies the frozen files and local configuration. When a trading account already has a ledger, it also loads the strategy from its committed checkpoint and shows the source release, journal position and number of reports consumed and received. Also check the broker’s open orders, completed orders, fills and current market data. Use `qrs deployment` for accounts still managed by the original runtime. Verify that the previous sender has exited before handover. The web interface is read-only.

## Read-only deployment details

Open [Paper trading](/deployments?env=paper) or [Live trading](/deployments?env=live). Check identity and risk, then performance and holdings, then details and audit.

### Three independent states

| State | Meaning | Safety check |
| --- | --- | --- |
| Lifecycle | Active, paused or ended | Pausing, resuming or upgrading retains the deployment ID and account history |
| Order gate | Permission to send orders | Closed by default. An unexpected exit of a stateful trading process or gateway requires a position and ledger check before explicit recovery |
| Health | Broker connection, heartbeat, premarket inputs and ledger consistency | Investigate stale or abnormal items independently of the other two states |

### Performance and actual funds

Returns exclude deposits and withdrawals only after complete cash movements are verified. Insufficient evidence leaves returns unavailable with a reason. Equity, cash and risk budgets always use actual account facts.

Current risk stays visible when viewing historical holdings. Halts, recovery and permission to send require the agent or operator to use the control interface with a confirmation record.

## Market watch

In [Market watch](/market-watch), select one, two or four charts and configure prices and indicators in each. Locally use Layout to save, duplicate or switch. Save divider positions to restore them next time. Watchlists are shared across layouts and saved separately. Pin a page with `?layout=<id>`. Other pages follow the active layout. Save conflicting drafts separately or confirm discarding them before reloading.

Run `qrs market-watch layout list`. To create a pair, switch the right pane to US daily prices and activate it, replace VERSION with the version returned by the first command.

```bash
qrs market-watch layout save pair --grid 2 --symbol spot:BTCUSDT --interval 15m --add-layer EMA:20 --add-layer MACD
qrs market-watch layout save pair --version VERSION --slot 2 --symbol yahoo:AAPL --interval 1d --add-layer BOLL:20 --activate
```

Inspect `qrs market-watch layout show pair` and `qrs market-watch watchlist list`. Layouts and watchlists in the `market-watch/` configuration directory can be committed with the workspace. Active choices and previews stay in runtime storage. Run custom indicators manually with local `qrs market-watch render-indicator`. Supply a layout version when adding or changing parameters. Check range, warm-up, gaps and last-bar status in the legend. Signed-in read-only visitors can use prices, built-in indicators and browser preferences. Workspace layouts, watchlists and custom previews stay local. Standalone published views omit Market watch.

Market overview offers three closing views.

- **Mainland China.** Broad indices and representative instruments, closing prices, daily changes and trends.
- **United States.** Major indices and key assets.
- **Commodities.** Daily continuous futures proxies.

Each follows its own calendar. Browse prior closes. Delays and feed errors show the last covered date and cause.

## Alerts and daily reports

A separate service can deliver faults, fills, risk warnings and closing summaries to Feishu or custom webhooks. External delivery starts disabled. Once enabled it covers new deployments and allows per-deployment category choices.

- Urgent financial risks trigger immediately. Brief startup or connection problems must persist through confirmation. After stable recovery only recipients of that occurrence receive recovery. Ending observation ends that duty. Check unknown receipts at the original destination before considering a resend.
- Cards show the start in workspace time, affected deployment, summary and expandable technical details.

```text
Preview today’s paper closing report offline. Check whether each of today’s reminders reached its target.
```

## Common messages

| Message | Meaning | Request |
| --- | --- | --- |
| Historical quote conflict | Changed historical prices stopped the merge | Identify instruments, dates and reasons before deciding on a new version |
| Cash shortfall after a gap | A rebalance exceeded available cash | Compare lower exposure or a larger cash buffer |
| Warm details | Curves and trades remain local | Restore daily positions from the page or ask the agent |
| Closed gate or locked process | Submission is disabled for safety | Reconcile positions, outstanding orders and the ledger before discussing unlock |
| Stale observation or prices | Connection, sign-in or closing update may be missing | Check gateway and feed separately and report the latest evidence |
| Unverified or blank metric | Missing full sessions, fills, cost details or transfers | Identify missing days or official statements |

Continue to [System Architecture](/docs/system-architecture) for source code, custom feeds and engine integration.
