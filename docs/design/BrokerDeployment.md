# 券商适配与部署清单

本文定义持续部署的券商边界、统一配置、账户停单和可选 MT5 无头终端；研究对象与发布约束遵循 `../Principle.md`，进程监督遵循 `RuntimeOps.md`。历史回测继续使用既有回测引擎合同。

主路线采用 VN.py 回测与实盘一体化，QRS 管理其工作区、发布、账户控制和标准事实，具体切换仍须验收。MT5 原生程序可以绕过 VN.py，复用自身测试器与终端；原生部署控制须单独实现和验证，已有 Python 桥接及报表读取不证明该能力完整。原生发送者须满足账户排他、授权、风险、停单和恢复合同，账户事实继续经券商事实适配层进入统一查询。

编辑 `workspace/deployments/实例/deployment.yaml` 后显式准备 Release。每份发布固定实际代码、参数、依赖、风控与账户身份。首次启用前用 `qrs deployment account-owner 清单 claim --confirm` 核对并认领账户；发送时持续持有主机账户锁与账本写锁。新发布通过 `run-release 发布目录 摘要 --confirm --switch-from 原发布` 接续。启动器在同一锁内核对未结或未知订单、事件进度和新核心恢复的检查点，再更新活动发布。模拟账户沿用原账本，重启保留基线、订单和停单状态。跨机器交接先停旧发送者，在接收节点运行 `qrs deployment account-owner-host` 获取标识，原工作区用 `account-owner 清单 release --confirm --ticket 文件 --recipient 接收方标识` 定向交出。同机同一系统用户和登记目录下可省略接收方标识。将完整账本和单次交接文件安全交给接收端，用 `claim --confirm --ticket 文件` 核对接收。外部券商跨主机交接还须在券商端撤销旧连接的发送权。

公开详情通过 `qrs workspace publish-view` 发布。部署目录中已审阅的 `summary.status` 提供状态接口，`capabilities.public_sections` 列出当前可以打开的分区。观察来自显式选入的 `detail`，表现只展示目录中已发布的期初权益、最新权益、变动比例和事实时间。可选的 `releases` 数组逐项声明发布版本、创建时间、摘要及来源实验。公开页面只请求已发布分区；未公开的账户、流水、报告和控制入口继续受原访问边界保护。

已结清的策略可以通过 `qrs deployment handoff-settled-release 发布目录 摘要 原发布 保留资产.json --confirm` 建立新发布状态。命令使用只读券商连接，在账户发送锁内要求部署暂停、账户停单、原票全部取得权威终态、逐笔与费用完整、原日志没有未完成输入；原生发布还须有 `vnpy_shutdown=verified`。保留资产文件逐项声明实际持仓和正数量，账户其他仓位必须为零。交接凭证同时追加到原日志和新日志，仅改变活动发布与日志归属，完整保留账户基线、资金、订单、费用及停单。存在策略老仓时继续走原规则状态接续，不能使用此入口清空状态。

已通过原生停机核验的共享规则部署，可将尚未进入规则入口的输入列入交接凭证的 `unconsumed_inputs`。核对已有标准规则输入、规则检查点及该输入没有 `context:` 决策原件，再逐项保存原输入摘要和“规则决策前归档”的处置。已经进入规则的中断输入默认阻止交接；操作者可逐项指定 `--abort-input 输入身份` 显式终止，要求该输入之后已有停机核验和空策略仓位检查点，并继续满足精确保留资产、全账户无挂单及原票、逐笔、费用完整的全部条件。凭证保存原输入、上下文、检查点和停机事件摘要，处置记为 `aborted_after_verified_shutdown`；原输入和未完成标记继续保留，不伪造完成。缺少检查点、策略仍有归属仓位或停机未核实均阻止此操作。

规则输入缓存恢复以最后成功检查点的事件序号为上界，失败后写入的上下文不能污染原状态。决策回调错误保持可见，停机先尝试撤销已知普通挂单，再处理原生回报和保护，未完成回调继续记录 `pending`。原冻结平台自身存在恢复缺陷时，可用 `qrs deployment repair-shutdown 原发布目录 原摘要 --confirm` 装配原发布的唯一插件快照与已修复平台，仅恢复并完成原停机。命令复验原发布登记、账户发送者、暂停停单及待核对状态，原日志追加维护代码摘要和核验结果；全程禁止新决策、新增风险和发布切换，原发布文件保持不变。核对后仍暂停停单，正常交易另通过已授权的新发布交接和显式恢复启用。

交接按原顺序逐条验证事件摘要链，内存仅保留当前事件、输入和完成身份集合、末尾摘要及最后检查点；整日重复检查点沿原日志读取。金融终态、未完成输入、保护和来源摘要的核验条件保持一致，大型日志同样通过正式交接入口处理。

## 业务边界

Deployment 绑定稳定策略、账户摘要和 `paper | live` 环境。`broker_kind` 选择 `paper_sim | alpaca | ibkr | mt5`，环境继续独立声明；`paper_sim` 仅接受 `paper`。新增模拟券商沿用 `venue_kind=broker`，既有预留执行端名称保持原合同。

VN.py 部署网关把委托交给 `BrokerDeploymentSession`，会话核对账户、发送权、预算和可用资金后调用所选 `BrokerAdapter`。工作区券商用 `qrs workspace register broker NAME` 登记，部署通过 `broker.kind` 选择并冻结。IBKR 复用正式券商层的官方会话与订单构造器，旧部署运行器保持只读归档。策略专属算法和输入配置进入工作区，经登记与独立 Release 冻结后执行；共同调度和状态由所选运行路径负责，账户风险、发送权、委托幂等和停单具有唯一负责人。切换到 VN.py 主路线或原生终端时显式交接，避免并行运行两套策略驱动。

```mermaid
flowchart LR
    M[deployment.yaml] --> S[部署会话与账户风控]
    S --> K[账户状态 SQLite]
    S --> B[BrokerAdapter]
    B --> P[PaperSimBroker]
    B --> A[AlpacaBroker]
    B --> I[原 IBKR 会话与执行器]
    B --> T[回环 MT5 bridge]
    O[qrs ops] --> H[Xvfb 与独立 Wine 终端]
    H --> T
```

## 兼容层命名与实现映射

长期名称与职责以 [Principle.md](../Principle.md#策略组合与执行各守边界) 为准：**部署-券商兼容层**包含**券商事实适配层**（Broker Fact Adaptation）和**券商指令适配层**（Broker Command Adaptation）。文档提到券商数据接入或交易动作转换时，分别使用这两个名称；研究行情来源独立归数据领域。

| 职责 | 当前实现入口 | 实施约束 |
| --- | --- | --- |
| 券商事实适配层 | `BrokerAdapter.account_snapshot`、`positions`、`open_orders`、`fetch_statement_entries` 及报表来源适配；使用 `BrokerAccountSnapshot`、`BrokerPosition`、`BrokerOrderStatus`、`BrokerFillRecord`、`BrokerStatementEntry` 等合同 | 汇合实时与历史来源并保留证据，补齐标准资金活动和覆盖语义；Sven 只读路径独立于交易能力 |
| 券商指令适配层 | `BrokerAdapter.submit_order`、`cancel_order`，由 `BrokerDeploymentSession` 调用；使用 `BrokerOrderRequest`，现有改单通过替换目标身份与能力声明表达 | 保留各券商真实能力和未知结果，公共会话承担授权、风险、去重及恢复；策略输出先经过共同意图转换 |

以上是现有代码向稳定职责的映射，两个英文名称均为架构术语，当前没有对应的同名 Python 接口。按实际调用需要拆出小能力合同，具体类与叶子目录由执行者安排；同一券商共享连接、认证与客户端。事实规范化后的本地持久化复用既有账户存储，公共绩效层再消费标准事实；适配器不各自实现现金流调整收益，前端不解释券商原始字段。

## 标准协议与事实

Binance 现货接入由 `brokers/adapters/binance/` 实现。按 [现货过滤规则](https://developers.binance.com/en/docs/products/spot/filters) 复核价格、数量、步长与名义金额。场所身份保留在 `BINANCE:spot:BTCUSDT` 等代码中，VN.py 以 LOCAL 承载。数量只向下取整，未达最小数量或金额时记录跳过。现货不借币，卖出未确认前不释放买入额度。

`paper_sim` 使用独立的 USDT 现金账户。现货 [测试网](https://developers.binance.com/docs/binance-spot-api-docs/testnet/general-info) 使用 `paper` 环境和 `BINANCE_SPOT_PAPER_` 前缀的凭据引用，只有部署允许下单且 `testnet_authorized` 为真时支持测试网限价单。授权测试网委托在提交前使用[交易所预检](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/trading-endpoints)，预检失败不提交。发送超时按原客户号恢复。实盘仅允许观察，凭据引用使用 `BINANCE_SPOT_LIVE_` 前缀，适配器拒绝写请求。外部账户与真实委托仍待验收。

`brokers/contracts.py` 使用禁止未知字段的 Pydantic 模型定义能力、品种规格、报价、账户、仓位、订单、成交、流水和健康状态。金额和数量使用十进制数；报价、成交和流水要求带时区。交易数量使用券商原生单位，MT5 为手数，乘数由实时规格提供。

`BrokerAdapter` 提供连接、健康、规格、报价、账户、持仓、开放委托、提交、撤单与半开区间流水查询。工厂延迟导入具体实现，未知券商直接失败。能力只声明实际实现的订单类型和账户模式。

选用持续订单动作的核心还需要 `order_status(order_id, request)`，按原票核对当前条款和真实终态。IBKR 与本地模拟提供该能力；其他适配器在装配时明确拒绝此运行方式。本地模拟支持止损触发、部分成交后继续执行及同票改单，成交流水保存原客户身份和券商票号。这些模拟事实用于受控验证。

`BrokerPosition` 可同时提供账户估值价格、市值、币种和实际接收时刻，四项必须齐备。IBKR 将同份快照的 `position` 数量与 `updatePortfolio` 估值逐合约核对后发布。账户观察采用这份估值，避免展示依赖独立行情订阅；未提供账户估值的适配器继续按既有报价合同估值。名义敞口仍由数量、估值价格和合约乘数计算；账户估值不作为下单可交易报价，下单时继续独立检查买卖价、时间和权限。

`BrokerStatementEntry.cash_amount` 表示账户币种下的有符号现金变化；`commission` 表示已确认费用支出，未提供时保持未知并显示待确认，`swap` 保留隔夜现金方向，`notional` 仅保存有证据的历史名义金额。MT5 衍生品现金变化使用原生成交盈亏、佣金、费用和隔夜利息之和；整账户入出金等非交易活动标记 `source=mt5_account`。这些账户活动不能分配为某一 magic 的策略收入。历史乘数或币种换算缺失时，名义成交额保持未知。

策略可见组合优先使用券商持仓中的完整原生估值，核对估值币种及可知时刻；缺少该能力的适配器沿用经验证的交易报价估值。外币资产继续要求真实且新鲜的换汇报价。持仓市值和实际现金来自账户事实，下单报价及其时效继续由发送风控单独核验，安静行情中没有价格变化不应阻止读取有效账户估值。

发送风控对交易目标始终核验新鲜双边报价，订单金额继续取报价与委托条款的保守上界。其他持仓及其挂单使用已核验的原生持仓价格标记敞口；未提供该能力时使用原交易报价路径。原生标记同样核对币种、时刻及同证券一致性，全部底仓仍进入账户净敞口和毛敞口。建立股票保护时，安静的其他底仓不会引入额外的可执行报价依赖。

| 券商 | 已实现范围 | 权威来源 |
| --- | --- | --- |
| `paper_sim` | 显式现金或保证金净额账户，市价、限价、止损、部分成交、同票改单、DAY 到期、GTC 保留 | 自身 SQLite 撮合账本 |
| `alpaca` | 美股整数数量，模拟及显式授权实盘，REST 分页 | 账户、订单、持仓和账户活动 API |
| `ibkr` | 按已登记 profile 装配，整数数量市价、限价、保护止损及同票改单 | 官方账户快照与实时双边报价；当日原生成交、独立费用回报，历史报表可显式注入 |
| `mt5` | 原生手数、净额与对冲账户、市场与限价订单 | 官方 MetaTrader5 包及历史成交 |

IBKR 原币现金通过精确账户的 `reqAccountUpdatesMulti` 和完成回调读取，支持官方 `$LEDGER-` 字段前缀；不接纳账户组汇总冒充指定账户现金。`BrokerAccountSnapshot.cash` 为基币折算总现金，`cash_by_currency` 独立保存官方原币余额；来源未提供分币种数据时保持未知，网页使用空明细，不把折算总额复制成原币余额。两者分别用于整个账户展示和真实资金规划。保护改单保持原券商票号和最初客户引用；改价及同价缩量均须匹配新的实际条款，部分成交后总委托量与剩余风险数量分别计算。

本地模拟使用部署专属 SQLite WAL；现金、持仓、委托、逐笔成交和流水在同一事务内更新。滑点计入成交价，手续费另外扣减，限价约束作用于最终成交价。报价时刻与可成交数量持久化，重复报价不补充流动性。DAY 到期按 `session_timezone` 判定，默认 UTC；每日结存由 `save_daily_snapshot()` 在实际采样时刻保存。

### 同一轮账户观察

原币请求的开启、回调身份、写入、结束及失效在同一条件锁内核对，网络请求与取消在锁外执行。过期数据、错误与结束回报不得进入下一轮。未取得完整证据时保留原快照时刻，真实成交与费用仍按原票独立保存。

账户停单限制、当前会话的发送开关及逐笔风控分别核对。会话已启用下单仅说明会话状态，每笔委托仍需原发送入口核验。休市保留下一交易时段、账户快照和未结责任。恢复只读观察不转移发送权。

部署在未指定外部账户快照、且券商提供整户读取时可调用 `observation_snapshot()`。盈透证券复用本轮完整读取的持仓、估值和开放委托，原币现金仍单独请求。执行查询编号、连接、环境、账户与结束回报必须匹配。出现相关成交或委托变化后整轮重读一次，连续变化则中止观察。原生组合刷新、历史流水核对及发送前风控保持独立读取。

### 时段检查和限时输入

部署在工作区 `configs/deployments/<deployment_id>.yaml` 选择加入。声明 `calendar` 和 `entry_minutes`，交易所日历沿用部署配置，入场结束不超过收盘。连续周期使用 `calendar: UTC` 和 `cycle_minutes`。可选 `prepare_minutes_before`、`feeds`、`stages`、`input_directory`、`services`、`rest` 和 `freshness_seconds`。没有声明的部署沿用原查询。

`qrs deployment readiness <deployment_id>` 和部署详情按同一时钟显示准备截止、入场区间、实际提交、执行发布及授权期限。阶段回执放在部署目录的 `readiness/<session>/<stage>.json`，包含时段、阶段、真实时间、结果路径、结果摘要和上游版本。回执缺失显示未见记录。正式输入由连续摘要链、原件、提交凭证和严格早于截止的提交时间共同证明。重试必须保留同一来源的内容、标的、策略、可用时间和截止约束。

执行发布取自账户发送者绑定。独立观察、策略处理记录和下单权限分别显示。只有启用 `alerts` 后巡检才合并准备故障，默认关闭。公开副本仅携带时段状态。查询不发起采集、连接或恢复，也不改变停单及发送权限。

## 单一部署清单

同一部署的每次发布分别记录来源实验与可选的参考运行或固定回放运行。两种运行引用互斥。仅本地模拟账户的显式输入流可用固定回放。持续部署使用已声明的数据更新规则，保持账户实际时钟。版本关联和差异说明不会授予交易权限。

观察发布只为已经完成的行情事件保存原生输入依据。查询以观察代和获知截止为界，在交易标的、发布和输入版本上逐柱核对。同一柱有冲突则留空。账户另有持仓时仍可查看已有证据的交易标的。决策的可选 `indicators` 声明用稳定键引用 `context_metrics` 中的数值，连同名称、参数、单位和位置冻结，查询不执行策略。

`deployment/definition/manifest.py` 读取 `deployment.yaml`，包含 `deployment_id`、`strategy_id`、`release_id`、`environment`、`account_digest`、`broker`、`execution_policy`、`risk_limits`、`observation_only`、`observation` 与可选 `daily_restart_window`。未知顶层字段直接失败。

实盘登记与新清单要求目标工作区中正式登记的策略；缺失或未知身份在写入与连接券商前失败。报表观察可关联 `compatibility.modes=[]` 的观察占位策略，其执行发布与自动下单在装配会话前拒绝。模拟观察可保留空策略。被实盘引用的策略当前入口禁止撤下，历史冻结原件继续按原身份读取。

存量空身份的报表观察使用 `qrs deployment bind-strategy ID STRATEGY --account-digest DIGEST [--registration 工作区清单]` 补绑。操作持有部署登记锁，核对账户及已发布报表来源，准确备份原登记和可选清单，记录绑定事件后只补当前策略身份。同一请求可重试完成中断的清单同步；已有其他策略的登记不能更换。历史观察代、恢复收据与账户事实保持原文；读者只接受与绑定事件及原登记摘要一致的身份差异。补绑不启动交易进程，也不授予下单权限。

`broker.parameters` 保存构造参数，`broker.environment_variables` 保存参数名到环境变量名的映射。秘密在建立会话时读取；同名参数重复声明会被拒绝。模拟数据库与 MT5 路径相对于清单解析。Alpaca 与 MT5 实盘均要求 `environment=live` 和显式 `allow_live=true`；MT5 同时核对终端账户的实际环境。

风险配置包含单笔名义金额、报价最大年龄、单日亏损、历史回撤和连续券商拒单阈值。账户基线按登记时区跨会话保存。同一 `release_id` 的清单摘要首次使用后不可改变；代码与策略参数发布继续遵循已有 Release 源码冻结流程。

分配预算可以在策略定仓之外再设账户硬门禁：`max_order_equity_fraction` 约束单笔，`max_allocated_gross_fraction` 约束实际持仓及未成交买单，`max_daily_buy_equity_fraction` 约束当日真实买入及未成交买单；`allocation_excluded_symbols` 明确单独管理的底仓，但这些资产仍计入整账户风险。部分成交分别计入真实持仓和剩余委托，挂卖单不释放分配预算；`minimum_available_funds` 保留新增风险后的账户可用资金。报价读取后重新取实际时钟，发送前再次检查授权与维护窗口。

`execution_policy.authorization_expires_at` 可限定当前发布新增风险的绝对截止时刻。到期后原已启用进程仅保留明确减仓权限，新进程不能重新 ARM。受管命令使用 `run-release --confirm --continuous --wait-for-authorization` 时，必须冻结截止时刻；启动前停单，随后等待生命周期 active 和显式恢复停单锁。启动与进程重启均不产生授权。

使用原生组合的连续运行器在授权到期后退出普通循环并执行停机核验。跨日授权仍须逐日核对账户、历史、当日输入和新发布，按交易所实际收盘时间冻结各日截止时刻。切换前应先检查原生停机结果及挂单、保护和策略持仓。仅在满足上文结清交接条件时使用 `handoff-settled-release`。保持未结策略状态需要单独验证兼容的交接路径。

已获跨日授权的模拟部署可在交接后使用 `qrs deployment resume 部署标识 --confirm --session-guard 文件`。调用方负责核验授权范围、账户持仓、交易历史、候选原件和等待中的进程。凭证提供 `deployment`、`account_digest`、`release`、暂停版本 `revision`、正常收盘停单序号 `stop_event`、最新整户快照时间 `observed_at` 与放行截止 `deadline`。有效期最多 60 秒。该入口只接受模拟账户，并在同一账户写事务中复核当前发送者、最近两条开关事件、最新观察、开放委托和未决提交及撤单。上次暂停版本改变时禁止激活。若激活后写入中断，账户锁仍须单独检查，不能仅凭生命周期判为可交易。

收盘停单后再次执行 `deployment halt` 或触发资金风险会另记一次事件，保留首次停单原因。新的否决使原凭证失效。未提供接续凭证时，原 `resume --confirm` 只清停单锁，不切换生命周期。受管服务的异常退出锁仍须按故障恢复规程处理。

连续运行由平台 `deployment/runtime/events_loop.py` 装配已冻结模板与输入钩子。钩子通过 `bind_inputs(MarketInputResources, now)` 获取只读输入能力，`poll_inputs` 返回带身份和时间的事件，并可通过 `dump_state/load_state` 保存输入状态；它不接收发送会话或账本来另建驱动。平台负责事件去重、账户发送权、订单核对、检查点及恢复，VN.py 原生引擎负责模板回调和订单归属。金融动作前保存输入，未知结果继续停单。详见 [策略双端合同](StrategyCoreParity.md)。

`observation.poll_seconds` 控制 `observe-broker` 的轮询周期；`observation.public` 在固定清单目录或部署元数据已引用清单时控制公开可见范围。`register-manifest` 只读查询真实账户，以该查询时刻登记实际期初并创建暂停部署。`observe-broker` 将标准账户、持仓、委托和流水保存到状态库，再由 `broker_observation.py` 复用既有观察锁、Parquet 历史、同代摘要与净值查询发布网页结果；缺少实际期初时直接失败。

`observation.statement_start` 显式冻结当前会话的流水读取起点，与比赛期初分开。IBKR 原生执行查询只接受当日窗口，跨日历史须使用官方报表源；不能以当日空列表声称整个比赛期间无成交。成交与迟到费用是两个不可覆盖的事实，以 `linked_entry_id` 关联；费用到达后解除待确认状态，不回写原成交。迁移旧账户时须保留真实期初、持仓与风险日初和峰值，并保存来源摘要及未重放的中断输入。

新券商使用 `instrument_id` 与 `position_id` 表达真实标的及仓位，不生成虚构 IBKR ConId。观察状态标记 `observation_source=broker`，下单门禁由当前会话、连接时效、人工停单和生命周期共同投影。账户同一时刻只有一个已授权写入者。实际流水的接收时刻独立保存，晚到费用不会被回填成当时已知。MT5 持仓按 magic 过滤，整账户持仓完整性明确标为未覆盖全部账户。

部署配置放在 `configs/deployments/<id>.yaml` 或 `configs/deployments/<id>/deployment.yaml`，也可按部署元数据指定路径。显式 `prepare-release` 后用 `observe-release` 或 `run-release` 加载冻结材料。部署钩子通过 `qrs.deployment_hooks` 登记，源码、资源和依赖随发布校验。

MT5 将品种的报价币种、手数、每手乘数与账户基币分别核对。跨币种限额使用清单中指定的直接外汇对，核验其实际基础币、计价币和报价时间。风控回执记录换算价与实际名义金额。整账户风险预检读取当前所有仓位与挂单；存在其他策略敞口或同品种反向对冲且无法计算逐票毛敞口时，预检拒绝下单。

部分 MT5 服务器的行情时间编码采用服务器钟面。终端可冻结一段已实测的 UTC 偏移，桥接保留原始毫秒并输出统一时间；相邻日期、夏令时和历史区间各自需要覆盖证据。原生模型发布通过 `native_model_sha256` 绑定编译产物、源码和原生参数定义。只读发布可以核验真实账户、重新启动并继续读取事实，权限由清单和终端分别控制。

## 持久化账户停单

核对未知提交时，从账本原发送起点查到本次核查时刻，按左闭右开区间记录查询结果。桥接时间证据不足时单列已验证区间和第一段缺口。无法证明偏移连续时阻断查询，保留原始起点。查询失败、无唯一回执和未查询分别展示。仅唯一匹配的券商回执可以更新原单，恢复授权仍走独立流程。

无时段安排的只读账户也显示观察和历史核对。观察要求同一发布、本次服务进程启动后的完整快照与有效心跳。启动宽限内尚无快照时显示等待，超过期限报告过期。重连、查询和更换运行包均不解除未决提交或停单。

模拟和实盘使用 CLI 提交人工停单或恢复。网页显示账户范围、同账户部署、操作者和事件时间，当前风险提示独立于持仓日期。

状态位于 `storage/broker_trading/<environment>/<account_digest>/state.sqlite3`。`deployment_kill_switches` 保存 `armed | halted`、首个原因、来源、触发时间、恢复时间和操作者；控制事件同事务追加。状态独立于 Run，切换 Release、重启运行器和重启 ops 均保留锁定。

风控首先读取停单状态。手工停止、单日亏损、回撤与通用会话连续拒单可触发锁定；锁定时拒绝新增风险，撤单继续放行，减仓须显式授权并核对实际仓位。恢复命令要求 `--confirm`，新会话仍按 ExecutionPolicy 核验独立启用条件。

MT5 交易桥接记录原生发送前的客户订单身份摘要、调用阶段，以及返回的订单号、成交号和状态码。连接中断或缺少回执会锁定账户。用 `qrs deployment reconcile-submission 只读清单 客户订单身份` 同时查询当前委托、历史委托和逐笔成交，核准身份、时间、方向、数量与价格后才补入原账本。查询为空时继续保留未知状态。只读连接拒绝下单和撤单，恢复执行另按账户授权。

原 IBKR 运行器对策略退出和保护单显式启用减仓权限，并在第一次裁决和发送前复验中核对实际持仓、方向、数量及在途占用。停单之前的买单晚到成交仍可建立等量保护。已冻结 `allow_defensive_rebalance_after_stop` 的指定占位基金，仅在单日亏损或回撤自动停单后保留资金配置买入；人工停单和连续拒单停机继续阻断这类买入，账户停单事实保持锁定。

发送前记录稳定客户订单身份与请求，收到结果后再保存回执。若发送结果未知，该身份持续阻断重发，并锁定账户；普通恢复命令不能抹除未知发送记录。实际券商核对是后续恢复的前提。

撤单前同样保存原票记录。`qrs deployment reconcile-cancellation 只读清单 券商票号` 在原账户、原请求和 `filled | canceled` 权威终态一致时结清未知撤单，不重发，也不解除停单；原单仍开放或证据缺失时保持阻塞。已有买入止损按触发价、限价和当前卖价的上界预留，只计尚未成交量。关闭下单的冻结发布在启动子进程和连接券商前拒绝 `run-release`。

连续运行器收到暂停或系统终止信号后，由持有发送锁的进程核对本策略普通挂单、晚到成交和止损。挂单全部撤净与账户完成保护是两项独立检查。手工 `halt --cancel-open-orders` 适用于当前发送者已释放账户锁时，按原始下单账本选择普通票，并保留减仓止损及其他来源订单。

IBKR 原生股票执行流水将 `observation.statement_start`（未指定时取部署期初）作为固定起点。`broker.parameters.execution_timezone` 须与账户实际交易日时区一致。当日查询等待 Gateway 成交查询结束，较早区间使用同一账户已签收的 Activity Flex 逐笔报表。报表目录 `execution_reports` 与报表时区 `report_timezone` 同时配置。账户库保存覆盖的起止时刻、报表摘要、原票、成交及独立费用。缺一天、缺逐笔分区、身份冲突或无法归属的离线成交都会阻止交易恢复。原票完全成交时可用已核验的全部逐笔确认终态；部分成交仍需券商原票状态。

同步账户读取等待 30 秒后，若连接仍在、没有协议错误且只缺成交查询的结束回报，可用新请求编号重试该查询一次，再等待最多 30 秒；旧编号结束回报不能确认新请求。账户、持仓、开放委托或已结束订单屏障缺失时直接失败，持仓估值也必须完整。最终失败后保存原始异常、结束在途标记并将连接健康标为不可用，新查询须通过新连接重新核验；非阻塞读取到期后采用相同失败边界。该机制只重试读取，不重发订单、不清除未知动作。

跨日收尾可先用独立关闭下单的只读清单执行 `observe-broker --once --statement-start 带时区起点 --statement-end 带时区终点`，让既有账户事实适配器签收完整历史。两项边界必须同时提供、严格递增，显式历史模式拒绝持续轮询及可执行清单。只读清单选择新归档报表时使用独立身份，原冻结发布、原始起点和金融记录保持原件；签收后的权威覆盖可供原发布完成停机核对。

Gateway 与 Flex 的同笔美元费用统一按百万分之一美元比较，使用四舍六入五成双；原流水继续保存首次权威回报的精确金额和来源，Flex 原文及已签收摘要保留更多小数。两源实际出现过 `1.005935` 与 `1.005935002` 美元的尾差。该比较单位只适用于这两种权威费用来源之间，费用现金变化须等于佣金的相反数；执行身份、关联成交、原票、时刻和币种继续精确核对。同源改值、其他币种、超过比较单位或任何身份字段冲突均保持失败，不能以费用规则宽容成交本金差异。

```sh
qrs deployment validate-manifest PATH
qrs deployment register-manifest PATH --name NAME
qrs deployment observe-broker PATH --once
qrs deployment halt ID --reason TEXT
qrs deployment halt ID --reason TEXT --cancel-open-orders --manifest PATH
qrs deployment kill-switch-status ID
qrs deployment reconcile-cancellation READONLY_MANIFEST BROKER_ORDER_ID
qrs deployment resume ID --confirm
```

Gateway 不再返回已结束的历史票时，IBKR 指令适配器可以使用同账户已经保存的明确撤单确认。恢复逐项核对原客户身份、同票修改后的数量和价格、有效期、已确认终态及完整逐笔累计量；未知回执、旧条款或空查询继续阻止恢复。原始撤单回报保持不变，标准终态在读取时确定性转换。

## Linux 无头 MT5

用户自备终端、Windows Python、官方 MetaTrader5 包、Wine 和 Xvfb。每部署使用独立便携终端目录、Wine 前缀、显示、端口、账户及整数 magic。ops 清单通过 `deployment_manifests` 显式引用部署清单，生成 `deployment_runtime_<id>`；MT5 另生成 `mt5_terminal_<id>` 服务。运行进程在有界启动窗口等待桥接就绪；前缀、显示、端口及同账户 magic 冲突在启动前拒绝。

包装进程持前缀锁，依次启动 Xvfb、`terminal64.exe /portable /config:...` 和桥接脚本，任一子进程退出便回收其他进程。服务遵循 `never_auto_restart_armed`，使用私有环境文件提供桥接令牌，健康探针执行鉴权 `/health`。

桥接仅监听 `127.0.0.1`，所有端点检查 `X-QRS-Bridge-Token`。每次请求核对登录账号与模拟、实盘环境；仓位、委托和交易流水按启动时绑定的 magic 过滤。净额账户核对持仓完整成交归属，并拒绝同标的其他 magic 的仓位或挂单；对冲平仓核对独立票号、方向和手数。

客户端与服务端下单前均重新读取品种规格；服务端另外检查填充位掩码、手数上限、报价时效和终端自动交易权限。只读 INI 使用官方 `[Experts] Enabled=0`、`AllowLiveTrading=0`、`AllowDllImport=0`，并清空自动启动专家与脚本。需要人工启用时，每次包装进程启动清除旧 `qrs-human-arm.json`。

HTTP 读取有限重试。写请求只发送一次；超时后上报 `write_outcome_unknown` 并熔断，禁止自动重连消除未知结果。契约测试使用假官方后端驱动真实 HTTP；实际终端登录、券商连接和真实成交验收按具体部署单独执行。

官方依据：[MT5 启动与 INI 键](https://www.metatrader5.com/en/terminal/help/start_advanced/start)、[MT5 Python 下单接口](https://www.mql5.com/en/docs/python_metatrader5/mt5ordersend_py)、[Alpaca 账户活动分页](https://docs.alpaca.markets/us/reference/getaccountactivities-2)。


## 部署通知事实边界

原生网关取得标准成交和费用后，账户会话先通过 `record_statements` 幂等保存到原账户流水，再交给引擎处理回调。通知在维护轮次只读消费这些事实及现行账户控制，交易循环不写通知发件箱、不渲染或发送卡片。发布及部署交接以账户范围事实身份去重，暂停后的晚到成交和未完成安全责任继续保留。配置默认继承、周期报告及未知投递合同集中见 [Notifications.md](Notifications.md)。

持续报价轮转期间，已选中的标的可能在决策消费前进入订阅刷新窗口。券商以 `QuoteUnavailable` 表达尚未就绪或过期的双边报价；原生规则输入保留缺口记录，只传入当时可核验的报价，后续行情恢复后再判断入场。协议损坏、重复订阅身份及其他异常继续失败。最终下单仍须通过账户会话的新鲜报价与风险核验，不以缓存或缺省价格补齐。
