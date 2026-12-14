# 标准数据源（DataFeed）与同源校验合并设计

日期：2026-12-03。本文档定义 QRS（Quant Research System，量化研究系统）的数据资产分层模型、同源校验合并更新（Validate & Merge）机制与 `/data` 数据源控制台规范，收敛既有 97 个按日期、策略名、标的数切碎的历史数据集键，同时保留精确旧身份的可复现读取。此次真机基线为 146 个旧版本、728 个实验和 1,468 个执行记录；数量按不同对象分别核对。

## 一、三层数据资产模型

系统严格区分三个概念层，杜绝把“外部数据源”、“一次性下载碎片”和“策略派生中间包”混为一谈：

```mermaid
flowchart LR
    P["外部供应商 Provider<br/>Yahoo / Alpaca / Massive / SEC / FRED / IBKR / Deribit"] -->|"新日期追加 / 新标的补齐"| VM["四道门禁 Validate & Merge<br/>口径校验 · 历史重叠防篡改 · 日历可用性 · 原子发版"]
    VM -->|"复用未变时间分区，生成新不可变 revision"| DF["层 1：标准数据源 DataFeed<br/>(供应商 × 主题 × 频率 × 口径)<br/>当前集中登记 16 个数据源"]
    DF -->|"实验按 feed_id + revision + symbols 冻结读取"| EX["Experiment / Factor / Deployment"]
    DF -->|"按需物化并记录父血缘"| DR["层 2：派生输入 DerivedInput<br/>策略跨频特征包 / 点时标的池"]
    LG["层 3：历史兼容快照 Legacy Slices<br/>(既有 97 个碎片只读归档，零改写)"] -.->|"只读兼容"| EX
```

### 1. 标准数据源（`DataFeed`，数据页的一等对象）

- **唯一身份定义**：`feed_id = <provider>.<topic>.<frequency>[.<adjustment>]`（例如 `yahoo.us_equity.1d.adj`、`alpaca.us_equity.1d.raw`、`alpaca.us_equity.1m.raw`、`massive.us_security_master.1d`、`sec.us_industry_sic`、`fred.us_macro`）。
- **命名红线**：严禁在 `feed_id` 中包含策略名（如 `martin`、`leader`）、日期片段（如 `20261202`、`october-tail`、`warmup`）、标的数（如 `top50`、`mag7`）或验收字样（如 `acceptance`、`pilot`）。
- **核心清单映射**：既有 97 个旧数据集键归类到清晰的标准 `DataFeed`，Alpaca 的行情范围与复权口径分别登记，当前共 16 项：

SIP（Securities Information Processor，证券信息处理系统）在此表示美国全市场合并行情，IEX（Investors Exchange，投资者交易所）表示单一交易所行情，两者成交量覆盖不同。

| `feed_id` | 中文名称（供应商 × 主题） | 内容域与频率 | 更新模式 | 对应现存历史碎片规模 |
|---|---|---|---|---|
| `yahoo.us_equity.1d.adj` | Yahoo · 美股日线（复权） | 美股与 ETF 日线（`1d`） | 手工增量 / 定时 | 涵盖原 `openbb_yfinance` 6 个 + `yahoo_finance` 1 个 |
| `market_watch.cn.1d` | Yahoo · A 股核心日线历史口径 | A 股指数日线（`1d`） | 历史只读 / 显式切回 | `cn-market-watch-1d` 的 Yahoo 原件 |
| `eastmoney.cn_core.1d` | 东方财富 · A 股看盘核心日线 | A 股指数与基金代理（`1d`） | 默认定时维护 | 同一看盘目录中来源明确为东方财富的完整新版本 |
| `market_watch.us.1d` | 看盘与基准 · 美股核心日线 | 美股指数日线（`1d`） | 定时维护 | `us-market-watch-1d` |
| `market_watch.commodities.1d` | 看盘与基准 · 大宗商品日线 | 大宗商品期货代理（`1d`） | 定时维护 | `commodity-market-watch-1d`（修正原“股票行情”误标） |
| `benchmark.global_core.1d` | 看盘与基准 · 全球核心基准 | 跨市场核心基准（`1d`） | 定时维护 | `core-global-benchmarks-1d-5y` |
| `alpaca.us_equity.1d.raw` | Alpaca · 美股日线（原始） | 美股日线（`1d`，`raw`） | 交易日盘前定时增量 | 原 `alpaca` 日线 raw 碎片归并 |
| `alpaca.us_equity.1d.split` | Alpaca · 美股日线（拆股调整） | 美股日线（`1d`，`split`） | 手工增量 | 原 `alpaca` 日线 split 碎片归并 |
| `alpaca.us_equity.1m.raw` | Alpaca · 美股分钟线（全市场原始） | SIP 全市场分钟线（`1m`，`raw`） | 手工增量 | 同口径原始分钟碎片 |
| `alpaca.us_equity.1m.split` | Alpaca · 美股分钟线（全市场拆股调整） | SIP 全市场分钟线（`1m`，`split`） | 手工增量 | 同口径拆股调整分钟碎片 |
| `alpaca.us_equity.1m.raw_iex` | Alpaca · 美股分钟线（IEX 原始） | IEX 原始分钟线（`1m`，`raw`） | 手工增量 | 原 IEX 运行预热碎片 |
| `massive.us_security_master.1d` | Massive · 美股证券主档 | 每日证券身份快照（`1d`） | 既有生产者 / 手工增量 | 原 **25 个** `martin-company-master-YYYYMMDD` 归入稳定目录；新请求使用同一数据集键 |
| `sec.us_industry_sic` | SEC · 美股行业分类（SIC） | 标准行业分类（SIC）历史披露 | 手工增量 | 原 3 个策略专属 SIC 碎片合并为 1 个 |
| `sec.us_financial_facts` | SEC · 美股财务事实 | 申报财务事实与文档 | 手工增量 | `sec-financial-p0-acceptance` 等 |
| `fred.us_macro` | FRED · 美国宏观序列 | 宏观经济序列 | 手工增量 | 原 3 个 FRED 碎片合并为 1 个 |
| `ibkr.market_bars.1m` | IBKR · 券商分钟行情 | 美股与期货分钟线（`1m`） | 手工增量 | 原 `ibkr` 分钟样本 |
| `deribit.btc_options.snapshot` | Deribit · BTC 期权链快照 | 期权链快照 | 手工增量 | `btc-inverse-option-current-chain` |

标准源调度使用通用 `symbols_from_feed` 引用已审计主档，并冻结目标日、标的范围和过滤条件；当前原始日线从同日美国证券主档选择有效公司证券，核心调度不调用策略专属脚本。 原始日线以 `asof="-"` 保留历史当天代码，从父版本截止日追加新日期；日线同区间最多 50 只合并请求，各证券块保留完整批次原文和实际请求范围，转换时独立检查证券身份。缺口保留由调度配置显式声明并进入标准源版本，空响应仍保留原件，消费方继续排除窗口不完整证券。用户策略的派生构建器位于工作区策略包或 `extensions/`，跨频表合同通过 `qrs.mixed_data_contracts` 插件加载，核心 `data/` 保留通用读取、审计和调度设施。

四项看盘及基准直接使用上述标准源分区，停止向独立 `benchmark_library` 发布第二份版本和审计。`data/pipelines/display_feeds.py` 审阅完整价格历史、目标日、删行和目录成员后发布；父版本已经变化时拒绝推广旧审阅结果。研究训练源的历史冲突门禁保持严格，最新收盘缺失或无效不触发数据填补。

展示维护沿用基准目录中的 `freshness_lag_sessions`：它只允许末尾连续缺少已声明数量的交易日，内部断档和已发布历史删行仍拒绝，缺省为零。优先请求完整目标范围；Yahoo 同日收盘补查明确暂缺、且失败日位于允许尾段时，保存原始失败证据，再独立请求截至必须完整日期的全部日线，沿用原价格与日历校验。非法价格、字段不一致和未知异常不进入此流程。审阅记录分别保存目标日期、实际截止日、必须完整日期、允许延迟和实际缺少的尾部日期；延期记录与原始证据关联，不生成缺失日期的价格。例如目标为 2026-12-07 时，沪深 300 代理既有的一交易日延迟允许其实际截止 12 月 4 日，其他未声明延迟的基准仍须完整覆盖各自目标交易日。

Yahoo 全空日线沿用同源小时线汇总，并保存完整请求、响应及采用的时间戳。来源明确标记为加密资产时，日界线为 UTC，必须逐小时完整覆盖 00:00 至 23:00，证券身份、时区、小时价格和无分红拆股的复权口径均须通过检查；日收盘取 23:00 小时的结束价格。缺小时、重复或乱序、非法价格均拒绝发布。汇总方法写入审阅记录，其他市场继续保留既有常规交易时段口径。

策略复盘逐标的核对实验冻结或部署实际消费的 `feed_id@revision`，从标准池读取同源开高低收和成交量（OHLCV），不将原生分钟行情复制到 Run。一个组合可以引用多份行情。所选标的必须在当前运行的可查范围内并能唯一定位来源，禁止借用其他标的、基准或最新版本补齐。查询支持固定分钟、小时和日周期的整数倍向上聚合，按市场日历的真实会话锚定，保留午休、夜盘交易日、夏令时与连续市场 UTC 边界。缺失的原生柱导致该聚合桶保持空白。请求必须指定有效的带时区半开窗口；单页最多 2000 根，单次原生输入最多一百万条，超限明确要求缩小窗口。可引用的频率不自动授予某策略相应执行能力，策略登记和引擎兼容检查继续独立生效。

### 2. 派生输入与标的池（`DerivedInput`）

策略专属的跨频特征输入包（如 `martin-momentum-input-*`、`leader-pullback-input-*`）与点时标的池（Universe）明确归类为派生资产，显式记录父级 `feed_id + revision` 血缘，在 `/data` 页面与外部标准数据源分栏展示。

### 3. 历史兼容快照（`Legacy Slices`）

既有 97 个旧数据集键与 146 个历史版本保持磁盘零改写，继续支撑既有历史实验按原身份只读复现；在 `/data` 中退居次级归档视图，不再占据首页首屏。历史基线按精确来源版本映射，覆盖与资格来自该版原审计；目录归类不代表已合并全部碎片，也不会把来源完整性通过扩大为正式执行行情资格。

### SEC 行业季度与月度档案

行业数据继续归属 `sec.us_industry_sic`，供应商快照使用稳定数据集键 `us-industry-sic`，研究输入冻结其精确版本。`SecIndustryQuery.monthly_from` 为可选日期：缺省使用原季度计划，序列化时省略该空字段，保持旧请求摘要及全部历史快照的读取身份。

明确填写 `monthly_from` 时，该日须为请求范围内的季度首日，终点须为之后完整月份的次月一日。此前仍取完整季度档案，从该日起逐月取官方附注档案；例如 `monthly_from=2026-10-01`、`end_exclusive=2026-12-01` 生成前三季度加十月、十一月，不请求尚未发布的第四季度整包。月份与起止日期事前冻结，缺少归档直接失败。

| 来源 | 官方归档标识与目录 | 完整申报成员 |
|---|---|---|
| 季度财务数据 | `financial-statement-data-sets/2026q3.zip` | `sub.txt` |
| 月度财务附注数据 | `financial-statement-notes-data-sets/2026_10_notes.zip` | `sub.tsv` |

原文记录完整 SUB（Submission，申报信息表）字节、成员 CRC（Cyclic Redundancy Check，循环冗余校验）、成员及归档 SHA-256、归档大小、成员目录和官方地址。已下载的月度 ZIP 可从 `sec/raw_monthly_notes/` 复用，但必须有匹配官方地址、实际大小、内容摘要及获取时间的下载记录；缓存损坏或记录缺失直接失败。归档其他财务表不进入行业事实表；可知时刻保持“申报日后纽约零点”假设，原始受理时间独立保留，尚未逐条验证真实传播时刻。

季度和月度输出使用同一既有列集合。`quarter` 表示该归档期间所属的日历季度；月度来源的确切月份由官方 `source_url` 和冻结分块身份保存，实际覆盖以请求及分块起止日期为准。月度来源标记 `2026q4` 不声明已取得第四季度整包或十二月记录，统一源继续严格检查字段集合、历史重叠及可知时间。

`--reuse-downloads DATASET@REVISION` 允许旧行业范围作为新范围的完整前段：起点、分类和可知时间规则相同，旧终点不超过新终点，逐块归档标识及边界完全匹配，旧版本必须已审计。原始响应通过硬链接复用，新版本按当前冻结代码重解析；新增月份独立获取及审计。历史文件和旧质量报告不改写，字段或历史事实冲突保留失败记录。

行业读取按决策时刻选择当时已知的最新申报。新分类在申报次日前不可见；最新申报代码缺失、同日冲突和过旧状态继续显式处理，无既知申报返回明确的 `no_filing_as_of`。行业来源专用审计、标准源合并和策略派生输入审计分别保存资格，当前股票范围及发行人历史可知性限制继续传入研究结果。

工作区可通过 `qrs data register-feed 定义.json` 登记自有来源。日线采集按来源、口径、交易日与标的核对已审计分区；一次只为缺口或显式修订访问上游，分块发布后写入请求回执。相同来源使用同一把文件锁，后续申请在锁内重新检查。研究只读精确版本，动态标的池以成员有效期核对可用观察。

## 二、同源校验合并更新机制（Validate & Merge）

看盘换供应商时，完整新来源进入独立 `DataFeed`，旧供应商合同、精确版本与物理文件继续保留。A 股默认来源为东方财富，显式切回 Yahoo 时仍关联 `market_watch.cn.1d`；两个来源的历史价格不拼接。东方财富按其实际提供的八列行情审计，明确不提供公司行动字段，禁止填造分红或拆股数值。

`schedule_timezone` 只控制定时窗口，缺省沿用行情 `timezone`，与 `schedule` 一起排除在数据合同摘要之外。全球核心基准沿用已有 UTC 行情合同，在纽约次日 00:20 执行；调整更新时刻不会使旧数据版本失效。

Yahoo 日线默认使用工作区已授权的域名受限代理会话，优先级为显式单次授权、既有 Yahoo 默认授权、无授权直连；直连包装器清除环境代理后，Yahoo 默认授权仍在该下载会话内生效。授权到期或额度耗尽直接失败，重定向继续检查域名。四条看盘及基准定时管线沿用既有专属授权，不修改全局代理及 JP-Fixed 节点，其他供应商继续按各自下载规则处理。

每次针对同一 `DataFeed` 抓取新日期、补录缺失日期或扩展新标的，统一执行不可变分区合并流程：

1. **门禁 1：契约与口径一致**：校验 `provider`、`data_kind`、`frequency`、`currency`、`price_adjustment`、`time_basis` 及适用的 `market_data_feed` 与目标 `DataFeed` 定义一致；不同复权口径（如 `raw` 与 `split`）及 SIP 全市场与 IEX 单一交易所禁止混并。
2. **门禁 2：历史重叠一致性防篡改**：
   - 将新批次按主键 `(symbol, timestamp)` 与当前最新版本比对；
   - 新增键直接纳入合并集；浮点列只容许序列化末位误差（`rtol=1e-10, atol=1e-12`），整数与其他类型保持精确相等；双边空值相同、单边空值不同，等价重叠键自动幂等去重；
   - **历史冲突硬拦截**：若已冻结历史区间出现上游数值变更（如 OHLC 开高低收修订或拆股回改），合并器立即中止并返回 `HISTORICAL_REVISION_CONFLICT` 结构化差异报告（列出受影响标的、日期与新旧值对比），严禁静默覆盖历史；仅在操作员显式传入 `--accept-historical-revision`（或配置明确的全量重采策略）时才发布带变更审计记录的新版本。
3. **门禁 3：日历覆盖与防未来时间校验**：核对交易日历连续性、必填列空值、完整 Bar 终点及真实 `available_at`，产出标准 `audit_state`（`passed | failed`）与 `eligibility`（`research | exploration | none`）。同键重采保持首次可用时刻；历史补录允许更晚取得，不能要求按观察日期排序后的获取时间单调。日线默认按每个证券自身覆盖及跨分区边界核对缺日；探索级股票日线可显式指定 `preserve_daily_gaps`，完整保存缺失证券及日期，质量报告分别声明 `coverage_state` 与缺日数量，不能直接取得研究资格。该声明进入不可变版本身份，原始价格与历史冲突检查保持完整；补齐缺日另发版本。消费策略须按实际窗口逐证券核验，禁止压缩缺失交易日、填价或把未知缺数解释为停牌。分钟线保留无合格成交的空缺，逐条核对会话与分钟对齐。全球核心比较基准沿用 Principle 的复权收盘合同，登记为 `benchmark_series`；原始开高低收保留并参加历史冲突检查，正式股票执行资格独立核验。
4. **门禁 4：时间分区复用与原子发版**：
   - 物理存储采用时间分区 Parquet（列式存储格式，如日线按年分区、分钟线按月分区）；
   - 每次合并仅重写发生变动的分区文件并计算 SHA-256（安全散列算法 256 位），未变分区通过 `manifest.json` 引用 `data_feeds/<feed_id>/objects/<sha256>.parquet` 直接复用，原子提交新不可变 `revision`；
   - 实验只需记录 `feed_id + revision + symbols + [start, end_exclusive)` 即可永久 100% 复现，且不再为每次实验子集复制整份数据。

### 当前版本与历史目录

单次登记只核对本版原件、审计与索引投影。标准源合并返回确切版本，依赖以该版本的审计及目标覆盖为准。索引已提交且合并中断时，可按完全相同的请求复用已审计来源。维护运行在原有记录中保留计划、等待、启动、进度和核验时间。线程累计耗时与实际经过时间分别统计。

`qrs data catalog-check` 只读扫描全部原始清单，输出逐项异常和已复核的归档身份。指定 `--full` 时同时重算归档和原件的全部文件摘要。归档根为存储区 `archives/dataset-versions`。每个版本以清单摘要建目录，用 `archive-receipt.json` 固定三元身份、退场类型和各文件摘要，`reviewed.json` 的 `versions` 逐项绑定凭证摘要和两份文件身份。仅已核实的具体版本退出活跃目录，原引用和原件继续保留。核验失败时不得覆盖重建索引。

## 三、`/data` 数据源控制台设计

`/data` 页面严格围绕“我接入了哪些数据源、状态怎么样、更新到哪一天、失败原因是什么”组织，遵守 `$qrs-development` 零次生附注与表格规范：

1. **首屏主视图：数据源总表（`DataFeed` 目录，当前 16 行，零日期碎片噪音）**：
   - 顶部简洁筛选归表（`供应商`、`内容域`、`更新模式`、`当前状态`）；
   - 列集合：`数据源（供应商 × 主题）` | `内容与频率` | `更新模式（定时 / 手工）` | `运行状态（最新 / 滞后 / 更新失败 / 静止）` | `覆盖区间（起始 → 截至）` | `标的数量` | `最近更新与人话原因` | `审计状态`。
   - 点击任一数据源打开侧边抽屉（或详情视图），内含四个清晰块：① 口径与数据合同概要；② 最近合并/维护运行记录（`DataRun`，含真实错误码与下次重试时间）；③ 不可变版本历史（`revisions`，展示每次合并新增行数、新增标的与变更摘要）；④ 标的检索与有界样本预览。
2. **下方次级切换或折叠区**：
   - `派生输入与标的池`（`DerivedInput` 与 Universe 版本）；
   - `历史兼容快照`（97 个旧数据集键只读归档，保留搜索与抽屉审计能力）；
   - `数据源接入能力`（已注册供应商能力清单）。

实现以 `data/assets/feeds.py` 的集中合同为准，看盘与基准沿用表中的逻辑别名，定义内显式冻结当前 Yahoo 供应商；更换供应商须登记相应标准源合同，不在原合同中混拼。`qrs data import-feeds` 从已发布的分区清单恢复索引，`qrs data merge` 接受精确来源三元组或 Parquet 与完整合同。新 Yahoo、Alpaca 和证券主档通过发布端进入合并；Massive 日常请求固定 `us-security-master-1d`，恢复任务按请求摘要区分。实验可直接填写 `feed_id`；旧快照通过显式合并并重新验账后取得新版本，分区的正式日线读取先开放 Yahoo 美股，其他类型保持各自专用读取合同。

## 四、部署实时数据（热/温/冷）边界与零重复存储红线

部署当前时点的日线预热使用 `data/instruments/warmup.py`，按精确标准源版本、证券范围与 `as_of` 读取共享分区。它要求审计通过、真实 `available_at` 已到且交易日已收盘，逐只检查从实际首个观察日至目标收盘日的完整交易日。只有明确以 `preserve_daily_gaps` 发布的探索原件可按本次实际范围重新核对；选中证券内部缺日、缺目标收盘或存在其他未知资格问题均失败。源的 `eligibility` 保持原值，此读取不授予研究资格，不提供历史成分假设。派生特征记录原资格、准确父摘要及逐证券覆盖，原始行情不另存副本。

实测当前磁盘占用为 `data_sources` 130 GB、`data_jobs` 12 GB、`broker_trading` 1.2 GB，膨胀主因是同源外部数据被按日期和策略反复全量复制。系统确立以下三条硬边界，确保同一份数据只保存一份物理副本：

1. **温数据（盘前与准实时外部参考数据）收编 `DataFeed`**：每日证券主档、日线增补、拆股复权核验与新闻属于外部数据源的准实时增量更新，由 `DataScheduler` 在盘前窗口统一更新对应 `DataFeed` 并发布不可变 `revision`。各 `Deployment` 盘前仅核验目标 `revision` 已审计且无历史修订冲突后只读引用，严禁再往 `data_jobs/` 各自抓取并重复落盘。
2. **热数据（盘中实时行情与交易状态）本地单写者隔离**：盘中秒级与分钟级实时流、策略决策、订单及券商成交继续写入各部署运行的独立 `events.sqlite3`（SQLite WAL 预写式日志 + `zlib` 压缩 + 哈希链），保证实盘执行低延迟且不受后台任务锁影响。未来多部署并发触碰券商实时订阅上限时，再按需在 `qrs ops` 下增加薄层 `MarketDataRelay`（行情中继）统一订阅并本地分发；盘后可按需将高质量实时分钟行情校验合并回 `ibkr.market_bars.1m` 等 `DataFeed` 反哺研究。
3. **物理分区复用与冷归档**：同一 `DataFeed` 增量合并时仅重写变动时间分区，未变历史分区通过 SHA-256 清单直接共享（零重复拷贝）；研究实验与部署配置一律按 `feed_id + revision + symbols` 引用读取，严禁为子集实验复制原始行情表；既有 130 GB `data_sources` 与 12 GB `data_jobs` 历史文件保持只读，对已结清旧运行与过期目录制定只读冷归档治理策略。

## 声明式传输、依赖与展示隔离

2026-12-09 起，所有 HTTP 数据适配器共用 `data/transport/transport_policy.py`。策略优先级为 `QRS_TRANSPORT_<PROVIDER>` JSON、`QRS_TRANSPORT_CONFIG` 指向的 YAML（默认 `configs/data/transport-policy.yaml`）、供应商默认值。可声明直连、环境代理或显式代理、域名白名单、连接与读取超时、重试次数、退避及每分钟请求额度；直连会话关闭环境代理继承，不改变主进程代理。每一跳重定向与重试分别检查白名单并消耗共享令牌桶，桶容量为一，SEC 默认每秒八次且必须提供带联系邮箱的 User-Agent；既有 SEC 请求的显式联系邮箱可构造该请求身份。

命名代理由可选 `configs/network/proxy.yaml` 登记，`QRS_PROXY_CONFIG` 可覆盖位置；缺省文件代表关闭，显式指定的缺失文件直接失败。配置包含 `enabled` 与 `profiles`，每个档案声明 `mode=external|managed` 和秘密类型的 `proxy_url`；支持 HTTP、HTTPS 和 SOCKS5h。`external` 登记用户管理的入口；`managed` 另需用户自备的 `binary_path` 与 `config_path`，由 ops 生成唯一 `proxy_mihomo`。控制器地址与密钥可登记，诊断不访问控制器。

供应商通过 `proxy_profile: <档案名>` 引用；未另写模式时选择 `mode=proxy_profile`，与 `explicit_proxy` 及 `proxy_url` 互斥。档案仅绑定本次供应商会话，不改进程代理环境。`qrs network status --json` 探测代理端口；数据体检默认只读配置，`--online` 才探测端口与供应商。两者仅输出档案名、模式、本机主机端口、连通状态和适用供应商；远端主机统一显示 `remote`，密码、控制器密钥、完整 URL 和订阅信息均不输出。配置错误仅报告异常类型，实际请求继续明确失败。

GET 和 HEAD 的一次逻辑请求共用一个实际发送预算，重定向也计入。适配器可收紧上限，禁止叠加第二轮重试。连接中断、超时、限流与临时服务错误由传输层限速退避。调度器单独决定下轮时间。运行证据按来源、目标范围记录实际尝试、失败阶段、状态码和耗时，逐次传输记录省略请求参数。

看盘维护按流水线、来源、数据集与目标日保留未解决失败。恢复须核验审计通过的版本、清单与分区身份、目录全部标的、必要字段和共同日期。较新交易日发布不能替代旧日核验，其他来源成功不能解除原来源失败。沿用完整历史重叠核对。价格矛盾一律拒绝，质量报告保留总数、日期、最大偏差和样本。手工采集另存标的与范围，保留原始运行和来源证据。

券商下单与撤单写请求最多发送一次。HTTP 超时不能证明订单未到达，未知写入结果交由账户停单和人工对账处理。

普通调度任务直接使用当前 Python 解释器，仅显式设置 `QRS_DOWNLOAD_LAUNCHER` 时增加外部启动包装器。Codex 下载操作仍遵守工作区既有直连包装器约定。Yahoo 已获授权的代理会话继续核验域名、期限和累计字节额度，其他供应商不继承 Yahoo 的授权。诊断只显示传输模式和凭据是否配置，禁止输出代理密码或 API 密钥。

`AlpacaHttp` 可由调用方显式注入 `AuthorizedDownloadSession`，按该供应商白名单和独立下载授权共同限制域名、期限与累计字节；来源凭据仍只进入请求头，关闭客户端同时释放该会话。缺省构造继续采用供应商声明的传输策略，显式授权只作用于本次下载，调用方保存请求分页和授权计量凭证。

`DataFeedDefinition.depends_on` 声明调度上游，排除在 `contract()` 摘要之外，既有数据身份不变。启动时验证有向无环图；上游审计版本尚未覆盖同一目标时，下游记为 `waiting_dependency`，不产生失败运行。下一轮心跳在上游发布后自动放行。等待状态与截止时刻持久化于 `data_dependency_waits`，默认两小时后形成一次真实失败与统一告警；重启不清零期限。原始 Alpaca 日线依赖同日 Massive 证券主档。

发布边界统一日期为 `YYYY-MM-DD` 字符串、时间为 UTC 纳秒、价格与成交量为 float64。无时区时刻和带时分秒的日期明确失败。研究源仍执行单供应商、完整合同、历史冲突拦截和不可变原子版本。

展示源逐标的抓取和审阅：仅暂缺上游数据且处于目录 `freshness_lag_sessions` 预算内时，可以保留该标的上一已审计历史，让其他标的发布新日期。无关开高低字段不参与 `adjusted_close_only` 的价格几何校验，实际消费的 close 和 adjclose 均须有限且大于零。超预算、非法消费价格、内部缺日、删掉已发布事实或未知异常仍阻断。`manifest.symbol_freshness` 为每个标的记录目标日、实际日、延迟交易日数、current/deferred 状态和实际供应商，记录本身的 `provider_used` 同时保留；历史展示修订仍经完整差异审阅。

Yahoo 连续期货保留原始响应和时间戳，只在当日已公布结算边界之后的下一会话心跳，或明确的唯一结算行与未结算行组合中归一化。移除记录和判据进入 `normalization_notes`；两个已收盘冲突行或证据不足继续报错。`fallback_providers: [stooq]` 仅可在展示目录逐标的显式声明，当前默认不启用未经实测的备用路线。切换使用完整序列替换，要求保留已发布历史主键并记录供应商边界；不拼接两家供应商的历史。Stooq 原生收盘口径和响应原文独立留档，研究源禁止备用切换。

## 历史成员与统一时点读取

`data/universe/pit.py` 扩展现有 Universe 工件，新增 `membership_mode=point_in_time_intervals`，保留当前快照模式的原读取路径。区间表字段为 symbol、entity_id、effective_from（含）、effective_to（不含，可空）、status、delisted_at、delisting_return 和 source_revision；同一证券区间不可重叠。退市证券在有效期内仍是成员，到退市日起移出；暂停区间不进入可交易掩码。未知退市收益保留空值，缺失快照不推定退市。

`universe-pit-1.1` 增加可选 `available_at` 列。提供该列时，每条记录均须非空，完整时间戳必须含时区，日期按 UTC 零时解释；发布后统一保存为 UTC 纳秒，纳秒精度参与内容版本摘要。清单声明 `availability_mode=recorded`，并将 `revision_provenance` 纳入版本身份。未提供该列的表声明 `effective_date_assumed`，保留按生效日期可用的显式假设，不补造可知时刻；旧版 1.0 工件按原摘要算法验证，读取时补充模式说明，原文件保持只读。

`members_as_of(..., decision_at=...)` 同时检查有效区间与 `available_at <= decision_at`。日期查询未指定时刻时使用该 UTC 日期末尾；带时区的 `as_of` 时间戳使用该时刻，显式 `decision_at` 必须含时区。`membership_mask` 接受单一时刻或完整逐日字典；面板传入每个交易日的实际决策时钟。因此，一月生效、三月才可知的记录在二月不可见，同日收盘后才获知的记录也不会进入当日收盘决策。

公共读取包括 `load_universe`、`members_as_of`、`membership_mask` 和 `delisting_events`。外部历史表通过 `qrs universe build-pit ID --table FILE` 构建，来源文件摘要写入血缘；也可通过 `--security-master-revision REVISION` 使用已审计主档。主档构建只从首次实际观察开始，缺少明确退市日的非活跃记录会失败，不宣称恢复了未覆盖历史。`qrs universe inspect ID@REVISION --as-of YYYY-MM-DD` 用于核验当日成员，当前快照禁止冒充历史时点成员。

Massive 主档构建将来源真实 `available_at` 传入成员表，带明确退市终点的聚合区间使用相关非活跃记录的最晚可知时刻，完整区间在该时刻前保持不可知。清单及 `revision_provenance.vendor_revision_limit` 声明 `daily_state_snapshots; revision_vintage_not_exposed_by_endpoint`，并声明 `historical_revision_reconstruction=false`、退市收益未知。[官方 All Tickers 接口](https://massive.com/docs/rest/stocks/tickers/all-tickers) 的 `date` 与 `active` 描述历史日期状态，接口未提供选择“当时发布版本”的修订批次参数；据此，本适配器只声明按日状态读取能力，保留上游事后更正无法还原的限制。

`data/research/pit_panel.py` 的 `PITPanelRequest` 为各输入指定精确 `feed_id@revision` 和 `universe_id@revision`，拒绝浮动 latest。`data/research/input.py` 为注册和执行共用入口，核对主引用与面板中的重复声明，冲突拒绝；无辅助源时冻结显式固定标的最小请求。`PITDataPanel` 复用 `feed_read`、`sec_read` 和 `sec_industry`，只接受 research 资格输入，不另写 Parquet 扫描器或财务解析器。市场语义只读取精确版本 `manifest.json["contract"]`，核对不可变摘要，缺少合同的极早期版本须显式迁移；当前可编辑源定义不覆盖历史版本。品种交易映射不决定研究日历、频率或价格口径。所有视图共同执行 available_at 不晚于当日 decision_at；日频默认取交易所实际收盘后一秒，10分钟默认取完整bar结束时刻，也可显式指定单日时刻或完整逐bar字典，无时区值与跨日期错配拒绝。

接口包括 prices、fundamentals(concepts)、industry、universe_mask、delisting_returns，以及可选的 security_master、macro 和 benchmark。行情及事实使用 `(date, symbol)` 索引，财报按披露时间选择当时最新已知期间版本；reported_at 同样受决策屏障限制。证券主档、行业与宏观修订执行向后选择，未来披露不回填历史。SEC 原始发行人关系必须经历史核验，当前样本映射不足时明确失败。可用时刻晚于历史决策的已下载行情保持不可知，不将下载时间倒填为历史发布时间。`lineage()` 返回所有父级精确身份，供实验冻结直接引用。

`research_assumptions()` 返回成员可知时间模式、修订来源与行情时间口径，因子筛选和消融将其写入运行审计的 `input_assumptions`。真实切片集成测试只读本机已审计来源，核对三只股票、三十至六十交易日、真实 CIK 身份与父级摘要；缺少来源时明确跳过。若现有行情只证明较晚获取时间、SEC 身份仍为 `current_sample`，测试核验历史不可见与身份拒绝，并保留未知退市收益；此结果只证明边界执行正确，不宣称已获得可用于历史研究的完整事实。

固定范围用 `symbols`，历史成员用 `universe`，两者互斥。`survivorship_bias=fixed_scope` 表示明确固定研究选择，`current_constituents` 表示今天选出的标的回看，`point_in_time` 要求历史成员版本；原冻结字段保持原含义。成员掩码只表示是否属于范围，观测完整性与交易资格分别核对，全真固定掩码不证明历史完整或退市收益已知。

研究视图保留原观察、发布及获取字段。`session_close` 只对完整日线显式采用收盘可用假设，实际有效时间不早于交易所收盘及已知 `reported_at`；原 `available_at` 留在 `source_available_at`。合成行情／财务视图以 `decision_at` 记录各依赖的保守可用上界，并标记其含义；该上界不冒充真实发布时间。晚于决策的事实无法进入视图，决策时间与可用时间分列。`none` 价格按原始 OHLC 解释，`total_return` 按明确复权列解释，不以供应商品牌或 topic 决定价格语义；当前研究要求单一交易日历。

自有 Parquet 批次经完整合同与日历审计后，可通过 `qrs data merge FEED --batch FILE --contract FILE --eligibility research` 显式发布研究用途；省略该选项保持 exploration。合并已登记的来源版本继续沿用原资格，禁止用该选项覆盖来源审计。

### 日内完整网格与来源公式字段

`PITDataPanel` 支持 `1d/10m` 交易所网格与 `1d/4h/1h` 全天 UTC 网格，10分钟键使用 UTC 带时区时间戳，完整交易所日历生成收盘bar；午休、提前收盘和隔夜均保留实际时段。缺bar继续占据网格并保持缺失，禁止压缩窗口；`bar_end`、可用时间、原生频率和逐bar决策共同校验。成员区间在日内使用真实时间戳，日频继续保留原日期语义；因子值、发布引用、标签成熟和网页查询保留完整时间。

`demo.us_equity.10m.raw` 与 `alpaca.us_equity.10m.raw` 登记为标准源，真实供应商源仍须独立获取和通过审计。规范行情可保存float64的 `amt/vwap`；均价来自实际同口径字段或实际成交额除以股数，复权价格同步调整成交股数，保持价量乘积一致。市值用原始收盘乘当时可知股数；sector、industry、subindustry分别来自真实层级，单层SIC无法替代三层。

标准财务事件先复用 `sec_read.select_as_of` 校验冲突，再按每份申报到下一修订的可知区间批量选择；`reported_at` 继续生效。SEC发行人身份映射仍沿逐决策历史核验路径。标准行业按发布事件二分对齐，成员掩码按可知时间和有效区间向量化；这些改动不放宽可知时间屏障。

### Binance 公开历史

研究可读取目录原生周期。现货交易配置分开记录行情源频率和决策周期，`4h（1h 聚合）` 固定读取 `binance.spot.1h.raw`。协调世界时（UTC）整点 00、04、08、12、16、20 开窗。逐标的核对全体小时的起点、结束和实际可用时刻，全部通过后交给 VN.py 原生小时聚合。缺行、重复或迟到中止该段。原生 4h 只用于对照。

`qrs data collect-binance FEED --symbol BTCUSDT --start 2024-01-01 --end-exclusive 2024-01-04` 经统一传输、原件留存和四道发布门禁入库。合同分别为 `binance.spot.{1d,4h,1h}.raw`、`binance.usdt_perpetual.{1d,4h,1h}.raw`、`binance.usdt_mark.{1d,4h,1h}.raw` 与 `binance.usdt_funding.event`；标记价及费率不能装配为可交易行情。`--spot-mirror` 显式选择官方现货数据域名；`--archive` 显式选择官方日行情及月费率文件，逐文件核对官方 `.CHECKSUM`，保留压缩原件与精度，识别现货自 2025 年起的微秒时间。

行情的 `timestamp` 为 UTC 开盘，`bar_end` 为右侧不含终点，原始收盘毫秒单列留存；默认可知时刻显式采用完整收盘假设，研究决策延后一秒，历史发布时间修订版本未知。日线归属开盘日期，收盘在次日零点。连续网格逐标的和跨月审计，真实零成交保存为零，缺行情明确阻断发布。源按固定显式范围记录覆盖与历史上市状态未知，不能据此构造历史全集；资金费仅声明实际已观察结算，不推定固定八小时或账户扣款。

交易行情必须包含基础资产成交量、计价资产成交额、成交笔数、主动买入基础量与计价额，数值均须有限且非负；笔数须为整数。来源转换先核对原始笔数，再转为整数，禁止截断小数。正式合并门禁再次核验必需字段及数值，即使绕过供应商转换也会拒绝非法事实。真实零成交保留原值，标记价格继续按独立合同检查价格和网格。

现有 `data/feed-schedules.yaml` 可为这些源指定 `schedule: daily_post_close:24/7:20`、`enabled`、`overlap_days`，`request` 明确填写 `symbols`、`archive`、`spot_mirror`。日调度可补齐三种原生频率的完整自然日，复用同一合并和冲突门禁；行情和账户交易接入分别验收。

## 离线演示与数据体检

`qrs demo seed --storage-root PATH` 使用固定种子生成约 1 MB 的合成数据，通过正式 Validate & Merge 和合同审计发布四个 `demo.*` 源及一个历史 Universe：16 只股票、2023—2025 年日线、一只二比一拆股、一只中期退市及 -35% 补偿收益、披露延后 30—45 天的四类季度财务、历史行业变化与基准。该入口无网络和密钥需求，重复调用保持内容版本；`--force` 重新验证同一生成过程，保留所有已有外部事实和未知来源。

`qrs demo seed --full-libraries` 在新的空存储生成 `synthetic-full-libraries-v1`，保留旧演示版本；四笔明确价格及数量的合成成交生成真实可核对的成交额与均价，另有独立三层行业、行业变更、拆股、退市、停牌、迟到bar和零成交量。该夹具支持全369项工程验收，合成结果与真实数据覆盖分别报告。

`qrs data doctor --json` 默认离线检查索引与文件是否相符、凭据 configured/missing、调度心跳、启用源截止日和延迟、逐标的水位、依赖环和未解决历史冲突。实现读取 SQLite 索引及每源一份清单，不遍历整个数据树。`--online` 额外通过同一传输策略执行轻量只读 HEAD 探测，输出状态、耗时与代理模式。体检不修复数据、不解除审计故障、不隐藏历史失败。`ly.py`、`jobs.py`、`openbb_daily.py` 及旧维护入口仍有正式获取、审计、查询或历史复现调用，保留这些接口，停止为当前调度增加第二套发布轨。
