# Design Philosophy

Four choices keep research traceable and make collaboration between researchers and coding agents easier.

## The researcher sets the question

Researchers propose hypotheses, interpret markets and judge risk. Agents write code, prepare data, run batches of backtests and inspect logs. The control interface and built-in instructions enforce engineering and data checks.

- **Researcher.** Give a rough idea or detailed rules. Read the charts, assess the logic and set risk limits.
- **Agent.** Check imports, registration, execution and deployment changes. Verify sample splits, costs, frozen records and permissions.

## Name each object precisely

Alpha can mean a strategy, feature, model score, excess return or regression intercept. Ambiguity makes studies difficult to compare. QRS organizes work around Strategy, Factor, Experiment and Deployment. It retains Alpha in published library names and in the context of a defined regression. See [Four Core Concepts](/docs/domain-model).

## Separate review and control

- The browser displays equity, drawdowns, positions, fills, factor tests and operational alerts.
- Data imports, registration, starting or stopping deployments and changing order permission go through authorized controls. A local review can restore reproducible details of a historical experiment from its frozen snapshot.

## Share trading rules

Separate backtest and live implementations can disagree on released funds, position limits, protection and closing constraints. VN.py (VeighNa) is the primary framework for sharing complete rules across historical runs, paper and live accounts. Standard bundles bring native MetaTrader 5 (MT5) and other results into common reconciliation and review.

Each deployment can set parameters for account size and risk while sharing the strategy. Keep private strategies, factors and non-secret account settings in the workspace’s own local Git repository.

Continue to [Four Core Concepts](/docs/domain-model).
