# Data Management

QRS separates external prices, local files, experiment artifacts and deployment ledgers to keep definitions consistent, reproduce history, manage storage and record intraday activity promptly.

```mermaid
flowchart LR
    A["Public and broker prices<br/>CSV or Parquet, convert Excel first"] -->|"Four checks and publication"| B["Data pool<br/>Source, topic, frequency and basis"]
    B -->|"Read a fixed version"| C["Experiments<br/>Keep essentials, restore details"]
    B -->|"Verify before open"| D["Deployments<br/>Independent intraday ledgers"]
```

## Three layers in the pool

Open [Data](/data).

1. **Standard feeds.** The main table groups public daily prices, broker minutes, security masters, fundamentals and macro series by source, topic, frequency and adjustment. Open a row for coverage, instrument counts, versions and update logs.
2. **Derived universes and features.** Separate sections show historical membership as known at the time and shared factors with upstream versions.
3. **Historical snapshots.** Read-only slices in a secondary view reproduce earlier experiments.

Give your agent the path to CSV or Parquet data. Convert Excel first. Verify columns, dates and conventions before importing for reuse across backtests and factor research.

## Four publication checks

Appending a session or backfilling history produces an immutable version after the following checks.

| Check | Evidence | Handling |
| --- | --- | --- |
| Definitions | Provider, type, frequency, currency, adjustment and scope | Reject incompatible inputs |
| Historical overlap | Match instrument and timestamp, merge new rows and deduplicate equal ones | Halt research merges on changed prices. Review affected instruments and differences before publishing a documented revision |
| Calendar and availability | Session continuity, required fields and earliest known times | Preserve suspensions and gaps. Apply disclosures only after publication |
| Partitioned version | Rewrite changed time partitions, reuse unchanged ones | Commit atomically. Existing experiments keep their original references |

> [!NOTE]
> Research feeds block conflicting historical revisions. Display prices and benchmarks may rebuild automatically after small settlement or adjustment changes with a record of the change.

Data and Market watch show coverage dates and reasons for interruptions, missing permissions or calendar gaps.

## Hot, warm and cold artifacts

Wide holdings, candidate, signal and factor tables can dominate storage in parameter studies and broad backtests.

- **Hot.** Keep the core, daily positions and detailed diagnostics locally for immediate review.
- **Warm (normal retention).** Keep metrics, equity, fills and snapshots, typically under 3% of full output. Reclaim reproducible intermediate tables. Lists, return and drawdown charts, fills and comparisons remain available. Restore daily holdings or heavy diagnostics in isolation from the frozen snapshot and check the results.
- **Cold.** Keep the snapshot and verification manifest. Request a verified restore when supported.

```text
Measure backtest disk usage. Move experiments older than one week to warm storage and preserve curves and paper account records.
```

> [!WARNING]
> Always retain paper and live ledgers, original reports from external testers such as MT5 and all records that cannot be reproduced deterministically. Exclude them from cleanup.

## Intraday isolation

- **Before open.** The scheduler updates daily data and security masters. Deployments check audited versions and reference them read-only.
- **During trading.** Record prices, signals, orders and fills in local deployment ledgers, isolated from backtests and factor batches.
- **After close.** Archive settled history by month as read-only and keep the reconciliation trail.

Continue to [Data Sources and Setup](/docs/data-sources) for providers, keys and proxies.
