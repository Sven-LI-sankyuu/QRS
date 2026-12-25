# Extending QRS

Implement the relevant contract and pass its checks to reuse queries and review pages for new rules, data, engines and channels.

## Strategy and factor plugins

Choose a package or workspace source.

### Python packages

The `workspaces/examples/` directory contains two runnable templates.

- `workspaces/examples/custom_strategy_plugin/` exposes a strategy, Pydantic parameters and metadata.
- `workspaces/examples/custom_factor_plugin/` registers a factor with `available_at` and its meaning.

Installation exposes plugins through `qrs.plugins`. Freeze the code digest and dependency versions with the experiment.

### Workspace source and local extensions

Place research code in `workspaces/local/`. Use `qrs workspace register <kind> <name>` and `qrs workspace retire <kind> <name> <version>`. Retirement removes the current pointer and preserves frozen snapshots and run facts. Select proprietary protocols, custom engines or institutional broker adapters explicitly under `workspaces/local/extensions/<purpose>/`. Freeze them with the experiment or release.

## Add a feed

Keep public protocols in `backend/src/qrs/data/sources/`. Keep local settings and proprietary sources in the workspace.

1. Name the `DataFeed` as `<provider>.<topic>.<frequency>[.<adjustment>]`, for example `alpaca.us_equity.1d.split`. Define provider, type, frequency, currency, adjustment, scope and clock.
2. Fetch or convert files into time, instrument, required numeric columns and actual `available_at`. Use the shared transport for direct and proxy routes.
3. Use `data/assets/feed_merge.py` to check definitions, overlap, calendar and availability. Publish atomically. Preserve conflicts and original partitions.
4. Declare schedules and dependencies in `configs/data/feed-schedules.yaml` as needed. Verify coverage and samples with `qrs data feeds`, `qrs data doctor` and [Data](/data).

## Add a backtest engine

Check existing VN.py capabilities first. MT5 and custom testers can supply a **Canonical Backtest Bundle v1.1** for reconciliation and review.

### Bundle layout

| File | Required | Contents |
| --- | --- | --- |
| `raw/` | Yes | Original reports, fills, account snapshots and matching prices. Exclude credentials and local absolute paths |
| `bundle_meta.json` | Yes | `schema_version: "1.1"`, `engine_id`, `strategy_id`, parameters, dates, `coverage_status`, one clock (`utc` or `server_clock`), opening capital, currency precision, `cost_model`, `performance`, `evidence_tier`, `capabilities`, `native_metrics` and SHA-256 digest of every file |
| `trades.parquet` | Yes | Closed lots or fills. Separate `gross_pnl`, fees and `net_pnl`. Leave unknown costs null and explain in `unknown_cost_reasons` |
| `daily_equity.parquet` | Full daily equity | Frozen calendar order with `session_date`, `as_of`, `cash`, `equity` and `unrealized_pnl` anchored to `initial_capital` |
| `daily_positions.parquet` / `weights.parquet` / `orders.parquet` / `cash_events.parquet` / `reference_prices.parquet` | By capability | Declare supplied tables as `true` in `capabilities`. Reconcile total open profit in `daily_positions` to daily `unrealized_pnl` |

### Two acceptance checks

- Run `qrs run verify-bundle` and the `qrs-backtest-ingest` checks. Reconcile four levels in integer minor currency units, including accounting identities, native totals and bounds such as tick maximum drawdown at least as large as closing maximum drawdown.
- Run `compare_engine_bundles.py` on a controlled single instrument with and without friction. Attribute differences in fill prices, commission and overnight fees.

## Add a notification channel

In `backend/src/qrs/notifications/` follow these steps.

1. Follow `feishu.py` and `webhook.py` in `notifications/adapters/`. Render the `contracts.py` event and return the actual receipt.
2. Use workspace time and the actual fault onset. Separate the summary from expandable technical errors.
3. Register routing in `notifications/router.py`. Use `incidents.py` for transitions and `store.py` for delivery deduplication. Check `qrs notifications preview-routes`, then `qrs notifications preview --event-file EVENT.json --output OUTPUT` and `qrs notifications status` / `list` for rendering and queue state.

## Verify the result

Keep temporary scripts and outputs under `temp/` such as `temp/test_new_engine/`. Inspect actual JSON, Parquet data and rendered pages. Fail explicitly on missing inputs, unsupported parameters or incompatible conventions.

Continue to [Development Guidelines](/docs/frontend-and-skills).
