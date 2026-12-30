# Factor Research

Test a single feature, an event or a score built from several factors. Fix the prediction target and measure what the blend adds.

> Blend 20-day momentum and low-volatility ranks equally. Compare both components and the blend as predictors of ten-day returns on the same stocks and dates. Report the sample size.

## Factor types and public libraries

### State and event factors

Each factor has one primary type that determines its default view.

- **State.** Examples include 20-day momentum, average turnover, historical volatility and valuation ratios. Compare cross-sectional ranks using Rank IC and the order of group returns.
- **Event.** Examples include earnings surprises, new highs and announcements. Inspect average paths before and after triggers, overlapping events and sample sizes.

### Classic factors and public catalogs

Use built-in factors as inputs or controls alongside your own.

- Select formulas from **Alpha158** (158) and **FactorMiner** (110). For **Alpha101**, ask the agent to implement selected formulas from [arXiv:1601.00991](https://arxiv.org/abs/1601.00991) in your workspace. Convert TradingView Pine formulas to Python factors or strategy functions. Check for look-ahead before statistical tests, backtests and paper or live validation.
- Standard in-memory computation suits smaller tests. Choose Polars or a graphics processing unit (GPU) backend with PyTorch CUDA for large batches.

## Start a statistical experiment

```mermaid
flowchart LR
    A["Find existing formulas<br/>Reuse parameters"] --> B["Check availability<br/>Use only information known then"]
    B --> C["Freeze the universe, labels and splits"]
    C --> D["Review coverage, decay and predictions"]
    D --> E["Backtest or archive the findings"]
```

Describe the intuition or specify the universe, horizon and out-of-sample split.

### Try a new feature

```text
Does a five-day decline with rising turnover predict a short-term reversal in US stocks? Look for an existing factor first. If needed, build and test one.
```

### Compare factors and check correlation

```text
Compare 20-day momentum and volatility for ranking US stock returns over the next five trading days. Use the same historical constituents at each date. Reserve the last period for out-of-sample testing and check factor correlation.
```

Freeze six inputs. Use point-in-time constituents to avoid survivorship bias. Specify training, validation and final holdout periods, earliest availability, the target including entry and holding period, processing such as outlier treatment, scaling and neutralization, and fixed parameters with the hypothesis.

## Read the evaluation

Open [Factors](/factors), select a factor and follow its [statistical experiment](/experiments?mode=research).

| View | Evidence | Check |
| --- | --- | --- |
| Quality | Coverage, warm-up, missing values, extremes and instrument history | Test whether changing future data affects future periods only |
| Out-of-sample decay | Validation versus training | Check stability. Open the final holdout once after fixing the design |
| Raw and processed | Switch between original and transformed values | Limit extreme noise without erasing ranking information |
| Prediction | State factors show rank information coefficient (Rank IC), its information ratio (Rank ICIR), IC hit rate, cumulative Rank IC and group returns. Events show average paths by relative period and counts | Look for ordered groups and steady cumulative performance. Constant or overly discrete values can leave groups undefined with a reason |
| Redundancy | Scorecard and pairwise correlation matrix | Identify collinearity and test the combined score separately |

## From statistics to trading

Stable validation Rank IC and monotonic group returns suggest ranking information. Check commissions, slippage, price limits and concentration in the strategy.

```text
Use the reversal factor in a weekly US stock strategy. Backtest three years with realistic commissions and slippage.
```

Switch the output, stage and sample period in the study. Open the distribution and detail tab under advanced diagnostics to check shared samples and contributions. Publish raw, processed or combined values separately. Specify the output, stage and exact version when reusing values. Use existing ranks directly. Keep processing and any labels used for fitting fixed. Change labels or statistics while keeping the input dates, instruments, frequency, time policy, auxiliary data and code identical. Recompute after scope changes. Independent studies support fixed universes and historical membership. Test daily events on one instrument separately. Event charts show statistical price paths. Distinguish triggers from samples with a complete outcome window.

Continue to [Strategy Deployment](/docs/deployments-and-ops).
