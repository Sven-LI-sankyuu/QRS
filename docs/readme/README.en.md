<p align="center">
  🌐 <a href="../../README.md"><strong>🇨🇳 中文</strong></a> · <strong>🇺🇸 English</strong> · <a href="README.ja.md"><strong>🇯🇵 日本語</strong></a> · <a href="README.ko.md"><strong>🇰🇷 한국어</strong></a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="../assets/qrs-banner-light.svg" />
  <img src="../assets/qrs-banner-light.svg" alt="QRS · Do Quant Research with Your Own Agent" width="100%" />
</picture>

<h1 align="center">QRS: Do Quant Research with Your Own Agent</h1>

<p align="center">
  The open-source, self-hosted quant research workspace built for <strong>coding agents</strong> · Early Preview (ZH / EN / JA / KO UI)
</p>

<p align="center">
  🌐 <a href="https://qrs.sven-li.com/en/"><strong>Website</strong></a> ·
  📖 <a href="https://qrs.sven-li.com/docs/tldr/?lang=en-US"><strong>Docs</strong></a> ·
  📦 <a href="https://qrs.sven-li.com/docs/data-sources/?lang=en-US"><strong>Data Sources</strong></a> ·
  <a href="https://raw.githubusercontent.com/Sven-LI-sankyuu/QRS/main/docs/assets/qrs-teaser-en-20s.webp"><strong>20-second demo</strong></a> ·
  🤝 <a href="../../CONTRIBUTING.md"><strong>Contributing</strong></a>
</p>

<p align="center">
  <img src="../assets/qrs-teaser-en-20s.webp" alt="QRS 20-second product teaser: data sources, popular indicator tests, trade replay on candlestick charts, and intraday drawdown (Public Demo)" width="100%" />
</p>

---

## Start with One Message

Send this prompt directly to your own coding agent (**Claude Code**, **Codex**, **DeepSeek Harness**, **WorkBuddy**, **Cursor**, **Windsurf**, **OpenCode**, or **Antigravity**):

```text
Deploy https://github.com/Sven-LI-sankyuu/QRS locally, run the built-in synthetic
example end to end, start the web interface, and confirm I can view the results.
```

The built-in synthetic example runs offline with zero API keys or broker credentials, covering factor evaluation, a VN.py backtest, and local paper simulation. Your strategies, datasets, and broker keys stay inside your own local workspace.

> **Ask any AI directly about QRS**: Drop `https://qrs.sven-li.com/en/` or `https://github.com/Sven-LI-sankyuu/QRS` into ChatGPT, Claude, DeepSeek, or WorkBuddy and ask in plain language.

For the [DeepSeek Harness research plugin](../../integrations/deepseek-harness/README.md), keep your workspace outside the installation directory and reuse it across upgrades.

---

## What You Can Do

- **Market Watch** lets you compare symbols and timeframes across one, two, or four charts. Save your watchlist and layouts, then copy the visible date range and indicator settings for your agent to investigate.
- **Verify strategies and indicators you discover online**: Hand any TradingView indicator formula or trading idea to your own agent to run out-of-sample tests with fees and slippage in minutes.
- **TradingView-grade K-line and indicator replay**: Built on TradingView Lightweight Charts with fullscreen focus mode, resizable three-pane layouts, and intraday vs. daily drawdown views. Inspect frozen channel bands recorded at order time and click any fill for its rationale.
- **Dedicated factor and indicator research**: Ships 369 public formulas (**Alpha101** reproduced from [arXiv:1601.00991](https://arxiv.org/abs/1601.00991), **Alpha158**, and **FactorMiner**) alongside classic factors. Compare quantile NAV, two-way turnover, and rolling Rank IC in one cockpit, with optional Polars, LightGBM / scikit-learn, and PyTorch CUDA extras.
- **Curated free and low-cost multi-market data system**: Skip the most painful part of quant research: finding, cleaning, and de-leaking data. Start with zero-key offline demos, public daily feeds, Binance historical archives, and local CSV / Parquet, then expand to SEC filings, FRED macro vintages, Alpaca / Massive US minute bars and security masters, MT5 imports, and IBKR feeds. Every release passes four-stage availability auditing with per-provider proxy controls ([Data Sources and Setup](https://qrs.sven-li.com/docs/data-sources/?lang=en-US)).
- **From backtest to paper and live runs, 100% local**: Reuses the battle-tested **VN.py** framework across backtests and continuous deployments, reconciles external **MT5** bundles, supports Feishu / Webhook alerts, and keeps deployment dashboards strictly read-only with orders off by default.

---

## Interface Preview

<p align="center">
  <img src="../assets/preview-backtest.png" alt="QRS Single-Asset K-Line Cockpit (Public Demo)" width="100%" />
  <br />
  <sub>Single-Asset K-Line Replay: frozen strategy bands, trade markers, decision rationales, and equity/drawdown panes (Public Demo)</sub>
</p>

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="../assets/preview-portfolio.png" alt="QRS Multi-Asset 4h Portfolio Review (Public Demo)" width="100%" />
      <sub>Multi-Asset 4h Rotation: asset divergence, one-click K-line drill-down, and intraday drawdown</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="../assets/preview-factor.png" alt="QRS Two-Row Factor Research Cockpit (Public Demo)" width="100%" />
      <sub>Factor Research Cockpit: leaderboard, quantile NAV, cost drag, and rolling Rank IC</sub>
    </td>
  </tr>
</table>

<p align="right"><sub>See also: <a href="../assets/preview-docs.png">Manual Reader Preview</a></sub></p>

---

## Example Prompts

```text
# Myth-bust a popular TradingView indicator
Translate TradingView's SuperTrend and Squeeze Momentum into leakage-checked
Python factors, run an out-of-sample US equity test with fees and slippage,
and show where the main drawdowns occur.
```

```text
# Controlled out-of-sample strategy comparison
Add a volatility filter to the dual moving-average strategy and keep the baseline
for comparison. Fit on 2018-2022, hold out 2023 onward, include fees and slippage,
and compare drawdown and turnover.
```

```text
# Observe in a paper account with order gates off
Deploy the validated trend strategy to a paper account with the order gate
disabled so I can verify sync and fills first.
```

<details>
<summary>More prompt examples (quick test / factor study / import Excel / standalone HTML report)</summary>

- **Quick test**: `Backtest a dual moving-average strategy on SPY daily data and summarize where the main drawdowns occur.`
- **Factor evaluation**: `Test whether 20-day return combined with up-day volume expansion predicts forward returns on US equities.`
- **Import local data**: `Convert and import my local data/futures_daily.xlsx into the data pool and check for missing sessions.`
- **Custom HTML report**: `Redraw the comparison chart with annotated drawdown periods and a monthly return heatmap, then build a standalone HTML report page for this study.`

</details>

---

## Core Model & Positioning

Dropping the ambiguous "alpha" layer, QRS organizes research into four orthogonal objects:

| Core Object | Role in QRS |
| --- | --- |
| **Strategy** | Complete trading rules, position sizing, risk exits, and multi-factor combinations |
| **Factor** | Reusable state or event features with explicit `available_at` timestamps and statistical testing |
| **Experiment** | Immutable contract freezing code, data revision, date range, parameters, and transaction costs |
| **Deployment** | Continuous local paper, broker paper, or live execution with independent releases and order gates |

<details>
<summary><strong>Positioning alongside VN.py, Qlib, RD-Agent & TradingAgents</strong></summary>

| Project | Primary Focus | Relationship & Distinction |
| --- | --- | --- |
| **VN.py (VeighNa)** | Algorithmic trading framework & broker gateways | Primary trading framework reused by QRS for backtests and continuous deployments |
| **Qlib** | AI-oriented ML quant investment platform | Focused on ML workflows; QRS focuses on coding-agent orchestration, immutable contracts, and deployment observation (also shipping public Alpha158 catalog) |
| **RD-Agent** | Autonomous factor & model R&D agent | Built-in autonomous loop; QRS stays model- and client-agnostic for your own coding agent |
| **TradingAgents / Vibe-Trading** | Multi-agent decision simulation & conversational tools | Focused on natural-language loops; QRS focuses on leakage-safe PIT data pools, reconciled ledgers, and guarded live observation |
| **QRS** | **The Quant Research Workspace for Coding Agents** | Domain-specific financial harness (PIT data pool, immutable contracts, built-in skills, TradingView cockpits, and order gates) |

</details>

<details>
<summary><strong>FAQ</strong></summary>

- **How does QRS relate to VN.py?** VN.py is the default backtest and live execution framework reused by QRS. QRS adds a leakage-safe `DataFeed` pool, immutable experiment registration, factor statistics, canonical multi-engine ingestion (including MT5), read-only cockpits, and guarded deployment controls.
- **Which coding agents and models work with QRS?** Fully model- and client-agnostic. Any local coding agent (Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity) works directly via `.agents/skills/` and the `qrs` CLI.
- **How does QRS prevent look-ahead bias?** All datasets flow through versioned `DataFeed` snapshots and `PITDataPanel`, enforcing per-row `available_at`, exchange calendars, and label maturity timestamps.
- **Where do my strategies, private data, and broker keys stay?** Use local Git for strategy code and non-secret configuration. Keep credentials, raw data and run storage out of version control. Deployment views are read-only. You can change display preferences in your browser.

</details>

<details>
<summary><strong>Developer & Quick CLI Reference</strong></summary>

On Linux, run `scripts/web/start-web-stack.sh prepare` from the repository root, then `scripts/web/start-web-stack.sh start`. The first command copies examples into a new workspace. To install each component separately and run the example, use the steps below instead.

Requires Python 3.13, `uv`, Git, and Node.js / `pnpm` (versions specified in `frontend/package.json`):

```bash
git clone https://github.com/Sven-LI-sankyuu/QRS.git
cd QRS

# 1. Install backend with VN.py extra (or ./backend for core data/factor/paper-sim only)
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'

# 2. Run the offline synthetic example (factor study + VN.py backtest + paper sim)
.venv/bin/python workspaces/examples/classic_channel/run.py ./workspaces/local
export QRS_WORKSPACE="$PWD/workspaces/local"

# 3. Build and start the web interface (default http://127.0.0.1:16888)
(cd frontend && pnpm install --frozen-lockfile && pnpm build)
.venv/bin/qrs api serve        # Terminal 1 (with QRS_WORKSPACE set)

# Terminal 2 (with the same QRS_WORKSPACE)
export QRS_WORKSPACE="$PWD/workspaces/local"
cd frontend
pnpm start
```

Use the ten-session example above for a quick check. The optional [offline showcase](../../workspaces/examples/quickstart_showcase/README.md) runs a year of paired backtests, a two-factor study, a 14-asset rotation and a finite paper replay that ends paused. Allow several minutes or more. Use a new empty directory, point both web processes at it and open the paths in `workspaces/showcase/result.json`.

```bash
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/quickstart_showcase/run.py ./workspaces/showcase
export QRS_WORKSPACE="$PWD/workspaces/showcase"
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
```

Optional Python extras include `vnpy`, `ibkr`, `data`, `research`, `ml`, `gpu` and `full`. Run `qrs --help` for CLI help. Contributors can run `git config core.hooksPath .githooks` once per clone to enable lightweight local push checks. The official repository runs full validation on pull requests and pushes to `main`. Use `python3 scripts/ci/pre_push.py --quick` to reproduce a check or `bash scripts/ci/check-ci.sh all` for full local CI validation.

</details>

---

## Links, Acknowledgments & License

- **Documentation**: [Website](https://qrs.sven-li.com/en/) · [Quick Start (EN)](https://qrs.sven-li.com/docs/tldr/?lang=en-US) · [Data Sources (EN)](https://qrs.sven-li.com/docs/data-sources/?lang=en-US) · [Architecture (ZH)](https://qrs.sven-li.com/docs/system-architecture) · [Getting Started (ZH)](../GettingStarted.md) · [Issues](https://github.com/Sven-LI-sankyuu/QRS/issues)

Thank you to the maintainers and contributors of **[VN.py / VeighNa](https://github.com/vnpy/vnpy)** and its ecosystem (see [THIRD_PARTY_NOTICES.md](../../THIRD_PARTY_NOTICES.md)). QRS code and documentation are licensed under [AGPL-3.0-only](../../LICENSE); for alternative licensing, see [COMMERCIAL.md](../../COMMERCIAL.md).

> **Disclaimer**: For academic discussion only. Views do not represent any organization, institution or individual. No investment or legal advice is provided.

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-en?name=Sven-LI-sankyuu-qrs-readme-en&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS English README visits" height="36" />
  </a>
</p>
