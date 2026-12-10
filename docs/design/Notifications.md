# QRS 通知与飞书提醒系统设计

本文档集中定义 QRS（Quant Research System，量化研究系统）通知子系统的业务逻辑与开发逻辑，作为上游生产、降噪路由、多渠道投递和飞书卡片渲染的统一设计依据。相关前置架构约束见 [Principle.md](../Principle.md) 与 RuntimeOps.md。

## 一、定位与核心边界

通知系统是一条严格单向的副作用投递管道，负责将上游已发生的不可变业务事实（`NotificationEvent`），经单一归口、降噪状态机与声明式路由，送达指定的外部渠道，并保证幂等、限流、准确过期与如实回执。

1. **职责单向隔离**：`notifications/` 内核永不主动连接券商、永不仲裁系统健康、永不计算交易日历、永不反向导入具体策略或券商实现。通知发送失败永不阻塞或拖垮交易主循环。
2. **与四大一级实体对齐**：事件只归属具体的 `Deployment`（`environment=paper|live`）或无部署归属的平台基础设施（`environment=platform`）。新增部署默认自动继承平台通知与路由规则，无需手写逐部署配置。
3. **有效信噪比原则**：每一条送达手机的提醒都必须对应一条值得用户知晓的资金与交易事实，或一个持续存在且明确归口的真实异常。瞬时抖动、暂停部署的调试重启与重复归口告警全部在发件箱入口前消化。

## 二、业务逻辑：提醒分级、静默边界与卡片内容规范

### 1. 四级提醒体系与生命周期策略

系统按资金风险与人工介入紧迫度将全部通知划分为四个级别（`alert_tier`），替代“所有异常平权刷屏”的旧模式：

| 级别 | 名称 | 覆盖事件 | 送达与冷却策略 |
|---|---|---|---|
| `L0` | 资金紧急 | 领域确认的风险停单、未知订单、保护缺口及需介入的停机核对，标明模拟或实盘 | 首次检出立即入队；同事故合并，严重程度升级独立通知 |
| `L1` | 交易与账户事实 | 已确认成交（含暂停后晚到成交）、每日盘前就绪与待检查、每日收盘快报 | 立刻直达，真实成交不因服务晚同步而静默过期 |
| `L2` | 运行与数据退化 | `paper` 活跃模拟部署持续故障、核心数据流水线连续失败、平台共享服务故障、每日看盘快报 | 强防抖与强冷却（同类数据错误 12 小时内只发 1 次） |
| `L3` | 静默入库 | 人工预期暂停后的普通提醒、明确受控停止、短于确认窗口的瞬时重启 | 只记录后台日志与网页状态，不向任何飞书群投递 |

两项明确确认的业务边界：

- **保留每日“盘前已就绪”卡片**：活跃部署在每个交易日开盘前固定推送一条简洁的盘前状态卡（正常发`盘前就绪`，异常发`盘前待检查`），为用户提供开盘前确定性安心确认。
- **按账户责任保留必要通知**：暂停或结束后停止普通运行及周期提醒；已确认成交、风险停单、未知订单、保护缺口及未完成收尾继续通知。路由、取消待发与发送领取使用同一政策。已开始的请求保存实际回执。人工确认消息只确认送达，不解除账户停单。

### 2. 统一四要素卡片语法

所有飞书 2.0 卡片主视图强制只回答四个问题，用户扫一眼即可判断是否需要介入：

1. **谁出事或发生了变动**：使用人类可读的业务简称（如 `趋势跟踪 · 模拟账户`、`A 股看盘`、`前端网页服务`），严禁展示 `deployment_runtime_sample`、`observer_sample` 等内部进程名。
2. **具体发生了什么**：直白给出真实根因或成交明细（如“主进程异常退出：IBKR 端口 4002 连接被拒绝”或“卖出 1 股 KO @ 96.18 USD”），严禁吞掉未匹配报错写成空话“运行检查发现异常”，也严禁把多行 Python 堆栈直接贴入正文（完整堆栈与原始字段统一收纳进底部折叠区）。
3. **资金与交易影响**：明确标出对真实资金与下单门禁的影响（如“实盘下单已暂停”“模拟观察受影响”“仅影响看盘展示，不影响交易”）。
4. **下一步动作**：直接给出行动建议（如“需人工检查 IBKR 登录”“系统自动重试中，暂无需处理”“正常收盘摘要，无需操作”）。

### 3. 四类标准卡片内容规范

全站通知收敛为四类标准卡片，全部时间按工作区 `display_timezone` 展示（默认 `Asia/Shanghai`），资产术语统一使用“标的”（期货名义敞口用“合约／标的”），严禁出现“证券”“股票”硬编码、16 位版本哈希占位与半词硬截断标题：

| 卡片类别 | 标题格式 | 主视图正文与核心指标（最多 4 至 6 格） | 详情按钮目标 |
|---|---|---|---|
| 故障 / 震荡 / 恢复（`health_alert`） | `[实盘故障] 对象简称` / `[数据异常] 对象简称` / `[震荡熔断] 对象简称` / `[已恢复] 对象简称` | 正文写明具体根因、影响范围与建议动作；指标格为影响对象、交易影响/下单门禁、建议动作、开始时间或累计持续时长（震荡熔断与恢复卡附累计故障次数） | 部署页 `/deployments/{id}`、数据页 `/data` 或首页 `/` |
| 成交 / 委托（`order`） | `[成交确认] 标的 · 部署简称（环境）` / `[风控拒单] 标的 · 部署简称（环境）` | 正文一句话写明方向、数量、成交价与名义金额；指标格为标的与方向、成交价与金额、持仓变化、成交时间（若延迟同步则补充延迟分钟数） | 部署页 `/deployments/{id}` |
| 盘前 / 收盘报告（`periodic_report`） | `[盘前就绪] 部署简称（环境）` / `[盘前待检查] 部署简称（环境）` / `[收盘快报] 部署简称（环境）` | 盘前卡展示账户权益、持仓标的数、下单权限、盘前检查结论（删除无信息量的“券商未提供独立可用现金”占位行）；收盘卡展示账户权益、剔除出入金后的今日收益、累计收益、持仓标的数、今日成交笔数及最多 5 行精简持仓表 | 部署页 `/deployments/{id}` |
| 每日看盘（`market_watch`） | `[每日看盘] 市场名称 · MM-DD` | 正文给出当日市场主线摘要（滞后时前置明确滞后声明）；指标格直接展示该市场最核心的 3 至 4 个指数或品种涨跌幅，移除版本哈希与前一交易日占位，下方保留最多 5 行收盘变化表 | 看盘页 `/market-watch?market={key}` |

### 涨跌配色与状态色

飞书金融指标遵循工作区 `market_color_convention`（`green_up` 默认绿涨红跌，`red_up` 红涨绿跌），与网页读取同一存储根目录的 `preferences.json`。`build_worker(settings)` 向 `FeishuWebhookAdapter` 注入只读回调，每次实际发送前重新读取；工作区修改偏好后，已有发送器直接生效。文件缺失采用默认值，损坏或未知枚举明确报错，禁止吞错后发送默认配色。

`render_pages(event, market_color_convention=...)` 与 `metric_column` 显式接收偏好，保持纯渲染。着色仅作用于看盘顶部核心指数／品种涨跌，以及收盘报告的剔除出入金后的今日收益、累计收益率、净资产增减和累计损益；同时支持数值和已有带单位文本，零值与缺失保持中性。权益、持仓数量、时刻和状态不染方向色；故障、恢复、成交、风控拒单及盘前检查的卡片头色保持固定。

飞书 2.0 表格继续使用 `data_type="text"`，单元格保持纯文本，颜色标签只进入支持富文本的顶部指标。离线预览红涨绿跌使用 `qrs notifications preview --event-file EVENT.json --output OUTPUT --market-color red_up`，绿涨红跌使用 `green_up`；预览不发送消息，也不写投递记录。公网读者的个人浏览偏好不进入飞书渲染。

## 三、开发逻辑：单一归口、降噪状态机与多渠道架构

### 1. 整体数据流

```mermaid
flowchart LR
    subgraph Producers["上游生产者（单一归口）"]
        P1["DeploymentEventProducer\n成交、委托、盘前与收盘"]
        P2["HealthProbe\n部署健康 + 归属进程根因 + 降噪状态机"]
        P3["Ops Supervisor\n仅限无 deployment_id 的平台共享服务"]
        P4["Data Pipeline & MarketWatch\n数据连续失败冷却 + 每日看盘"]
    end

    subgraph Core["通知内核（notifications/，零业务导入）"]
        E["NotificationEvent\n不可变事实 + alert_tier + incident_id"]
        R["Declarative Router\n按环境/部署/类别/级别匹配多 Webhook"]
        DB["SQLite Outbox (notifications.db)\nevents + deliveries + 唯一去重约束"]
        W["NotificationWorker\n单进程租约投递、限流与过期清理"]
    end

    subgraph Channels["渠道适配层"]
        C1["FeishuWebhookAdapter\n四要素卡片 2.0 渲染"]
        C2["扩展多群 Webhook"]
    end

    P1 & P2 & P3 & P4 --> E --> R --> DB --> W --> C1 & C2
```

### 2. 单一归口协议（消灭双发与跨部署扇出）

1. **进程归属声明**：`ops/contracts.py` 的 `ServiceSpec` 新增两个可选字段：`display_name: str | None`（人类可读中文名）与 `deployment_id: str | None`（所属部署标识），在 `workspace/configs/ops/services.yaml` 中显式填写。
2. **部署进程归部署报**：凡声明了 `deployment_id` 的服务（如 `deployment_runtime_sample`、`gateway_sample`），`ops/notifications.py` 不再单独发射平台故障卡。其运行状态与日志末行关键异常统一由 `HealthProbe` 读取 `ops.db` 及 `.runtime/logs/<service_id>.log` 合并到对应部署的单条健康事件中。
3. **平台服务归平台报**：仅无 `deployment_id` 的共享服务（`web_api`、`web_frontend`、`public_tunnel`、`platform_maintenance`）由 `ops/notifications.py` 按 `display_name` 发射平台事件。`HealthProbe` 停止把 `notification_sender` 心跳超时附加到各个部署，避免单点平台抖动向全部部署扇出。
4. **正常停机不告警**：由显式运维命令触发的受控停止（`desired_state="stopped"`）不进入普通故障边沿；预期运行的进程即使退出码为 0 也须检查。 运行器因异常自行暂停部署时，预期运行的进程故障仍按 L2 报告，使用 `runtime` 开关；资金紧急使用 `risk` 开关，二者与生命周期责任分别表达。

### 3. 告警降噪状态机（Debounce + Recovery Soak + Flap Suppression）

`HealthProbe` 为每个部署维护持久化的降噪状态（保存在 `storage/health_probes/<deployment_id>.json`），彻底消除瞬时抖动与重启循环轰炸：

```mermaid
stateDiagram-v2
    [*] --> healthy
    healthy --> suspecting : "首次检出异常（记录 started_at，不发通知）"
    suspecting --> healthy : "60 秒内自愈（零通知）"
    suspecting --> open : "异常持续满 60 秒（分配 incident_id，发 1 条故障卡）"
    open --> recovering : "异常消失（记录 recovered_at，等待稳定）"
    recovering --> open : "120 秒内复发（保持同一 incident_id，不重复发）"
    recovering --> healthy : "稳定满 120 秒（发 1 条恢复总结卡）"
    open --> flapping : "30 分钟内同类事故累计 >= 2 次（发 1 条震荡熔断卡）"
    flapping --> recovering : "异常消失（进入 120 秒恢复稳定期）"
    recovering --> flapping : "120 秒内再次复发（静默保持熔断）"
```

关键实现约束：

- **持久投影与纯转换**：`notifications/incidents.py` 只推进状态，不读取业务来源或发送渠道；部署生产者保存到 `storage/health_probes/`，平台生产者保存到 `.runtime/notification-incidents/`，每轮服务清单与运行表按批次读取后共享。
- **稳定事故去重键**：同一次未关闭事故固定使用 `incident_id`（如 `health:{deployment_id}:{incident_seq}:open` / `:flapping` / `:recovered`），状态机未完整走回 `healthy` 前绝不生成新一轮故障卡。
- **数据流水线冷却**：`data/pipelines/pipeline_worker.py` 对同一 `pipeline_id` 在同一交易目标日及同类错误签名下，12 小时内只发射 1 次连续失败告警；时间桶去重之外还检查滚动 12 小时记录，跨桶重试继续受冷却约束；异常摘要提取单行结构化结论，将多行 Python traceback 移入 `metadata.traceback`（仅在折叠区可见）。
- **执行确认宽限合并**：原有的 30 秒 `execution_unconfirmed` 特判直接统一收敛到上述 60 秒 `suspecting` 通用确认期，减少状态分支。

### 4. 时效口径与可靠性不变量

1. **真实成交按入队时刻计算过期**：`DeploymentEventProducer` 为 `order` 事件设置 `expires_at = observed_at + timedelta(hours=24)`（其中 `observed_at` 为平台观测入队时刻），事件 `created_at` 与卡片展示字段如实保留券商 `broker_at`；当同步延迟超过 10 分钟时在正文明确注明延迟时长，确保真实成交永不因服务晚同步而静默丢弃；活动部署健康异常期间仍消费真实成交、盘前检查及收盘事实，暂停与结束继续保留已确认成交及账户安全事实。
2. **周期报告按交易窗口过期**：`periodic_report` 的 `premarket` 保持开盘前过期，`close` 保持收盘窗口后过期，`market_watch` 保持生成后 24 小时过期。
3. **超时不盲目重发**：单向 Webhook 遇到网络超时仍标记为 `unknown`，等待人工核对或升级为飞书应用 API 后通过幂等 `uuid` 消除未知态。

### 5. 多飞书 Webhook 路由架构（默认单群，零代码扩多群）

`workspace/configs/notifications/channels.yaml` 与 `routes.yaml` 已支持登记任意多个飞书 Webhook 渠道（各自绑定独立环境变量 `webhook_env` 与 `secret_env`）。本次在 `RouteRule` 中增补可选的 `alert_tier` 匹配字段并统一修复 `silent_when_paused`：

- **默认现状（单群省事模式）**：`channels.yaml` 仅启用 `feishu-default`，`routes.yaml` 将全部 `L0/L1/L2` 事件路由到 `feishu-default`，`silent_when_paused: true` 停止普通提醒；明确标记 `account_responsibility` 的成交和安全事实继续投递。
- **未来零代码分群**：只需在 `channels.yaml` 追加第二个渠道（如 `feishu-ops` 绑定 `FEISHU_OPS_WEBHOOK`），并在 `routes.yaml` 按 `alert_tier: [L0, L1] -> [feishu-default]` 与 `alert_tier: [L2] -> [feishu-ops]` 配置两行规则，即可把核心交易告警与看盘运维提醒拆分到不同群组，全程零代码修改。


## 工作区配置、来源进度与独立发送

本节为 2026-12-10 实施合同；公共与现场验收分别记录于对应计划。`configs/notifications/settings.yaml` 明确总开关、展示地址、时区及默认订阅。新工作区默认 `enabled: false`，无需渠道凭据。启用后配置缺失或损坏须显式失败；通知故障单独记录，维护调度和交易事实保存继续运行。

`defaults` 包含 `enabled`、`fills`、`risk`、`runtime`、`premarket`、`close` 与可选 `report_extension`。每个部署自动继承默认值，通过部署 `metadata.notifications` 声明初始覆盖，或通过工作区 `deployments.<部署标识>` 热更新覆盖；新增部署不需要再填通知名单。平台数据、看盘和服务通知使用工作区类别开关。渠道选择继续由 `channels.yaml` / `routes.yaml` 决定。未配置 `site_url` 时省略跳转。

领域生产者只读标准券商账本、已发布观察和账户控制，自动巡查所有登记部署。首次启用先保存历史分界和来源身份：普通首次运行取已观察到的启用配置时刻，显式迁移使用所声明的切换时刻；单部署再取登记时刻的较晚者。启用前发生的历史成交不因晚导入而群发，启用后的首笔成交即使早于首次巡查也必须恢复；暂停后的晚到成交及已关联成交的费用继续处理。官方资料仅有日期时保留日期精度，不猜测日内时刻。先冻结待发事件，再写发件箱，最后推进游标；中断重启恢复原文。账户范围成交身份跨发布去重，官方报表与原生来源关联，不创建第二份交易账本。迟到费用单独更新，保留原成交及费用来源。

周期调度独立于成交数量，使用部署真实交易日历的开收盘时间。盘前在开盘前 30 分钟生成，开盘失效；收盘后 5 分钟开始等待完整账户事实，窗口结束记录漏报；官方日终报表按实际到达触发并标记延迟。收益使用网页相同的标准绩效层，证据不足保留未知。工作区摘要通过正式登记的 `report` 扩展快照加载，冻结版本摘要与输出；扩展只能追加摘要，错误单独可见，不能覆盖公共资金事实或发送网络消息。

发送器使用独立受监督的 `qrs notifications serve`，维护进程只生产事实。每渠道最多一个在途请求，渠道并行且各有超时；同渠道每三条紧急消息至少给一条普通消息发送机会。轮询 250 毫秒，渠道正常时紧急消息无需等待 60 秒确认期，实际送达仍受渠道限流与在途请求约束。租约到期转 `unknown`，不得自动重发；原错误、人工确认及回执始终保留。

查询分别显示配置启用、应有生产者、来源游标、发送心跳、积压、当前错误和历史未知回执。生产者从未启动也算缺失。无匹配渠道、用户关闭、生命周期抑制、过期及取消均可查。普通查询只读标准索引；旧目录通过显式一次性转换导入只读历史，转换记录永不进入发送队列。


部署覆盖示例：`metadata: {notifications: {premarket: false, close: true}}` 仅关闭该部署的盘前推送，成交与风险仍继承工作区。关闭某类推送必须使用对应订阅开关；已启用的成交或资金风险没有路由目标时明确报配置错误。启用通知后，运维清单解析会自动加入尚未配置的独立发送服务；只有显式 `ops up` 才启动新服务。


二版通知索引使用 SQLite `application_id=1364341554` 标记，原事件／回执表的 `user_version=1` 保持不变。显式迁移增加路由决策、公平调度及只读内容投影表，不改变旧表和回执；活动冻结进程中的既有平台事件生产者仍可追加相同合同。当前代码只接受二版标记，新库直接建立完整索引，未迁移的旧库明确拒绝写入。运行中的管家在其下一次正常重启加载最新共享服务告警代码，无需为本次通知交接重启交易进程。


已登记部署的推送开关可直接写在同一设置文件，例如 `deployments: {sample-paper: {fills: true, premarket: false, close: true}}`。工作区覆盖优先于部署初始值，无需改发布清单或冻结交易代码。每轮消费及每次发送前重读有效开关，关闭后的未发送消息保留取消原因和原事实；已经开始的网络请求保留实际回执。未登记的部署覆盖项明确报错。

旧冻结报告的 `trading_id` 仅由显式 `qrs notifications index-content` 转换工具识别，在 `content_projections` 旁表保存现行展示及来源摘要；普通查询读取投影，不再解释旧字段或扫描旧目录。原事件、路由、传输及人工确认始终保持原文。`index-archive` 负责旧目录首次入索引，转换后再次运行须与原件摘要一致。

`produce` 用于维护服务停止时的单轮验收，与常驻维护共享排他锁；常驻运行时使用 `status` 核对进度，避免并发推进来源游标。
