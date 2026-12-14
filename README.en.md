<p align="center">
  🌐 <a href="README.md"><strong>🇨🇳 中文</strong></a> · <strong>🇺🇸 English</strong> · <a href="README.ja.md"><strong>🇯🇵 日本語</strong></a> · <a href="README.ko.md"><strong>🇰🇷 한국어</strong></a>
</p>

> **Early Preview**: QRS is actively evolving. Try it locally with your coding agent, open issues, or co-build with us (the web interface supports live ZH / EN / JA / KO switching, with the full user manual currently in Chinese).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/qrs-banner-light.svg" />
  <img src="docs/assets/qrs-banner-light.svg" alt="QRS · The Quant Research Workspace for Coding Agents" width="100%" />
</picture>

# QRS: The Quant Research Workspace for Coding Agents

🌐 [Website](https://qrs.sven-li.com/) · 🎬 [Demo Video](https://qrs.sven-li.com/media/qrs-launch-en.mp4) · 📖 [Docs](https://qrs.sven-li.com/docs/tldr) · 🤖 [llms.txt](https://qrs.sven-li.com/llms.txt) · 🤝 [Contributing](CONTRIBUTING.md)

**QRS** (*Quant Research System*) is **the deterministic multi-market quantitative research and trading workspace built for coding agents**. Turn market hypotheses into reproducible factor studies, strategy backtests, and continuous live deployments with Claude Code, Codex, DeepSeek Harness (`dsh`), WorkBuddy, Cursor, Windsurf, OpenCode, or Antigravity.

Dropping the ambiguous "alpha" layer, QRS organizes research into **Strategies**, **Factors**, **Experiments**, and **Deployments**, backed by immutable contracts, auditable disk artifacts, and strict separation between CLI control and read-only web observation.

## Start with One Message

In a coding agent that can read and write local files and run terminal commands (such as Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, or Antigravity), send:

```text
Deploy https://github.com/Sven-LI-sankyuu/QRS locally, run the built-in synthetic example end to end, start the web interface, and confirm I can open the results in a browser.
```

The built-in synthetic example runs offline with zero API keys or broker credentials, covering factor evaluation, a VN.py portfolio backtest, and a local simulated paper deployment. Your strategies, private data, and broker credentials stay inside your own local workspace; QRS runs completely locally.

> **Ask any AI directly about this repo**: Unsure how a feature works or whether QRS fits your trading idea? Drop `https://github.com/Sven-LI-sankyuu/QRS` and `https://qrs.sven-li.com/llms.txt` into ChatGPT, Claude, DeepSeek, WorkBuddy, or any web-connected AI assistant and ask in plain language.

## Demo Video & Interface Preview

<a href="https://qrs.sven-li.com/media/qrs-launch-en.mp4">
  <img src="docs/assets/qrs-teaser-en-20s.gif" alt="QRS 20-second product teaser: factor evaluation, frozen K-line trade review, and intraday drawdown comparison (Public Demo)" width="100%" />
</a>

> Watch the full 88-second product launch film with audio: [English (MP4)](https://qrs.sven-li.com/media/qrs-launch-en.mp4) · [中文版 (MP4)](https://qrs.sven-li.com/media/qrs-launch-zh.mp4).

<img src="docs/assets/preview-backtest.png" alt="QRS Single-Asset K-Line Cockpit with Frozen Strategy Bands, Trade Markers, and Account Return/Drawdown (Public Demo)" width="100%" />

<img src="docs/assets/preview-portfolio.png" alt="QRS Multi-Asset 4h Portfolio Review Comparing Asset Divergence, Intraday Drawdown, and Activity Markers (Public Demo)" width="100%" />

<img src="docs/assets/preview-factor.png" alt="QRS Two-Row Factor Research Cockpit with Leaderboard, Quantile NAV, and Rolling Rank IC (Public Demo)" width="100%" />

[Manual Reader Preview](docs/assets/preview-docs.png)

## Core Model & Capabilities

| Core Object | Role in QRS |
| --- | --- |
| **Strategy** | Complete trading rules, position sizing, risk exits, and multi-factor combinations |
| **Factor** | Reusable state or event features with explicit `available_at` timestamps and statistical testing |
| **Experiment** | Immutable contract freezing code, data revision, date range, parameters, and transaction costs for side-by-side comparison |
| **Deployment** | Continuous local paper, broker paper, or live execution with independent releases, parameters, and order gates |

Key implemented capabilities:

- **Trace a fill to its decision**. Resize the three rows in full screen to compare prices, account drawdown and actual holdings. The chart shows frozen channel and moving average values from recorded decisions. Temporary overlays have separate labels.

- **Shared Trading Core via VN.py**: Uses **VN.py (VeighNa)** as the primary trading framework so historical backtests and continuous deployments share full trading rules. External backtest engines such as **MT5 (MetaTrader 5)** ingest into the same review UI via Canonical Backtest Bundle v1.1 verification.
- **Factor Catalog & Optional Compute Backends**: Ships classic factors plus public **Alpha158** (158 items) and **FactorMiner** (110 items) catalogs (for **Alpha101**, ask your agent to reproduce formulas locally from [arXiv:1601.00991](https://arxiv.org/abs/1601.00991); external TradingView Pine formulas can likewise be translated by your Coding Agent into leakage-checked Python `Factor` definitions or strategy rules reusing the full evaluation, backtest, and deployment workflow). Supports optional Polars, ML (`lightgbm` / `scikit-learn`), and PyTorch CUDA GPU extras.
- **Leakage-Safe Data Pool**: Supports public daily feeds, broker feeds, and user-owned CSV / Parquet ingestion (Excel files can be converted and imported by your agent), point-in-time universes, historical revision conflict guards, and hot/warm/cold artifact lifecycle management.
- **Read-Only Deployment Observation & Notifications**: Paper and live web pages remain strictly read-only with orthogonal lifecycle, order-gate, and health states, plus cash-flow-adjusted return views alongside real account equity for risk checks. Optional workspace-configured notifications deliver Feishu or Webhook alerts and daily close summaries.

## Example Prompts

You decide how brief or detailed to be. Short prompts let the agent apply sensible defaults; detailed prompts lock exact windows, filters, and cost models.

- **Myth-bust a popular indicator or strategy**: `Translate TradingView's SuperTrend and Squeeze Momentum formulas into leakage-checked Python factors, run an out-of-sample test with commissions and slippage, and show where the drawdowns happen.`
- **Quick strategy test**: `Backtest a dual moving-average strategy on SPY daily data and summarize where the main drawdowns occur.`
- **Controlled comparison**: `Add a volatility filter to the previous strategy while keeping the original experiment for comparison. Fit parameters on 2018-2022, hold out 2023 onward, include commissions and slippage, and compare drawdown and turnover.`
- **Factor evaluation**: `Test whether 20-day return combined with up-day volume expansion predicts forward returns on US equities.`
- **Import local data**: `Convert and import my local data/futures_daily.xlsx into the data pool and check for missing sessions.`
- **Paper observation**: `Deploy the validated trend strategy to a paper account with the order gate disabled so I can verify sync and fills first.`
- **Custom charts & HTML study report**: `Redraw the comparison chart with annotated drawdown periods and a monthly return heatmap, then build a standalone HTML report page for this study so I can read it in my browser.`

## Isolated Workspace

Strategies, factors, experiment plans, and broker configurations live in an isolated local workspace managed by its own Git repository, separate from the platform codebase. Missing data, revision conflicts, and runtime errors are surfaced directly.

## Positioning Alongside Quant & AI Trading Projects

| Project | Primary Focus | Relationship & Distinction |
| --- | --- | --- |
| **VN.py (VeighNa)** | Algorithmic trading framework & broker gateways | Primary trading framework reused by QRS for backtests and continuous deployments |
| **Qlib** | AI-oriented ML quant investment platform | Focused on ML workflows; QRS focuses on coding-agent orchestration, immutable experiment contracts, and deployment observation (also shipping public Alpha158 catalog) |
| **RD-Agent** | Autonomous factor & model R&D agent | Built-in autonomous loop; QRS stays model- and client-agnostic for your own coding agent |
| **TradingAgents / Vibe-Trading** | Multi-agent decision simulation & conversational tools | Focused on natural-language trading loops; QRS focuses on leakage-safe PIT data pools, reconciled ledgers, and guarded live observation |
| **QRS** | **The Quant Research Workspace for Coding Agents** | Domain-specific financial agent harness with unified data pools, immutable contracts, built-in skills, read-only cockpits, and order gates |

## FAQ

- **How does QRS relate to VN.py?** VN.py is the default backtest and live execution framework reused by QRS. QRS adds a leakage-safe `DataFeed` pool, immutable experiment registration, factor statistics, canonical multi-engine bundle ingestion (including MT5), read-only review dashboards, and guarded deployment controls.
- **Which coding agents and models work with QRS?** QRS is completely model- and client-agnostic. Any local coding agent that can edit files and run shell commands (Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity) works directly via `.agents/skills/` and the `qrs` CLI.
- **How does QRS prevent look-ahead bias?** Market, fundamental, macro, and constituent datasets flow through versioned `DataFeed` snapshots and a point-in-time (`PITDataPanel`) reader that enforces per-row `available_at`, exchange calendars, and label maturity timestamps.
- **Where do my strategies, private data, and broker keys stay?** Everything stays locally inside your isolated workspace directory. QRS runs fully self-hosted, and the web dashboard stays strictly read-only with order submission disabled by default.

<details>
<summary><strong>Developer & Quick CLI Reference</strong></summary>

Requires Python 3.13, `uv`, Git, and Node.js / `pnpm` (versions specified in `frontend/package.json`):

```bash
# 1. Install backend with VN.py extra (or ./backend for core data/factor/paper-sim only)
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'

# 2. Run the offline synthetic example (factor study + VN.py backtest + paper sim)
.venv/bin/python examples/classic_channel/run.py ./workspace
export QRS_WORKSPACE="$PWD/workspace"

# 3. Build and start the web interface (default http://127.0.0.1:16888)
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
.venv/bin/qrs api serve        # Terminal 1 (with QRS_WORKSPACE set)
pnpm --dir frontend start      # Terminal 2 (with the same QRS_WORKSPACE)
```

Optional Python extras: `vnpy`, `ibkr`, `data`, `research`, `ml`, `gpu`, `full`. Run `qrs --help` and `qrs <command> --help` for full CLI documentation.

</details>

## Acknowledgments & License

Thank you to the maintainers and contributors of **[VN.py / VeighNa](https://github.com/vnpy/vnpy)** and its ecosystem, on which QRS's primary trading path is built. Additional dependencies and attributions are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

QRS code and documentation are licensed under [AGPL-3.0-only](LICENSE). For alternative licensing options, see [COMMERCIAL.md](COMMERCIAL.md).

> **Disclaimer**: For academic discussion only. Views do not represent any organization, institution or individual. No investment or legal advice is provided.

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-en?name=Sven-LI-sankyuu-qrs-readme-en&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS English README visits" height="36" />
  </a>
</p>
