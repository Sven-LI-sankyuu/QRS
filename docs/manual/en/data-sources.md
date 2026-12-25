# Data Sources and Setup

Check the pool first. Reuse a published version when it covers the instruments, dates, intervals, adjustments and information available at the decision time. **Access and readiness** checks setup. Inspect the version, latest covered date and audit separately to establish research eligibility.

Official guidance checked on 2026-12-14. Registration, history limits, subscriptions and charges depend on region, account and product. Check current provider terms before use.

## 1. Four-Tier Data Ecosystem

| Access | Sources and coverage | Next step |
| --- | --- | --- |
| No key | Synthetic stocks, benchmarks, delayed disclosures and local CSV or Parquet | Run the offline check. Convert spreadsheets first and check the schema and availability times |
| No key | [Yahoo Finance](https://finance.yahoo.com/) adjusted US daily bars and global watchlists, [Eastmoney](https://quote.eastmoney.com/) mainland China A-share displays | [Stooq](https://stooq.com/) is an explicit US stock and ETF display backup. Install the data extra for [OpenBB](https://docs.openbb.co/) paired daily bars and audit the calendar |
| No key | Current [Shanghai](https://www.sse.com.cn/assortment/stock/list/share/) and [Shenzhen](https://www.szse.cn/market/product/stock/list/index.html) listings, [TDX daily files](https://www.tdx.com.cn/products/data/data/g4day/) and [Shanghai margin details](https://www.sse.com.cn/market/othersdata/margin/detail/) | Manual and exploratory. Listings give no historical membership. Files include other assets and units need checking. Margin publication times are unknown, quantities depend on security type and details cannot replace totals |
| No key | [CSI](https://www.csindex.com.cn/) 300 and 500 price indices and [Tencent](https://stockapp.finance.qq.com/) closing breadth | Collect explicitly. CSI publication times and valuations remain unverified. Publish breadth only after checking every page, required fields and scope. The source lacks business dates. Only saved snapshots can be reviewed |
| No key | [Binance archives](https://github.com/binance/binance-public-data) cover spot, USDT perpetual trades and mark prices at 1h, 4h and 1d in QRS, plus actual funding events | Verify each archive window. The [Deribit](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency) current BTC inverse option chain supports a single point check only |
| Contact identity | US Securities and Exchange Commission (SEC) filings, financials and industry codes | Identify your application and check task-specific contact fields |
| Free or tiered registration | FRED macro series, Alpaca prices and current assets, Massive bars and security master | Obtain keys and check history, delay and coverage |
| Clients and brokers | Interactive Brokers (IBKR) history and statements, MetaTrader 5 (MT5) bundles and bridge | Identify which tasks need a terminal or broker account before installing software |

## 2. What you and your agent can do

Read versions with `qrs data status --json`, definitions with `qrs data feeds --contract FEED_ID` and adapters with `qrs source list`. For example, run `qrs data collect-csi --symbol 000300.SSE --symbol 000905.SSE --start 2026-12-01 --end-exclusive 2026-12-23`. Use `qrs data collect-breadth YYYY-MM-DD` after close. Use `qrs data collect-listing sse YYYY-MM-DD` or `szse` only for fresh captures today. Shenzhen requires the data extra. Check dates inside the files from `qrs data collect-tdx YYYY-MM-DD` and responses from `qrs data collect-margin YYYY-MM-DD`. Record same-day revisions with `--refresh-reason`. Keep originals and failed attempts. Reuse covered ranges. Opening the page triggers no collection. Follow local network rules.

Check suspension, retirement and local grants with `qrs data source-status FEED_ID`. For `LEGACY_SCOPE_REQUIRED` on older shared storage, [verify the right to use the exact version](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md#旧数据的使用范围迁移) before `qrs data grant-legacy FEED@REVISION --evidence 'basis for access'`. Add `--derive` only if the evidence permits new results. The original remains read-only. Other workspaces need their own grants.

Your agent can inspect published coverage, identify missing fields, prepare local imports, check revisions and build point-in-time universes. Specify a collection scope before filling gaps. Public sources still have terms, rate limits and regional restrictions.

Handle registration, subscriptions, permissions and terminal sign-in yourself. Verify Git exclusions before editing the workspace `.env`. Keep existing values. Never paste secrets into chat, the web interface or logs. The read-only page copies blank keys only. Process variables must reach the actual service. The web and collection processes may use different environments.

## 3. Registration Quick Reference

| Official entry | Where to configure and what to check |
| --- | --- |
| [SEC EDGAR](https://www.sec.gov/about/developer-resources) | Set the general `SEC_USER_AGENT` in `.env` to your app name and contact email. Official financial and industry queries also require `contact_email` in the request. The panel checks only the general identity |
| [FRED key](https://fred.stlouisfed.org/docs/api/api_key.html) | Register for a free `FRED_API_KEY` in `.env`. Use release and revision history for rate and price research. Current snapshots are for inspection |
| [Alpaca paper trading](https://docs.alpaca.markets/us/docs/paper-trading) · [Dashboard](https://app.alpaca.markets/) | An email address is enough for a Paper Only account. History needs both `ALPACA_API_KEY` and `ALPACA_API_SECRET` in `.env`. Verify [market data access](https://docs.alpaca.markets/docs/about-market-data-api) for single-exchange IEX minute bars or consolidated SIP daily and minute bars |
| Alpaca assets and live stream | Current US assets also need `ALPACA_API_ENDPOINT` set to the matching official `https://paper-api.alpaca.markets/v2` or `https://api.alpaca.markets/v2`. The stream reads its key pair from the process. Order submission requires separate deployment and authorization |
| [Massive keys](https://massive.com/dashboard/api-keys) · [Pricing](https://massive.com/pricing) | Set `MASSIVE_API_KEY` in `.env`. Check free or paid plan depth, delisted coverage and rate limits for resumable minute and hourly US bars and the point-in-time security master |
| [MT5 demo](https://www.metatrader5.com/en/terminal/help/startworking/acc_open) | The broker sets demo terms and instruments. Reconcile existing standard bundles without sign-in credentials. Run new tests and export from the terminal. Only the bridge service process needs `QRS_MT5_BRIDGE_TOKEN` (at least 24 characters). Keep trading passwords out of this setup |
| [IBKR client settings](https://ibkrcampus.com/campus/trading-lessons/installing-configuring-tws-for-the-api/) | US regular-session one-minute trade history uses a local paper session. Install the ibkr extra, sign in and verify the configured port. Paper/live defaults are 4002/4001 for IB Gateway and 7497/7496 for Trader Workstation (TWS) |
| [IBKR subscriptions](https://www.interactivebrokers.com/support/faq/content/market-data-subscriptions-needed-trading-27277437) · [Flex reports](https://www.interactivebrokers.com/docs/web-api/flex-web-service/introduction) | Set `QRS_IBKR_PAPER_HOST`, `QRS_IBKR_PAPER_PORT`, `QRS_IBKR_PAPER_CLIENT_ID` and `QRS_IBKR_PAPER_ACCOUNT` in the history process. The workspace `.env` alone has no effect. Check product-specific subscriptions and add-ons. Manage connection profiles, private Flex queries and live approval separately |

A request you can copy to your agent follows.

```text
Run qrs data doctor --json first. Check the missing fields, dependencies and coverage for my research. Keep values private, leave broker connections closed and send no messages. Only for network troubleshooting, use qrs data doctor --online --json to check covered paths.
```

## 4. Restricted LAN & Local Proxy Setup

1. Start offline with `qrs data doctor --json`. Review `access.checks` for missing fields. Process values take precedence. Verify authentication, subscriptions, clients and data versions separately.
2. Before adding a proxy, run `git ls-files -- .env configs/network/proxy.yaml` in the workspace. Expect no output. Verify that `git check-ignore .env configs/network/proxy.yaml` lists both paths. In older workspaces append any missing `/.env` or `/configs/network/proxy.yaml` rule to the local `.git/info/exclude`. Resolve tracked files and possible credential exposure before entering secrets. Keep `proxy.yaml.example` public and copy it only if the actual file is absent.
3. Enable the required profile in `configs/network/proxy.yaml`. Set `proxy_profile` for that provider under `providers` in `configs/data/transport-policy.yaml`. Check higher-priority `QRS_TRANSPORT_<PROVIDER>` overrides. Change only authorized routes and leave system proxies alone.
4. For network problems only, run `qrs data doctor --online --json`. It checks proxies separately and sends a HEAD request to the first allowed domain root for each enabled provider with a transport policy. A new workspace can return no probes even with keys. Codes and latency describe only that request. The page stores no probe history and reports connectivity as untested.

On a connection failure, check the provider, target host, effective transport mode and failure stage. A name resolution failure requires evidence from the resolver and can occur on the proxy leg. A timeout alone cannot establish that cause. Verify configuration, reachability and published market data separately for each provider. Check the published revision and coverage with `qrs data list`. Leave untested providers unverified.

## 5. Notifications (Separate from Market Data)

[Feishu bots](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot) can deliver premarket, session and closing summaries. Check the master switch in `configs/notifications/settings.yaml`. It defaults to off. When enabled, check `channels.yaml` and `routes.yaml` there. The default channel reads the required `FEISHU_BOT_WEBHOOK` and optional signing secret `FEISHU_BOT_SECRET` from `.env`. Follow custom channel references where applicable. Diagnostics send no messages.

## 6. Provider Deep-Dive Guides (Planned Expansions)

Future topics include MT5 demo and tick export, Alpaca paper accounts and feed selection, IBKR subscriptions and Flex reconciliation, and Massive monthly resumption and historical security masters.

This completes Volume I. Continue to Volume II for day-to-day strategy development and review: [Strategy Research](/docs/strategy-research).
