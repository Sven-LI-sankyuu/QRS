---
name: qrs-deployment
description: QRS 持续模拟与实盘部署规程：管理 Deployment、Release、下单授权、账户事实、必要进程及故障恢复。适用于策略上线、运行维护、券商对账与告警诊断；历史回测交给 qrs-workflow。
---

# QRS 部署与运行运维合规规程

先确认工作区、账户环境、现行发布和已有交易授权，再按 [BrokerDeployment.md](../../../docs/design/BrokerDeployment.md) 核对发送权与恢复条件。策略或引擎接入读 [StrategyCoreParity.md](../../../docs/design/StrategyCoreParity.md)，流水与收益核对读 AccountStatements.md。VN.py 是主交易框架；其原生事件和订单管理与 QRS 的持久账户控制共同构成部署路径，原生引擎启动成功只证明装配完成。

本技能属于 **`qrs-*` 平台合规层**，负责统一约束模拟交易（`paper`）与实盘交易（`live`）的部署发版、资金安全闸门、进程运维、券商对账与告警排查（严格执行）。开展研究与回测遵循 `$qrs-workflow`；修改平台核心代码、接口或前端页面须获得明确授权并遵循 `$qrs-development`。

Deployment 管理持续运行，历史回测归 Experiment；本地模拟与券商 paper 账户均可用于持续部署，其事实来源分别为模拟模型与外部回报。用户专属输入和钩子随工作区插件或 Release 管理，通用调度和状态归部署领域，账户与订单接入归 `brokers/`。具体目录分层与归档规则遵循 `$qrs-development`；执行前核对当前 CLI 和实际服务配置，不恢复旧 `trading/` 运行器或临时脚本链路。

MT5 原生发布先用 `qrs strategy register-mt5 REGISTRATION INSTALLATION` 在空目录受控编译并冻结实际输入、工具和原生产物。在交易结果未知时停单，通过 `qrs deployment reconcile-submission 只读清单 客户订单身份` 核对原单。保留原始账本、客户端身份和平台/券商回执，四个查询都没有记录时仍须保持停单。

主回测与实盘引擎采用 VN.py，优先复用其同策略双端运行；现有部署按能力核验和账户交接切换，不能仅因主路线变更重启或替换活动发布。MT5 原生程序可绕过 VN.py，由正式原生运行适配落实账户授权、风险、停单、状态恢复及标准事实，不强制经 Python 重发每笔订单；该控制能力须独立验证，结果导入或 Python 桥接不能代替。专属定制归 `workspace/extensions/<用途>/` 并随 Release 冻结，旧实现先原样归档，现行入口不保留兼容分支。

在用户工作区修改部署方案；发布核对实际源码、依赖、方案与冻结回执，可按需做本地提交。账户发送权先显式认领，切换发布核对在途订单、检查点与既有授权；切分支只改变编辑材料。交接命令见 docs/design/BrokerDeployment.md。

按 [Principle.md 的贡献边界](../../../docs/Principle.md#平台与工作区的贡献边界) 区分用户配置与平台机制：资金比例、候选池、交易窗口及本机接入留在工作区；券商协议、共同风控和恢复缺陷按已有平台开发授权修复。扩展通过公开合同管理输入和策略状态，事件去重、检查点持久化、发送权、停单和未知动作核对由平台合同与所选运行适配落实；不得自行修改适配器内部连接或绕过账户控制。Python 路径继续使用统一订单会话，原生路径声明同等责任及证据。

部署沿用研究中的决策、参数含义与状态转换。按 [StrategyCoreParity.md](../../../docs/design/StrategyCoreParity.md) 核对源码与参数差异，并用相同可知输入、时间和账户反馈比较代表路径；新增部署钩子不能另写入场、定仓或退出规则。只完成工程买卖或单边适配时保留研究与恢复缺口，不声明回测和部署一致，也不据此扩大交易授权。

账户停单、恢复和其他交易操作走 CLI。网页用于核对事实，异常提示不授予执行权限。

## 一、部署上线与发版硬规程（`Strategy -> Release -> Deployment`）

1. **显式创建与不可变身份**：通过 `qrs deployment create` 创建默认处于 `paused` 状态的 `Deployment`，绑定已注册的 `strategy_id`、核验过的账户摘要（`account_digest`）与 `environment=paper|live`。实盘报表观察同样必须绑定正式策略，观察占位声明空执行模式；模拟观察可省略策略。存量报表观察经 `qrs deployment bind-strategy` 核对账户后补绑，保留原登记、历史事实及停单状态。账户与环境身份创建后不可静默更改；同一未结束真实账户保持排他。
2. **独立发版冻结（`Release`）**：通过 `qrs deployment prepare-release` 冻结部署专属源码、必要资源、依赖、参数和适配入口，默认关闭下单权限且不自动启动服务。修改规则、参数或风控阈值通过新 Release 生效，切换前说明与现行发布的差异。恢复目标必须符合现行架构，失败保持停单，不自动回退归档运行器；沿用用户已有明确授权，不因内部实现选择反复申请许可。
3. **下单安全闸门（`execution_gate`）**：进程拉起、服务重启与 `lifecycle=active` 均不自动解锁实盘下单授权。有状态交易服务（`tier=trading_stateful`）严格遵守 `never_auto_restart_armed`：一旦进程异常退出进入 `crashed_locked`，必须先查清 `.runtime/logs/<service_id>.log` 根因并核对券商持仓与未结委托，待人工确认后再执行 `qrs ops restart` 或恢复下单权限。
4. **生命周期启停边界**：通过 `qrs deployment set-state` 切换 `active` / `paused` / `ended`。部署暂停或结束后停止普通运行及周期提醒；已确认成交、未知订单、风险停单、保护缺口和未完成账户责任继续通知，按 `docs/design/Notifications.md` 核对。 显式声明 `observation_release` 且要求继续运行的独立观察仍按 L2 运行订阅核对。停用观察只结束对应提醒。核对 `qrs ops status`、`qrs deployment view`、冻结发布登记、服务实际加载的代码与账户库时间，分别记录交易、观察、管家、维护、通知、接口及网页版本。仅已核实且关闭发送、无未知写入的持续只读连接可有限重试。完整快照、历史核清和交易授权须分别验收。

MT5 模拟部署先在只读终端核对服务器、模拟账户身份、原生仓位模式及整账户敞口。按实际合约乘数和直接外汇对计算最小一手或最小分数手的基币名义金额，保存新鲜报价与适用时钟区间。将模型摘要写入发布清单，分别验收真实账户观察与自然开平仓。

首次可能下单前，按 [StrategyCoreParity.md](../../../docs/design/StrategyCoreParity.md) 核验策略、所选引擎和券商的必要能力组合，覆盖入场之后的保护、撤改、终态查询和恢复需求。缺少必需能力时保持零新增订单；只读观察按自身需要核验。具体业务规则留在工作区，公共能力核验由平台承担。

停止和恢复按金融事实验收：停止时核对普通挂单、晚到成交与剩余仓位保护，跨日恢复时核对券商查询覆盖区间和本地已保存事实。线程退出、停单标记和空订单列表各自只说明一部分状态；未完成核对继续记录缺口，不能通过把历史查询起点推进到今天来丢弃尚未核对的成交或费用。真实模拟账户的自然交易及恢复单独验收，离线案例通过不扩大现有交易授权。

原生部署退出后核对 `vnpy_shutdown`，正式停机应为 `verified` 且账户保持 `halted`。若为 `pending`，先核对原票以及归属成交，按原发布的停机合同完成收尾，账户全程保持停单。启动策略不能当作只读核对。IBKR 跨日交接还要检查账户交易日时区、同账户 Flex 报表时区与逐笔覆盖区间，具体配置见 [BrokerDeployment.md](../../../docs/design/BrokerDeployment.md)。

## 二、最简进程拓扑与运维操作（`qrs ops`）

1. **按需要装配进程**：API、前端、可选公开入口及维护任务使用当前受管服务配置，固定服务数量不作为架构要求。持续部署由统一运行管理装配所选 VN.py、Python 或原生终端进程，协议需要时另设网关或桥接，本地模拟无需网关。仅消费官方日终报表的观察任务使用维护调度，按来源日历和账户配置同步。同账户最终下单保持单一负责人，禁止每个策略独立写同一账户。
2. **统一管家启停**：常驻服务的查态、拉起、停止与熔断复位统一通过 `qrs ops status / up / down / restart` 完成，不另起脚本监管链路。新增服务在当前工作区受管清单中填写中文 `display_name`，归属具体部署时声明 `deployment_id`，由统一进程健康入口核验；部署业务状态仍由部署领域投影。

旧部署优先归档，架构重写仅恢复选定代表，测试完成不会自动恢复其现网服务。实际账户交接前核对持仓、挂单、现金、风险基准与停单状态，禁止因新建 Release 重置账面基线；归档旧项无需保持可由新系统启动。

## 三、权威对账、数据刷新与告警排查

1. **账户事实按来源核对**：外部账户以对应券商回报与官方流水为准，例如 IBKR Flex、MT5 成交历史、Alpaca 账户活动；本地模拟以明确的撮合、费用和账务模型产出事实。禁止篡改原始快照、事件账本或已导入原件，禁止常驻手工估算替代权威流水。未知提交、部分成交、迟到费用和重复回报按正式账户合同处理，不能通过重发或补零消除未知。
2. **通知分级与未知投递核对。** 分级、确认窗口和降噪规则见[通知设计](../../../docs/design/Notifications.md)。资金紧急事件不等待普通故障确认窗口。先查 `qrs notifications status` 与 `qrs notifications list`。单向推送超时导致投递结果为 `unknown` 时，先在飞书群核对原消息，再决定 `qrs notifications ack` 或 `retry`，严禁盲目重发。
3. **数据刷新边界核查**：查看 `/deployments/$deploymentId` 顶部身份条即可区分 `实时观察` 与 `官方日终报表（含下次同步时刻）`。排查数据滞后时按 `docs/design/DataFeed.md` 区分研究用 `DataFeed`（严格防历史篡改拦截）与只读展示/基准源（上游微调留痕自动重建）。
4. **交付附带直达链接**：从实际访问站点或当前受管服务配置取得前端地址，给出 `/deployments/<deployment_id>` 的完整链接并核对页面中的状态、账户和 Release；不猜测默认端口或恢复旧配置别名。

## 四、快速命令参考

```sh
# 1. 部署列表、状态视图与生命周期管理
qrs deployment list
qrs deployment view DEPLOYMENT_ID
qrs deployment set-state DEPLOYMENT_ID paused --reason "..."

# 2. 进程总览与受控启停（有状态服务先强制停单）
qrs ops status
qrs ops restart SERVICE_ID
qrs ops up SERVICE_ID
qrs ops down SERVICE_ID

# 3. 冻结发布与账户观察
qrs deployment prepare-release MANIFEST DESTINATION
qrs deployment observe-release DESTINATION SHA256 --once

# 启动策略可能下单，仅限已获授权的执行任务，禁止用于只读排障
qrs deployment run-release DESTINATION SHA256 --confirm < EVENTS.ndjson

# 4. 通知发件箱状态、历史核对与人工确认
qrs notifications status
qrs notifications list
qrs notifications ack DELIVERY_ID --by REVIEWER
```

详细架构与运行合同见 `docs/Principle.md`、`docs/design/RuntimeOps.md`、`docs/design/BrokerDeployment.md`、`docs/design/AccountStatements.md` 与 `docs/design/Notifications.md`。

通知自动覆盖所有登记部署，默认订阅来自工作区 `configs/notifications/settings.yaml`，部署仅覆盖参数开关。生产、发送、渠道确认和交易控制分别核对；发送器停摆不能仅依靠同一个发送器对外报警。
