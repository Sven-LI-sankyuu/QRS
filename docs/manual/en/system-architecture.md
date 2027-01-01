# System Architecture

This chapter covers the layers, domain boundaries, adapters, workspace, command-line controls and supervision used by QRS developers.

## Layers and data flow

Python domain services, an HTTP query interface, a React client and a supervisor work together. Use the command-line interface (CLI) for registration and trading controls. Running services record facts. Experiment indexes can be rebuilt from frozen artifacts. Deployment `events.sqlite3` holds primary events. Preserve the ledger and audit trail. The local browser can also save watch layouts and request a restricted restore of reproducible results.

```mermaid
flowchart TB
    CLI["qrs CLI<br/>Registration, control and JSON output"] --> SVC["Domain services<br/>strategy · factor · experiment · deployment · data · brokers"]
    SVC --> DISK["Durable records<br/>DataFeed partitions, Experiment artifacts, Deployment events.sqlite3"]
    DISK --> REG["SQLite Registry<br/>Rebuildable index"]
    DISK --> QS["QueryService<br/>Read-only results and status"]
    REG --> QS
    QS --> CLI
    QS --> API["FastAPI on 18999<br/>Queries and restricted rehydrate"]
    API --> WEB["React + TanStack on 16888<br/>One build for local use and read-only sign-in"]
    OPS["qrs ops supervise<br/>services.yaml + ops.db"] -.->|"Tiered supervision"| API
    OPS -.->|"Tiered supervision"| WEB
    OPS -.->|"Tiered supervision"| WORKERS["maintenance · deployment_runtime · gateway · notifications"]
```

## Backend domains and infrastructure

Manage Python 3.13 dependencies with `uv`. Source lives in `backend/src/qrs/`.

| Module | Responsibility |
| --- | --- |
| `contracts.py`, `config.py`, `io.py`, `plugins.py` | Shared Pydantic contracts, path resolution, file access and plugin discovery |
| `workspace.py`, `workspace_git.py` | `qrs init`, entry registration and retirement (`register` / `retire`) and local Git |
| `data/` | `assets/` versions, `sources/` providers, `pipelines/` merges and schedules, `quality/` audits and `research/` point-in-time reads with `PITDataPanel` |
| `strategy/` | Definitions, registration, composition, native templates and decision adapters |
| `factor/` | Definitions, classics, `library/catalogs/` sources, Polars or optional PyTorch CUDA computation and `evaluation/` statistics |
| `experiment/` | `definition/` registration and indexes, `runs/` status, `backtest/engines/` VN.py and MT5 adapters, `artifacts/` reconciliation and storage tiers |
| `deployment/`, `brokers/` | Continuous operation, immutable releases, checkpoints and recovery in `deployment/`. Account contracts, `simulated`, `ibkr`, Alpaca, MT5 and reconciliation in `brokers/` |
| `analytics/`, `api/`, `cli/` | Performance and attribution, FastAPI queries via `QueryService` and Typer CLI |
| `notifications/` | SQLite outbox, event contracts, workspace routing, Feishu and webhook adapters and independent delivery |
| `storage/`, `ops/` | Content-addressed source storage, SQLite indexing, supervision, restart limits and alerts |

The backend projects `audit_state × eligibility` and `lifecycle × execution_gate × health` once for display. Avoid a query per row and large detail arrays in lists.

## Two compatibility layers and the workspace

### Strategy, backtest and deployment

Reuse VN.py templates, historical and real-time engines. Share inputs, decisions, state and feedback including capital release, position caps, protection and closing rules. Each run has one source of fills and one final sender. Native MT5 testers and terminals follow the same registration, freezing and four-level reconciliation requirements.

### Deployment and broker

- **Broker Fact Adaptation** converts snapshots, fills, statements and transfers into local account facts. Performance removes verified transfer effects for display. Risk and equity use actual funds.
- **Broker Command Adaptation** converts standard requests to broker calls. Together with deployment it enforces halts, permission and duplicate prevention.

### Platform and workspace

Keep strategies, factors, plans, account settings and proprietary adapters in `workspaces/local/` with separate local Git. Put custom engines in `workspaces/local/extensions/<purpose>/`. Use official commands and public contracts. Keep user imports out of the core and public tests.

## CLI and optional dependencies

### Command families

The `qrs` entry is `backend/src/qrs/cli/app.py`. Check `qrs <command> --help` for arguments.

| Family | Examples | Purpose |
| --- | --- | --- |
| `qrs init` | `--dir` / `--with-examples` / `--with-demo` | Initialize configuration, Git and optional examples |
| `qrs workspace` | `register` / `retire` / `publish-view` | Register, retire or publish reviewed workspace entries |
| `qrs source` / `qrs data` / `qrs universe` | `feeds` / `merge` / `import-feeds` / `audit` / `doctor` / `publish-factor-values` | Source capabilities, four checks, imports, point-in-time universes and diagnosis |
| `qrs strategy` / `qrs factor` | `list` / `show` / `validate` / `show-run` | Read definitions, check causal computations and view factor results |
| `qrs experiment` / `qrs run` | `register` / `register-batch` / `run` / `verify-bundle` / `ingest-bundle` | Freeze, execute with `full` or `compact` storage and reconcile external bundles |
| `qrs execution` | `inspect` / `freeze` / `check` / `status` / `audit` / `replay` | Verify a separate paper account, frozen release, original orders and strategy callbacks |
| `qrs deployment` / `qrs broker` | `create` / `prepare-release` / `set-state` / `halt` / `resume` / `view` | Manage paper and live deployments, releases, account facts and halts |
| `qrs storage` / `qrs registry` | `report` / `prune --tier warm\|cold` / `rehydrate` | Report storage, prune reproducible details, verify restores and rebuild indexes |
| `qrs notifications` | `produce` / `status` / `list` / `preview` / `serve` | Produce events, check queues and receipts, preview cards and run the sender |
| `qrs market-watch` / `qrs api` / `qrs ops` | `serve` / `supervise` / `status` / `up` / `down` / `restart` | Refresh three markets, serve queries and supervise services |

### Packages

Install `qrs-sven`. Both the command and import name are `qrs`. The base covers data, offline factors and local simulation. Choose `vnpy` for historical and continuous trading, `ibkr` for VN.py and IBKR, `data` for OpenBB, `research` for analysis and Polars, `ml` for LightGBM and scikit-learn and `gpu` for PyTorch CUDA. `full` includes data, research, ibkr and ml. Install GPU support separately. Missing capabilities produce an explicit error.

For IBKR, both `ibkr` and `full` require a separate install of `ibapi` from `source/pythonclient` in the same environment. Follow [IBKR's instructions](https://www.interactivebrokers.com/docs/tws-api/doc/unique-configurations/updating-the-python-interpreter) and verify the import and version before freezing a release.

## Supervision and notifications

Use `qrs ops supervise --config <services.yaml>`. The YAML declares argument arrays, probes (`http`, `heartbeat`, `process`) and log rotation. Runtime state is in `ops.db`.

- `infra` covers API, web, maintenance and delivery. Back off after exits and trip the circuit breaker on repeated crashes.
- By default, the supervisor runs the disarm command and places a `trading_stateful` service in `crashed_locked` after an unexpected exit. Reconcile positions and the ledger before explicitly enabling recovery.

A separate paper account can opt into `reconcile_account` with an `account` health check under `trading_stateful`. The supervisor may run only `start … resume` with the existing account, release and ledger. The account process alone sends orders. It checks pending orders by original reference before delivering feedback to the strategy process. Halts, pauses, the block on all writes and used limits survive restart. The web interface and notifications read committed records.

Continuous subscriptions keep the slots needed for complete minute bars. Gaps in protection take priority for bid and ask quotes. The strategy uses inputs available at decision time. The account checks protection on each fill and matches late fees by execution identity, even on the next day.

Enable `configs/notifications/settings.yaml` as needed. `produce` writes domain events to a SQLite outbox. A separate `serve` worker handles network delivery. Defaults cover new deployments. Override individual settings with `metadata.notifications`.

Next, see [Extending QRS](/docs/extending-qrs).
