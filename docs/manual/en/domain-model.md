# Four Core Concepts

QRS organizes its pages, records and research workflow around Strategy, Factor, Experiment and Deployment.

```mermaid
flowchart TB
    subgraph Research["Research definitions"]
        S["Strategy<br/>Rules, sizing and portfolio"]
        F["Factor<br/>State or event with availability time"]
        F -.->|"Signal or filter"| S
    end
    subgraph Verify["Validation"]
        E["Experiment<br/>Code, data, dates, parameters, costs<br/>Backtest or factor evaluation"]
    end
    subgraph Engine["Execution"]
        BE1["VN.py<br/>Shared historical and continuous rules"]
        BE2["MT5 and other testers<br/>Reconcile before comparison"]
    end
    subgraph Deploy["Continuous operation"]
        D["Deployment<br/>Account, parameters and order permission"]
        D --> V1["Local paper account"]
        D --> V2["Broker paper or live account"]
    end
    S --> E
    F --> E
    E --> Engine
    S -.->|"One strategy, several accounts"| D
    E -.->|"Evidence after validation"| D
```

## Four objects

### Strategy

A strategy turns prices or factors into entries, sizes, stops, profit targets and exits. Design moving averages, channel breakouts, mean reversion, statistical arbitrage, machine learning or weighted portfolios with common inputs and accounting. The page takes parameter names in Chinese, definitions and units directly from the strategy.

### Factor

A factor can combine several inputs. Equal weights on momentum and low volatility produce a score for each stock. Equal capital budgets for two stocks or two strategies belong to a strategy.

- **State** factors such as momentum and volatility produce values at each observation. Review cross-sectional ranks and group returns. **Event** factors such as new highs and earnings releases mark triggers. Review average paths around the event.
- Record the earliest time each value was knowable. Historical decisions can only use information available then.
- Compare different lookbacks for one formula in a single experiment.

### Experiment

A backtest or factor study has a permanent ID and an immutable snapshot. Freeze code, data version, universe, dates, parameters, commission, slippage and hypothesis. Keep the original when changing a parameter or filter. Select experiments on the strategy page to compare return, drawdown and turnover.

An internal Run records the execution status and files. A typical experiment has one successful run. Retries preserve every attempt in order.

### Deployment

Bind a validated strategy to a specific account for continuous operation. Local paper, broker paper and live accounts share monitoring, ledger formats and status dimensions. Account identity and sending rights remain separate.

Each account can evolve independently with its own size and risk policy. Launches and parameter or adapter changes create immutable Releases within the deployment. These retain change history and preserve the account curve and original experiment.

## Several backtest engines

VN.py (VeighNa) shares rules between backtests and deployments. For futures, foreign exchange or contracts for difference from MT5 (MetaTrader 5) and other tools, keep original reports and fills. Reconcile a standard bundle and link it to the strategy. The page shows only supported metrics. Missing daily cost detail is identified separately from verified return and drawdown paths.

Next, see how prices, files and artifacts fit together in [Data Management](/docs/data-and-storage).
