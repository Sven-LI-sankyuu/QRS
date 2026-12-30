# Quick Start

**QRS** (Quant Research System) is an open-source, self-hosted quantitative research and trading workspace built for coding agents.

You focus on market hypotheses, trading rules, and post-trade review. Your coding agent handles data preparation, strategy code, leakage-safe factor checks, VN.py backtests, and troubleshooting. The repository ships complete workspace guidelines and verification rules, so you can describe ideas in plain language and inspect charts, trade markers, and ledgers in the local web workspace.

On your first run, QRS can execute a built-in offline synthetic case with zero API keys to walk through factor evaluation, VN.py backtesting, and local paper simulation. When you move to real research, start with free public daily data, import your own CSV or Parquet files (your agent can convert Excel files for you), or connect a broker and market data provider as needed.

## 1. Start with One Message

This step works with any coding agent that can read files and run terminal commands locally, including Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, and Antigravity. Open your agent in the folder where you want QRS installed and send:

```text
Deploy https://github.com/Sven-LI-sankyuu/QRS locally, run the built-in offline example, start the web UI, and verify I can open the experiment results.
```

A standard clone is enough for a new installation. To reclaim the space used by videos and animated previews in an older clone, save your local changes and workspace, then clone into a new directory. Verify access to your workspace and data before removing the old copy.

If you already have a concrete trading idea to test (for example, checking a TradingView indicator or a moving-average rule on a US stock), send your question together with the repository link. Your agent can initialize the local workspace, run your rule directly on real history, report net return, drawdown, costs, and buy-and-hold comparison first, and then start the web UI when you want interactive K-line replay.

The web UI defaults to `http://127.0.0.1:16888`. Use local Git for strategy code and non-secret configuration. Keep credentials, raw data and run storage out of version control. Deployment views are read-only. You can change display preferences in your browser.

After the classic channel example, open [Backtests](/experiments?mode=backtest). You should see two fills and a final balance of USD 836. [Factor Experiments](/experiments?mode=research) shows two-day momentum and the first channel breakout. The local simulator blocks further orders and pauses the example when the replay ends.

## 2. Supported Markets and Setup

| Area | Current Support |
| --- | --- |
| **Markets and Assets** | Full native workflow for US equities and ETFs; VN.py workflow or canonical MT5 external backtest ingestion for futures, FX, and CFDs; local CSV/Parquet import and extensible feeds for A-shares and crypto |
| **Data Cost** | Synthetic examples and local files need no key. SEC filings require contact details and FRED macro series require a key. Check source, plan and coverage for US minute bars and historical security masters |
| **Paper and Live Accounts** | Built-in local paper simulation works out of the box; IBKR, Alpaca, and MT5 routes supported, with additional brokers extensible in your workspace |
| **Operating Systems** | Native Linux and macOS supported; on Windows, run core services in WSL2 and optionally pair with native MT5 Strategy Tester exports |

## 3. Daily Research Loop

Whether you test single-asset timing rules, cross-sectional factors, or futures trend strategies, QRS keeps every iteration on one auditable loop:

```mermaid
flowchart LR
    A["1. State an Idea<br/>Short hunch or full spec"] --> B["2. Agent Executes<br/>Data · Code · Backtest"]
    B --> C["3. Review in Web UI<br/>Equity · Drawdown · Trades"]
    C --> D["4. Compare Variants<br/>Change one rule · Diff runs"]
    D --> E["5. Paper Observe<br/>Observe first · Gate orders"]
```

1. **State an idea**: Share a quick hunch or exact parameters. For a brief idea, your agent applies disciplined out-of-sample splits and transaction costs; for strict specs, your agent follows your exact dates, filters, and position sizing.
2. **Review your results** in [Strategies](/strategies) or [Factors](/factors). The strategy view shows candlesticks, saved indicators, fills, and the decisions behind them. Click to select a time, then move the crosshair to compare other dates. Move into the sidebar to see returns, drawdown, and holdings at the selected time. Right-click a chart to reset all three rows.
3. **Iterate with side-by-side comparison**: Ask your agent for the next change. QRS freezes each experiment snapshot immutably so you can select multiple runs and compare return, drawdown, and turnover directly.
4. **Move to paper observation**: Connect validated strategies to a local or broker paper account. New deployments start with order submission disabled. Verify synchronization, paper accounting and alerts before deciding whether to authorize orders.

## 4. Web Navigation

The left sidebar organizes the workspace into five fixed sections:

| Section | Pages | Purpose |
| --- | --- | --- |
| **Overview** | [Overview](/) | Workspace summary, active deployments, and operational alerts |
| **Strategy Research** | [Strategies](/strategies) · [Backtests](/experiments?mode=backtest) | Browse strategy rules, compare backtests side by side, and replay trades |
| **Factor Research** | [Factors](/factors) · [Factor Experiments](/experiments?mode=research) | Inspect reusable features, public formula catalogs, and IC/quantile diagnostics |
| **Deployments** | [Paper](/deployments?env=paper) · [Live](/deployments?env=live) | Monitor equity, holdings, fill reconciliation, order gates, and health |
| **Infrastructure** | [Data](/data) · [Market Watch](/market-watch) | Check data coverage, refresh status, and cross-market benchmarks |

## 5. Example Prompts

### 5.1 Test a popular indicator or simple rule

```text
Test a dual moving-average strategy on SPY daily bars. Report overall results and the main drawdowns.
```

### 5.2 Run a controlled out-of-sample comparison

```text
Add a volatility filter to the dual moving-average strategy and compare it against the baseline.
Tune on 2018-2022, hold out 2023 onward, include transaction costs, and compare drawdown and turnover.
```

### 5.3 Evaluate a stock-selection feature

```text
Test whether "20-day return paired with rising-day volume expansion" has cross-sectional predictive power
in US equities as a formal QRS factor.
```

### 5.4 Import local files

```text
Convert my local data/futures_daily.xlsx file into the QRS data pool
and check for missing trading days or gaps.
```

### 5.5 Observe a strategy in paper mode

```text
Connect the validated trend strategy to a paper account for ongoing observation,
keeping order submission disabled for now.
```

### 5.6 Generate a custom report

```text
Build a standalone HTML report for this comparison with highlighted drawdown regimes
and a monthly return heatmap so I can read it in the browser.
```

## 6. Next Chapters

- **Quant and systematic researchers**: Start with [Philosophy](/docs/philosophy), [Domain Model](/docs/domain-model), [Data and Storage](/docs/data-and-storage), [Data Sources and Setup](/docs/data-sources), [Strategy Research](/docs/strategy-research), [Factor Research](/docs/factor-research), and [Deployments and Ops](/docs/deployments-and-ops).
- **Open-source contributors and developers**: Jump to [System Architecture](/docs/system-architecture), [Extending QRS](/docs/extending-qrs), and [Frontend and Skills](/docs/frontend-and-skills).
