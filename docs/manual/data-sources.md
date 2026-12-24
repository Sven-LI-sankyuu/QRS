# 数据源与接入指南

先在数据页按标的、时间、频率、复权方式和可知时间查已有版本。覆盖足够时直接复用，缺口再按下表选源。**接入与就绪**只检查接入条件。数据是否入池、何时更新到哪一天、具体版本能否用于研究，分别查看版本、水位与审计结果。

以下官方说明核对于 2026-12-14。开户、免费额度、历史深度和行情费用取决于地区、账户和具体产品，使用前以供应商页面为准。

## 一、四层数据源全景

| 门槛 | 来源与用途 | 如何开始 |
| --- | --- | --- |
| 无需密钥 | 离线合成股票、基准、延迟披露样本和自有 CSV / Parquet | 先做离线自检。Excel 先转换，按标准源合同核对字段和可知时间 |
| 无需密钥 | [Yahoo Finance](https://finance.yahoo.com/) 美股复权日线与全球看盘基准、[东方财富](https://quote.eastmoney.com/) A 股核心看盘日线 | [Stooq](https://stooq.com/) 仅作显式美股和交易所交易基金展示备用。通过 [OpenBB](https://docs.openbb.co/) 获取双口径日线需安装 data 扩展并核对交易日历 |
| 无需密钥 | [上交所](https://www.sse.com.cn/assortment/stock/list/share/)与[深交所](https://www.szse.cn/market/product/stock/list/index.html)现行目录、[通达信](https://www.tdx.com.cn/products/data/data/g4day/)日期整包、[上交所两融明细](https://www.sse.com.cn/market/othersdata/margin/detail/) | 默认手动，均保持探索用途。目录无历史成员证据；整包含非股票且单位待核；两融历史公开时刻未知，数量单位依证券类型变化，明细不能代替汇总 |
| 无需密钥 | [中证指数](https://www.csindex.com.cn/) 沪深300、中证500价格指数；[腾讯财经](https://stockapp.finance.qq.com/) 盘后涨跌家数观察 | 均由明确需求手动准备。中证历史发布时间和估值定义未核验，保持探索用途。腾讯仅在完整分页、统计必需字段与范围校验通过后发布；上游无业务日期证据，不提供未保存的历史快照 |
| 无需密钥 | [Binance 归档](https://github.com/binance/binance-public-data) 提供现货、USDT 永续成交与标记价，平台登记 1 小时、4 小时、日线和实际资金结算事件 | 逐批核对归档覆盖。[Deribit 当前链](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency) 只供比特币反向期权单点核验，无法回放历史 K 线 |
| 联系标识 | 美国证券交易委员会（SEC）的申报、财务与行业数据 | 声明应用和联系邮箱，核对具体请求的必填项 |
| 免费或分级注册 | FRED 宏观序列、Alpaca 行情和资产目录、Massive 行情与证券主档 | 本人申请密钥，按所需历史、延迟与市场覆盖选套餐 |
| 客户端与券商 | 盈透证券（IBKR）历史成交与对账、MetaTrader 5（MT5）回测包或桥接 | 先区分文件导入、模拟客户端和账户服务，再决定是否安装和登录 |

## 二、哪些交给 Agent，哪些需要你来操作

先运行 `qrs data status --json` 查本地版本，`qrs data feeds --contract FEED_ID` 核对合同，`qrs source list` 查适配能力。按需指数准备示例：`qrs data collect-csi --symbol 000300.SSE --symbol 000905.SSE --start 2026-12-01 --end-exclusive 2026-12-23`。盘后观察使用 `qrs data collect-breadth YYYY-MM-DD`。现行目录使用 `qrs data collect-listing sse YYYY-MM-DD` 或 `szse`，只允许当日新取；深交所需要安装 data 扩展。日期整包使用 `qrs data collect-tdx YYYY-MM-DD`，上交所报告使用 `qrs data collect-margin YYYY-MM-DD`，响应或包内日期须与目标相符。同日已发报告有修订时，用 `--refresh-reason` 明确记录复查原因，原版与失败证据保留。相同已覆盖范围复用原版，打开网页不会触发这些命令；本机下载按本机网络管理规则执行。

准备前用 `qrs data source-status FEED_ID` 核对暂停、退场和本地许可。若旧版位于工作区之外的共享存储且缺少归属，系统报告 `LEGACY_SCOPE_REQUIRED`；Agent 按[旧数据的使用范围迁移](../design/DataFeed.md#旧数据的使用范围迁移)核实精确版本的原使用权，再用 `qrs data grant-legacy FEED@REVISION --evidence '归属与使用依据'` 接续读取，证据也允许计算新结果时加 `--derive`。原版本保持只读，其他工作区不会自动获得许可。

Agent 可以核对已发布版本、检查本机缺项、准备导入文件，在明确采集范围后执行补数、核对历史修订并构建时点标的池。免密钥来源仍需遵守供应商条款、限速和地区限制。

本人完成注册、授权、付费选择和终端登录。在工作区根目录核对 Git 忽略规则后，只将所需的文件变量填入本地 `.env`，保留已有值。不要把秘密发到聊天、网页或日志。网页只读，复制按钮仅复制空键。进程变量由实际运行服务的环境提供，网页进程和采集进程可能不同。

## 三、需要注册的主要数据源速查

| 官方入口 | 接入位置与下一步 |
| --- | --- |
| [SEC EDGAR](https://www.sec.gov/about/developer-resources) | 通用请求标识使用 `.env` 中的 `SEC_USER_AGENT`，填写应用名与可联系的邮箱。官方财务和行业任务还要求请求中的 `contact_email`，体检只核对通用标识 |
| [FRED 申请密钥](https://fred.stlouisfed.org/docs/api/api_key.html) | 免费注册，在 `.env` 填 `FRED_API_KEY`。利率、物价等研究用发布与修订历史，当前快照只供查验 |
| [Alpaca 模拟账户](https://docs.alpaca.markets/us/docs/paper-trading) · [控制台](https://app.alpaca.markets/) | 仅模拟账户可用邮箱注册。历史行情在 `.env` 成对填写 `ALPACA_API_KEY` 和 `ALPACA_API_SECRET`。核对 [行情套餐](https://docs.alpaca.markets/docs/about-market-data-api)，IEX 单交易所分钟数据与 SIP 综合行情的日线、分钟线覆盖不同 |
| Alpaca 资产目录与实时流 | 当前美股目录另需 `ALPACA_API_ENDPOINT`，使用对应官方端点 `https://paper-api.alpaca.markets/v2` 或 `https://api.alpaca.markets/v2`。实时流从进程读取密钥对。下单另需独立部署与授权 |
| [Massive 密钥](https://massive.com/dashboard/api-keys) · [套餐](https://massive.com/pricing) | 在 `.env` 填 `MASSIVE_API_KEY`。美股分钟、小时和历史时点证券主档按免费或付费档核对历史深度、退市覆盖与限速，可按块续传 |
| [MT5 模拟开户](https://www.metatrader5.com/en/terminal/help/startworking/acc_open) | 经纪商决定模拟开户及品种。已有标准回测包可直接验账，无需登录凭据。新测试在终端运行并导出。仅桥接服务在其进程中读取 `QRS_MT5_BRIDGE_TOKEN`（至少 24 字符），勿保存交易密码 |
| [IBKR 客户端设置](https://ibkrcampus.com/campus/trading-lessons/installing-configuring-tws-for-the-api/) | 美股常规时段 1 分钟成交历史使用本机模拟会话。安装 ibkr 扩展，登录客户端并核对接口端口。默认模拟／实盘端口为 IB Gateway 的 4002／4001 和交易工作站（TWS）的 7497／7496，以实际设置为准 |
| [IBKR 行情订阅](https://www.interactivebrokers.com/support/faq/content/market-data-subscriptions-needed-trading-27277437) · [Flex 报表](https://www.interactivebrokers.com/docs/web-api/flex-web-service/introduction) | 历史采集进程需设置 `QRS_IBKR_PAPER_HOST`、`QRS_IBKR_PAPER_PORT`、`QRS_IBKR_PAPER_CLIENT_ID`、`QRS_IBKR_PAPER_ACCOUNT`。只写工作区 `.env` 不会生效。按产品核对订阅和附加包，连接档案、Flex 私有查询和实盘授权分开管理 |

可以直接向 Agent 提问。

```text
先运行 qrs data doctor --json，按研究目标说明缺少的配置、依赖和数据覆盖。不要显示值、连接券商或发送通知。仅在需要排查网络时，再用 qrs data doctor --online --json 检查已覆盖的路径。
```

## 四、受限局域网与本地代理配置

1. 先离线运行 `qrs data doctor --json`。查看 `access.checks` 的字段状态和缺项，进程环境优先。字段齐全仍须另验认证、订阅、客户端和数据版本。
2. 需要代理时，在工作区运行 `git ls-files -- .env configs/network/proxy.yaml`，应无输出，再用 `git check-ignore .env configs/network/proxy.yaml` 确认两项都被忽略。旧工作区可在本地 `.git/info/exclude` 追加缺失的 `/.env` 或 `/configs/network/proxy.yaml`。已跟踪时先停止填入，处理跟踪和可能泄露的凭据。保留公开的 `proxy.yaml.example`，仅在实际文件不存在时复制。
3. 在 `configs/network/proxy.yaml` 中启用所需代理档案，在 `configs/data/transport-policy.yaml` 的 `providers` 下为指定来源设置 `proxy_profile`。核对优先级更高的 `QRS_TRANSPORT_<PROVIDER>`，只调整获得授权的来源，保持系统代理不变。
4. 仅排查网络时运行 `qrs data doctor --online --json`。它另查代理，只对已启用且有传输策略的来源向首个允许域名根路径发 HEAD 请求。新工作区即使有密钥也可返回空列表。状态码和耗时仅说明该次请求。网页不保存探测历史，连通性显示未检测。

连接失败时查看错误中的来源、目标域名、实际传输模式与失败阶段。只有解析器提供了失败证据时才会标记域名解析失败。使用代理时，解析失败可能发生在代理这一段。一次超时不能证明域名解析失败。配置齐全、域名可达和目标行情已入池要分别核验。用 `qrs data list` 检查发布版本及覆盖范围，逐个来源记录结果，未采集的来源保持未验证。

## 五、消息通知配置（独立于行情数据源）

[飞书机器人](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)可用于盘前、盘中及收盘提醒。先看 `configs/notifications/settings.yaml` 的总开关，默认关闭。启用时核对同目录的 `channels.yaml` 和 `routes.yaml`，默认渠道在 `.env` 读取必填 `FEISHU_BOT_WEBHOOK` 与可选签名 `FEISHU_BOT_SECRET`。自定义渠道以变量引用为准。体检不投递消息。

## 六、各券商与专业源分步专题（持续扩展）

后续按需补充 MT5 模拟与逐笔导出、Alpaca 模拟账户与行情选择、IBKR 订阅与 Flex 对账、Massive 按月续传与历史证券主档。

卷一到这里结束。下一章进入卷二，了解如何在日常研究中推进策略开发与复盘：[策略研究](/docs/strategy-research)。
