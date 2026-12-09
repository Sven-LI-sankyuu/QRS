# 券商适配与部署清单

本文定义持续部署的券商边界、统一配置、账户停单和可选 MT5 无头终端；研究对象与发布约束遵循 `../Principle.md`，进程监督遵循 `RuntimeOps.md`。历史回测继续使用既有回测引擎合同。

编辑 `workspace/deployments/实例/deployment.yaml` 后显式准备 Release。每份发布固定实际代码、参数、依赖、风控与账户身份。首次启用前用 `qrs deployment account-owner 清单 claim --confirm` 核对并认领账户；发送时持续持有主机账户锁与账本写锁。新发布通过 `run-release 发布目录 摘要 --confirm --switch-from 原发布` 接续。启动器在同一锁内核对未结或未知订单、事件进度和新核心恢复的检查点，再更新活动发布。模拟账户沿用原账本，重启保留基线、订单和停单状态。跨机器交接先停旧发送者，在接收节点运行 `qrs deployment account-owner-host` 获取标识，原工作区用 `account-owner 清单 release --confirm --ticket 文件 --recipient 接收方标识` 定向交出。同机同一系统用户和登记目录下可省略接收方标识。将完整账本和单次交接文件安全交给接收端，用 `claim --confirm --ticket 文件` 核对接收。外部券商跨主机交接还须在券商端撤销旧连接的发送权。

公开详情通过 `qrs workspace publish-view` 发布。部署目录中已审阅的 `summary.status` 提供状态接口，`capabilities.public_sections` 列出当前可以打开的分区。观察来自显式选入的 `detail`，表现只展示目录中已发布的期初权益、最新权益、变动比例和事实时间。可选的 `releases` 数组逐项声明发布版本、创建时间、摘要及来源实验。公开页面只请求已发布分区；未公开的账户、流水、报告和控制入口继续受原访问边界保护。

## 业务边界

Deployment 绑定稳定策略、账户摘要和 `paper | live` 环境。`broker_kind` 选择 `paper_sim | alpaca | ibkr | mt5`，环境继续独立声明；`paper_sim` 仅接受 `paper`。新增模拟券商沿用 `venue_kind=broker`，既有预留执行端名称保持原合同。

新部署主循环通过 `BrokerDeploymentSession` 调用 `BrokerAdapter`。现有 IBKR 运行器、会话、事件账本和 Flex 日报继续使用原路径，并已在账户风险检查与发送前复查接入持久停单锁。采用新券商的策略仍需提供经过冻结与验收的部署适配入口。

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

## 标准协议与事实

`brokers/contracts.py` 使用禁止未知字段的 Pydantic 模型定义能力、品种规格、报价、账户、仓位、订单、成交、流水和健康状态。金额和数量使用十进制数；报价、成交和流水要求带时区。交易数量使用券商原生单位，MT5 为手数，乘数由实时规格提供。

`BrokerAdapter` 提供连接、健康、规格、报价、账户、持仓、开放委托、提交、撤单与半开区间流水查询。工厂延迟导入具体实现，未知券商直接失败。能力只声明实际实现的订单类型和账户模式。

`BrokerStatementEntry.cash_amount` 表示账户币种下的有符号现金变化；`commission` 表示已确认费用支出，未提供时保持未知并显示待确认，`swap` 保留隔夜现金方向，`notional` 仅保存有证据的历史名义金额。MT5 衍生品现金变化使用原生成交盈亏、佣金、费用和隔夜利息之和；整账户入出金等非交易活动标记 `source=mt5_account`。这些账户活动不能分配为某一 magic 的策略收入。历史乘数或币种换算缺失时，名义成交额保持未知。

| 券商 | 已实现范围 | 权威来源 |
| --- | --- | --- |
| `paper_sim` | 无融资多头现金账户，市价、限价、部分成交、DAY 到期、GTC 保留 | 自身 SQLite 撮合账本 |
| `alpaca` | 美股整数数量，模拟及显式授权实盘，REST 分页 | 账户、订单、持仓和账户活动 API |
| `ibkr` | 封装原会话与 VN.py 订单执行器 | 原账户快照；由既有部署注入报价与标准化 Flex 流水读取器 |
| `mt5` | 原生手数、净额与对冲账户、市场与限价订单 | 官方 MetaTrader5 包及历史成交 |

本地模拟使用部署专属 SQLite WAL；现金、持仓、委托、逐笔成交和流水在同一事务内更新。滑点计入成交价，手续费另外扣减，限价约束作用于最终成交价。报价时刻与可成交数量持久化，重复报价不补充流动性。DAY 到期按 `session_timezone` 判定，默认 UTC；每日结存由 `save_daily_snapshot()` 在实际采样时刻保存。

## 单一部署清单

`deployment/definition/manifest.py` 读取 `deployment.yaml`，包含 `deployment_id`、`strategy_id`、`release_id`、`environment`、`account_digest`、`broker`、`execution_policy`、`risk_limits`、`observation_only`、`observation` 与可选 `daily_restart_window`。未知顶层字段直接失败。

`broker.parameters` 保存构造参数，`broker.environment_variables` 保存参数名到环境变量名的映射。秘密在建立会话时读取；同名参数重复声明会被拒绝。模拟数据库与 MT5 路径相对于清单解析。Alpaca 与 MT5 实盘均要求 `environment=live` 和显式 `allow_live=true`；MT5 同时核对终端账户的实际环境。

风险配置包含单笔名义金额、报价最大年龄、单日亏损、历史回撤和连续券商拒单阈值。账户基线按登记时区跨会话保存。同一 `release_id` 的清单摘要首次使用后不可改变；代码与策略参数发布继续遵循已有 Release 源码冻结流程。

`observation.poll_seconds` 控制 `observe-broker` 的轮询周期；`observation.public` 在固定清单目录或部署元数据已引用清单时控制公开可见范围。`register-manifest` 只读查询真实账户，以该查询时刻登记实际期初并创建暂停部署。`observe-broker` 将标准账户、持仓、委托和流水保存到状态库，再由 `broker_observation.py` 复用既有观察锁、Parquet 历史、同代摘要与净值查询发布网页结果；缺少实际期初时直接失败。

新券商使用 `instrument_id` 与 `position_id` 表达真实标的及仓位，不生成虚构 IBKR ConId。观察状态标记 `observation_source=broker`，下单门禁由当前会话、连接时效、人工停单和生命周期共同投影。账户同一时刻只有一个已授权写入者。实际流水的接收时刻独立保存，晚到费用不会被回填成当时已知。MT5 持仓按 magic 过滤，整账户持仓完整性明确标为未覆盖全部账户。

部署配置放在 `configs/deployments/<id>.yaml` 或 `configs/deployments/<id>/deployment.yaml`，也可按部署元数据指定路径。显式 `prepare-release` 后用 `observe-release` 或 `run-release` 加载冻结材料。部署钩子通过 `qrs.deployment_hooks` 登记，源码、资源和依赖随发布校验。

## 持久化账户停单

状态位于 `storage/broker_trading/<environment>/<account_digest>/state.sqlite3`。`deployment_kill_switches` 保存 `armed | halted`、首个原因、来源、触发时间、恢复时间和操作者；控制事件同事务追加。状态独立于 Run，切换 Release、重启运行器和重启 ops 均保留锁定。

风控首先读取停单状态。手工停止、单日亏损、回撤与通用会话连续拒单可触发锁定；锁定时拒绝新增风险，撤单继续放行，减仓须显式授权并核对实际仓位。恢复命令要求 `--confirm`，新会话仍按 ExecutionPolicy 核验独立启用条件。

原 IBKR 运行器对策略退出和保护单显式启用减仓权限，并在第一次裁决和发送前复验中核对实际持仓、方向、数量及在途占用。停单之前的买单晚到成交仍可建立等量保护。已冻结 `allow_defensive_rebalance_after_stop` 的指定占位基金，仅在单日亏损或回撤自动停单后保留资金配置买入；人工停单和连续拒单停机继续阻断这类买入，账户停单事实保持锁定。

发送前记录稳定客户订单身份与请求，收到结果后再保存回执。若发送结果未知，该身份持续阻断重发，并锁定账户；普通恢复命令不能抹除未知发送记录。实际券商核对是后续恢复的前提。

```sh
qrs deployment validate-manifest PATH
qrs deployment register-manifest PATH --name NAME
qrs deployment observe-broker PATH --once
qrs deployment halt ID --reason TEXT
qrs deployment halt ID --reason TEXT --cancel-open-orders --manifest PATH
qrs deployment kill-switch-status ID
qrs deployment resume ID --confirm
```

## Linux 无头 MT5

用户自备终端、Windows Python、官方 MetaTrader5 包、Wine 和 Xvfb。每部署使用独立便携终端目录、Wine 前缀、显示、端口、账户及整数 magic。ops 清单通过 `deployment_manifests` 显式引用部署清单，生成 `deployment_runtime_<id>`；MT5 另生成 `mt5_terminal_<id>` 服务。运行进程在有界启动窗口等待桥接就绪；前缀、显示、端口及同账户 magic 冲突在启动前拒绝。

包装进程持前缀锁，依次启动 Xvfb、`terminal64.exe /portable /config:...` 和桥接脚本，任一子进程退出便回收其他进程。服务遵循 `never_auto_restart_armed`，使用私有环境文件提供桥接令牌，健康探针执行鉴权 `/health`。

桥接仅监听 `127.0.0.1`，所有端点检查 `X-QRS-Bridge-Token`。每次请求核对登录账号与模拟、实盘环境；仓位、委托和交易流水按启动时绑定的 magic 过滤。净额账户核对持仓完整成交归属，并拒绝同标的其他 magic 的仓位或挂单；对冲平仓核对独立票号、方向和手数。

客户端与服务端下单前均重新读取品种规格；服务端另外检查填充位掩码、手数上限、报价时效和终端自动交易权限。只读 INI 使用官方 `[Experts] Enabled=0`、`AllowLiveTrading=0`、`AllowDllImport=0`，并清空自动启动专家与脚本。需要人工启用时，每次包装进程启动清除旧 `qrs-human-arm.json`。

HTTP 读取有限重试。写请求只发送一次；超时后上报 `write_outcome_unknown` 并熔断，禁止自动重连消除未知结果。契约测试使用假官方后端驱动真实 HTTP；实际终端登录、券商连接和真实成交验收按具体部署单独执行。

官方依据：[MT5 启动与 INI 键](https://www.metatrader5.com/en/terminal/help/start_advanced/start)、[MT5 Python 下单接口](https://www.mql5.com/en/docs/python_metatrader5/mt5ordersend_py)、[Alpaca 账户活动分页](https://docs.alpaca.markets/us/reference/getaccountactivities-2)。
