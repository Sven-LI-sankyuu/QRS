# Development Guidelines

This chapter covers platform boundaries, web builds, shared components, coding agent skills and reference documents.

## Research and platform development

- **Research.** Keep strategies, factors, comparisons and account arrangements in `workspaces/local/`. Leave `backend/src/qrs/`, `frontend/` and `scripts/` unchanged during research.
- **Platform.** Models, queries, APIs and components must work independently of any private strategy, account or path. Verify them end to end with public synthetic cases such as `workspaces/examples/classic_channel/run.py`.

Run `ruff format` and `ruff check`. Write short Chinese docstrings for Python modules, classes and functions. Use two spaces, multiline layouts and small components in TypeScript and TSX. Generate interface types from OpenAPI where possible.

## Frontend conventions

The browser selects a supported language on first use and defaults to English. Under Settings → Appearance → Language choose 简体中文, 简体中文（中文优先）, English, 日本語 or 한국어. Non-English labels include (Language). Chinese-first omits repeated English expansions. Missing Japanese or Korean messages use English. Preferences synchronize across tabs on this origin. The manual switches whole chapters in four languages. Both Chinese choices share the same text. Research names and historical records retain their original wording.

Overview and Data open the same alert drawer. Copy repair instructions by default. Selecting developer feedback asks the agent to check existing issues before submitting sanitized feedback if necessary. The browser only copies text. Paste it into your agent. In the tour use Esc to skip and arrow keys to change steps.

### Two builds

`frontend/` uses Vite, React 19, TypeScript, Tailwind CSS v4, TanStack Router and TanStack Query with `pnpm`. Both builds read `docs/manual/`.

- `pnpm build` serves the local workspace and public read-only entry. `GET /api/runtime-config` supplies access mode and capabilities.
- `pnpm build:pages` creates static GitHub Pages without `/api` requests. It shares the brand view and three-column reader, supports a `basepath` and creates per-page HTML entries.

### Components and layout

Use `frontend/src/components/ui/` backed by `vendor/next-shadcn-dashboard-starter` and `@base-ui/react`.

| Use | Component |
| --- | --- |
| Forms, dialogs, drawers, badges, sidebar and hints | `@/components/ui/*` and `ui/select` for choices |
| Lists | `@/components/data-table` for search, filters, sorting and paging |
| Peer views | `ViewTabs` with `TabsList variant="line"`, transparent background and 2px underline |
| Financial and statistical charts | TradingView Lightweight Charts for equity, drawdown and prices. Load Apache ECharts on demand for distributions |
| Website and docs | Monochrome geometry at `/about`. Use `react-markdown`, `remark-gfm` and lazy Mermaid at `/docs/*` |

1. Place Overview (`/`) above strategy research, factor research, deployment and infrastructure. Put Docs and Settings below. Choose a theme under `/settings`. Follow the system unless light or dark is fixed.
2. Use `DataTable` filters in the toolbar. Strategy and factor details share identity columns, rationale or formula, experiments and parameter definitions. Strategies also list deployments.
3. Reviews use a compact identity strip, one line of key metrics, a synchronized 12-column grid and collapsed heavy details.
4. Convey meaning with titles, units, columns and controls. Keep missing data, delays, basis differences and errors visible. Right-align numbers using `font-mono tabular-nums`.

## Agent skills

Under `.agents/skills/` the `qrs-*` family defines required platform procedures. Choose `research-*` methods to suit the study.

| Type | Skill | Task | Checks |
| --- | --- | --- | --- |
| Platform | `qrs-development` | Core, APIs and web | Four domains, research boundaries, data, processes and components |
| Platform | `qrs-market-watch` | Layouts, watchlists, custom previews | Versions, coverage, plots and transition to research |
| Platform | `qrs-workflow` | Backtests, comparisons and factors | Registration, read-only `DataFeed`, freezing and web catalog |
| Platform | `qrs-data` | Imports, historical membership and diagnosis | Asset layers, transport, dependencies, `PITDataPanel` and `qrs data doctor` |
| Platform | `qrs-backtest-ingest` | External testers including MT5 | Canonical v1.1, four-level reconciliation and catalog verification |
| Platform | `qrs-deployment` | Paper, live and `qrs ops` | `Release`, sending permissions, supervision, statements and alerts |
| Research | `research-factor` | Design and out-of-sample decay | Causality, quality, cross-sectional and event tests, redundancy |
| Research | `research-futures-attribution` | Single futures, continuous series and CFDs | Six months, one and three years, weekly and monthly returns, regimes and drawdowns |

## Reference documents

For field definitions and protocols, consult the public repository.

- [Principles](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Principle.md) covers terminology and contribution boundaries.
- [Architecture](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Architecture.md) describes modules, configuration and data flow.
- [Getting started](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/GettingStarted.md) covers dependencies, synthetic tests and local startup.
- [Data feeds](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md) · [Backtest bundles](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BacktestEngineCanonical.md) · [Strategy parity](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/StrategyCoreParity.md) · [Factor research](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/FactorResearch.md) · [Broker deployment](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BrokerDeployment.md) · [Notifications](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/Notifications.md).
