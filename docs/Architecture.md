# QRS 系统架构

**QRS**（*Quant Research System*）是一套面向人类研究者与 Agent 协作的多市场量化研究与持续交易工作区。系统抛弃含糊的 Alpha 架构层，将量化研究收敛为 **Factor（因子研究）** 与 **Strategy（策略研究）** 两个正交模块，以冻结合同保障回测可复现，以工件事实保障账本可对平，以控制与观察分离保障运行可审计。

品牌文案与标志以 `design/Branding.md` 为准；新公开发行的 Python 包名与导入名统一为 `qrs`，安装分发名为 `qrs-sven`。主工作区同步使用 `qrs`，不提供旧包名别名；历史实验和已冻结发布原件保持不变，冻结研究只在对应源码中执行。旧交易已按用户要求停用，新架构验证完成后再创建发布。现行入口使用 `qrs` 与 `QRS_*` 环境变量。旧程序与冻结合同通过原始提交和发布工件归档。

本文把 [Principle.md](Principle.md) 的长期原则落实为模块边界、数据结构、依赖方向和关键流程，专题设计见 Strategy.md、Factor.md、Combination.md 与 Frontend.md。实施、迁移与验收记录由 因子研究计划 和相关计划维护，本文中的结构描述不表示能力已上线。

## 系统上下文

系统采用 Monorepo（单一代码仓库）管理后端、前端、策略与文档。CLI 是研究与交易控制入口，Web 主要负责浏览，FastAPI 提供查询及已有冷态回测的受限恢复接口。VN.py、MT5 和 QRS 回放发布标准回测事实，查询按运行身份读取，纯因子研究直接执行冻结因子实例与评价；策略可另行声明自身研究输出。

引擎选型以 VN.py 为主：交易策略默认复用其回测与实盘引擎，QRS 装配工作区、冻结发布、账户控制及事实适配，同一部署只启用一套策略驱动与发送链。MT5 原生程序可直接连接自身测试器和终端，Python 的 MT5 桥接与原生部署控制分别声明能力。离线对照回放位于测试夹具。纯因子研究独立选择计算后端。

```mermaid
flowchart TD
    U[Human / Agent] --> CLI[CLI 控制面]
    CLI --> APP[应用服务]
    APP --> EXP[实验系统]
    APP --> STR[策略系统]
    EXP --> RUN[运行编排]
    STR --> RUN
    MD[版本化市场与研究数据] --> RUN
    MD --> FAC[Factor：完整来源引擎 / 既有外部适配] --> RUN
    RUN --> RE[纯研究计算与评价]
    RUN --> PORT[交易目标与账户约束]
    PORT --> VNA[VN.py Adapter]
    VNA --> BT[Backtest]
    PORT --> DEP[Deployment / 冻结 Release]
    DEP --> PT[账户会话] --> IBKR[模拟账户或外部券商]
    RE --> ART[Experiment Packages]
    BT --> ART
    PT --> TS[部署事件与账户观察]
    ART --> Q[Query Service]
    REG[Registry] --> Q
    TS --> Q
    Q --> CLI
    Q --> API[FastAPI 查询接口]
    API --> FE[Web 数据浏览平台]
    FE --> RESTORE[受限冷态恢复服务]
    RESTORE --> RUN
```

系统边界之外包括行情与基础数据供应商、IBKR、VN.py Gateway、用户身份系统和部署基础设施。外部能力通过明确适配器接入；IBKR 已确定为实盘券商，TWS 或 IB Gateway 的部署、账户与连接参数在 Paper/Live 验收阶段冻结。

## 领域对象与身份

四个一级对象为 Factor、Strategy、Experiment、Deployment。系统不增设独立指标领域实体，也不引入 Pine Script 运行时；策略复盘 K 线指标图层复用策略冻结绘图序列、受控内置纯计算参考与工作区已有 Factor 只读结果。Run 保存一次实验执行，Release 标识一个部署的冻结版本。部署登记独立记录环境、账户与策略。部署网页在本机和公开入口均只读。CLI 操作账户停单与恢复，已保存的报告和账户审计通过只读查询访问。执行权限由冻结的 ExecutionPolicy 授予，账户停单与单写者约束在每次发送前生效。

复盘的三类查询共用运行或部署的冻结身份。走势只读取所选标的，实仓按快照核对分母，图层读取冻结决策、内置纯计算或已发布原值。查询过程不执行工作区代码。

### Strategy

Strategy 由稳定描述和代码实现组成。最低合同如下：

| 字段 | 含义 |
|---|---|
| `strategy_id` | 永久、唯一、适合 CLI 引用的身份 |
| `name`、`description` | 人类可读名称与研究思想 |
| `strategy_functional_kind`、`strategy_business_family`、`compatibility` | 功能类型、只供检索展示的业务族标签，以及支持的市场、资产类别、频率与运行模式 |
| `data_requirements` | 所需字段、粒度和数据能力 |
| `parameter_schema` | 参数类型、范围、默认值与业务说明 |
| `implementation` | 实现入口及可选的人类可读版本 |
| `backtest_engines` | 策略已实现的引擎集合。实验冻结一个选项，完成后从标准结果查询实际执行来源 |

策略注册表以显式、缓存的工厂按 `strategy_id` 加载描述与实现；帮助与查询入口不提前导入未使用的策略和数值优化依赖。参数模型使用 Pydantic 进行严格校验，未知字段和非法范围在创建 Run 前失败。公共 `validate_parameter_descriptions` 检查参数及领域拥有的嵌套配置是否有非空字段说明，策略和因子注册表入口调用同一检查。Query Service 原样传递模型生成的 Schema，参数解释由正式模型维护。

`compatibility.modes=[]` 表示纯决策组件尚未开放正式执行，Experiment 注册按现有兼容校验拒绝所有模式。单点核验命令读取已审计来源版本和已确认状态，输出决策及代码、参数、来源身份；不创建 Experiment 或 Run。正式交易能力扩展继续复用 DatasetRef、InstrumentMapping、VN.py 和账户工件。

`StrategyDefinition.description` 继续要求非空文本；新策略按 [Principle](Principle.md) 填写思想与规则依据，既有简短说明允许保留。完整正文经策略详情查询传递，目录和概览从首个非空段落生成展示摘要，无需独立摘要字段。长说明可放在策略模块的多行文本常量中，由注册表引用。

Strategy 的实现单元默认是一个 Python 模块，它可以包含完整的选股、择时、资产配置和交易状态逻辑。公共基类只约束输入、参数、目标输出和工件合同；策略内部的研究方法保持自由。需要复用的 Factor 由独立 `factor` 模块提供，供普通 Strategy、因子评价 Strategy 和组合 Strategy 调用；系统没有独立 Alpha 层，Signal 表示内部记录，Combination 表示策略可自行实现或调用的组合方法，术语边界统一见 [Principle.md](Principle.md)。

### Experiment

Experiment 是注册后不可变的研究合同。`experiment_id` 推荐使用 `exp-<日期>-<简短主题>-<随机后缀>`，随机后缀保证身份不依赖可变业务描述。

冻结合同至少包含：

| 分区 | 内容 |
|---|---|
| 身份 | `experiment_id`、创建时间、创建者或调用来源 |
| 研究问题 | 简短 `hypothesis` 与分段 `description`，后者保存实验动机及参数依据 |
| 策略 | `strategy_id`、代码 revision、可选 strategy version |
| 数据 | `dataset_id`、数据 revision、Universe、区间、频率 |
| 参数 | 一套严格校验的固定参数，独立实验以 group/tags 组织对照 |
| 交易 | 组合、风险、执行、费用与 Competition Policy |
| 评价 | 可选的描述性日期切片、指标、基准及计算口径 |
| 来源 | 创建输入路径与输入内容摘要 |

创建输入可以引用 Strategy Defaults，注册动作必须完成解析、校验和冻结。已注册合同不再读取来源 YAML 获取含义。

实验说明由创建配置进入校验和冻结，最后从实验详情供 CLI 与网页读取。当前合同版本为 3.0。新运行须使用完整合同，历史合同和发布保存在各自的原始版本；重做实验时取得新身份。

长说明只进入实验详情，列表摘要继续使用 `hypothesis`，SQLite 索引结构保持原样。索引重建由冻结文件恢复摘要；说明不进入 `ResolvedRunConfig`，也不影响参数方案和计算结果。

### Run：内部执行事实

Run 对应一次参数组合在一种运行模式下的真实执行，由系统从 Experiment 自动创建，CLI 不提供独立 Run 创建入口。最低合同如下：

| 字段 | 含义 |
|---|---|
| `run_id` | 永久且不复用的运行身份 |
| `experiment_id`、`strategy_id` | 所属实验与实际策略 |
| `mode` | `research`、`backtest`、`paper` 或 `live` |
| `resolved_config` | 经过解析的完整配置，包含本次参数 |
| `code_revision`、`dataset_revision` | 精确代码与数据身份 |
| `environment` | 依赖锁摘要、运行主机信息、时区与随机种子 |
| `lineage` | 可选的来源 Run，例如失败重试或候选策略晋级 |
| `status` | 当前执行状态与各状态时间戳 |
| `artifacts` | 结果文件清单、格式、校验信息与完整性状态 |

Run 的参数属于 `resolved_config.strategy.parameters`。新注册实验只冻结一套参数，批量对照创建多份独立 Experiment 并携带 `group/tags`。Run 用于内部执行和审计，不增加研究导航实体。

## 后端模块边界

| 模块 | 职责与主要入口 |
|---|---|
| `strategy/definition`、`strategy/adapters/vnpy`、`strategy/composition` | 登记策略、提供双端共享的原生薄模板、按约束合成目标；历史推进归实验引擎，持续事件与检查点归部署 |
| `factor/definition`、`factor/library`、`factor/engine`、`factor/evaluation` | 管理公式库、参数和纯计算；单次研究得到的因子值保存在实验内 |
| `experiment/definition`、`experiment/runs`、`experiment/research` | 冻结研究条件，登记实验与运行索引，执行研究、发布工件并管理冷热恢复 |
| `experiment/backtest/engines`、`experiment/artifacts` | VN.py 执行原生回测，MT5 接收测试器原件；选定引擎产生唯一撮合事实，标准包在入库前核对成交、费用和日终权益；旧通用回放只保留测试夹具 |
| `deployment/definition`、`releases`、`runtime`、`controls`、`observation` | 部署登记与业务期间、冻结发布、账户会话、下单授权、已发布事实和健康状态 |
| `brokers` | 券商账户、委托、风险控制及协议适配；本地模拟账户可由实验或持续部署使用 |
| `data` | `research/input.py` 与时点面板准备统一研究输入，`instruments` 与 `universe` 负责标的和交易日历，`sources` 与 `transport` 负责来源及传输，`assets`、`quality`、`pipelines` 与 `research` 分别负责版本、资格、更新和时点读取 |
| `storage`、`analytics` | 源码与插件快照、事务锁和共享数据库连接；收益、回撤、成本等公共计算 |
| 各领域的 `query`、`api`、`cli` | 各领域读取事实并组织投影，HTTP 和命令行装配查询、校验访问范围并返回结果 |
| `notifications`、`ops` | 报告投递及回执；服务进程的启停、监督和故障记录 |

策略按独立决策与组合描述结构，业务主题和执行能力分别登记。实验冻结所选引擎，因子研究直接冻结因子实例；纯账户观察通过部署登记。手工因子按维护集合存放在 `factor/library/classic/`，来源目录和版本资源存放在 `factor/library/catalogs/`。状态和事件是输出语义，注册表显式绑定计算入口。

查询合同由策略、因子、实验及数据各自维护。部署和实验共用市场基准的只读查询，数据索引独立建立。依赖方向从入口指向领域服务和基础设施。领域模型不能导入 CLI、FastAPI、React 或具体 Gateway。API 不调用 CLI，CLI 不调用 HTTP API，二者复用同一应用服务和 Query Service。

兼容边界按 [Principle.md](Principle.md#策略组合与执行各守边界) 的固定名称组织：策略-回测和部署兼容层连接共同策略核心与两种运行环境；部署-券商兼容层在 `brokers/` 内分为券商事实适配层和券商指令适配层，分别转换外部账户事实和平台交易请求。现有 `BrokerAdapter` 与券商实现共同承载两项职责，可共享连接；本地账户存储和公共绩效计算消费标准事实，研究行情接入继续归 `data/`。具体入口与尚待拆分的能力见 [BrokerDeployment.md](design/BrokerDeployment.md#兼容层命名与实现映射)，不因命名新增一级目录或独立服务。

## 独立工作区与公开分发

`qrs init --dir PATH [--with-demo]` 在空目录建立工作区，`QRS_WORKSPACE` 显式绑定配置与存储。`Settings.backend_root` 始终定位实际执行源码，`config_root` 和 `env_path` 定位该工作区；`QRS_STORAGE_ROOT` 可单独覆盖存储。未配置的数据源不初始化外部账户或展示目录，正常 API 启动不要求私有行情。演示只通过正式发布与验账服务保存合成样本。

策略目录与参数说明由注册源码生成 `strategy/definition/catalog.json`，目录保存来源摘要；查询核验摘要后读取描述，执行仍由原工厂显式加载可选依赖。更新注册源码后运行 `python scripts/contracts/export_strategy_catalog.py` 同步派生目录。该文件不增加另一份人工维护的策略定义。

工作区在 `qrs-workspace.json` 的 `entries.strategy`、`entries.factor`、`entries.hook` 下以业务身份声明 `source`，可选 `factory` 和 `files`。单文件和常规包都可登记，本地代码之间使用相对导入，额外模块和资源列入 `files`。显式登记在所属领域的 `registrations/身份/` 发布版本描述并切换当前指针。查询读取记录，可信执行从内容快照载入工厂。查询进程与只读网页始终不导入工作区用户模块、不调用工作区工厂，也不因勾选复盘指标图层启动研究任务；工作区自定义因子只在正式执行环境产出匹配结果后由查询只读读取。编辑后再登记会生成版本，已有实验和部署保留原快照。

本地引擎、协议或运行定制约定放在工作区 `extensions/<用途>/`，原生策略源码归 `strategies/`，部署安排归 `deployments/`。仓库内工作区沿用 `/workspace/` 忽略规则和独立 Git；目录不新增平台一级对象。当前登记类型尚未覆盖通用引擎或券商扩展，按实际需求补最小显式装配合同，复用内容冻结机制，不以扫描整个目录或修改固定券商表作为用户接入流程。归档原件保持独立且不参与插件加载。

外部策略与因子通过 `qrs.strategy_plugins`、`qrs.factor_plugins` 入口登记，`QRS_PLUGIN_PATHS` 可指定已安装包目录。实验的 `source_ref.json` 关联内容寻址插件快照，覆盖源码、包内资源、入口、分发版本与精确依赖条件；运行使用冻结内容，校验失败拒绝执行。Release 将相同插件快照随发布冻结。回测原件转换和标准包验账工具随平台安装，入库技能调用安装包的入口。

公开树由 `release/public-manifest.yaml` 逐文件白名单生成，私有历史不进入公开 Git 对象。导出器记录输入与输出摘要，按分发许可选择公式资源，沿用同一套平台注册与加载代码。机器扫描、来源核验、许可证据与真实只读接口验收分别形成门禁。第三方致谢原文和物料证据同时服务仓库与“设置 → 关于”。自有代码和文档采用 `AGPL-3.0-only`，第三方条款继续独立适用。

`scripts/build-release-sbom.py` 从锁文件和对应版本的安装包生成 `release/sbom.json` 与许可汇编。每个生态内按原始字节合并相同正文，保留各包版本、原文件名和独立摘要。物料清单中引用汇编的 `source` 对应 `release/licenses/index.json` 的键，值为 UTF-8 原始字节的起点和长度。网页按需读取对应汇编，审计按索引还原每个文件，并核对摘要、来源和汇编全文。独立标准条款继续供安装包和网页直接读取。

开发时按变更验证业务结果。提交和推送钩子检查构建输入、仓库边界、常见凭据及基础语法。普通推送只更新指定仓库，远端是否运行工作流由目标仓库设置和事件共同决定。贡献者操作见[贡献指南](../CONTRIBUTING.md)。

公开同步锁定来源提交与经审阅的公开基点。每次同步只导出和审计一次，核对文件、内容摘要与权限，公开内容相同则不新建提交。公开仓的拉取请求和 `main` 推送各执行一套完整验证，覆盖核心测试、最小安装、前端构建与容器、Python 规范和发行输入。官网和正式版本依据实际公开提交的最新完整推送验证放行。推送、验证、上线与发版分别记录。

## 配置体系

配置按以下顺序解析：

```mermaid
flowchart LR
    SD[Strategy Defaults] --> M[严格合并与校验]
    EO[Experiment Overrides] --> M
    PP[Competition Policy] --> M
    M --> EC[Frozen Experiment Contract]
    EC --> X[展开参数组合]
    X --> RC[Resolved Run Config]
```

配置按业务意义分为策略、市场、数据、资产池、组合、风险、执行、成本、评价和运行环境；模式决定必需分区，纯研究不强制交易分区。策略参数支持严格模型校验的嵌套因子、处理、标签及评价配置。合并与参数空间展开规则显式定义，未知键、无效参数、互斥冲突或必填项缺失直接失败。

Competition Policy 在解析阶段参与校验，在组合和执行阶段再次约束真实目标。它不能静默改写策略参数；如果政策需要裁剪仓位或拒绝品种，Run 工件必须记录原目标、最终目标和原因。

Run 的策略、代码和数据 revision 必须来自所属 Experiment 的冻结合同。需要改变其中任一身份时创建新 Experiment；同一 Experiment 内的参数搜索只改变合同已经声明的参数维度。

## 数据架构

数据层以 `Data Source → Dataset → Revision` 管理多个供应商和多套数据。Data Source 登记支持的数据类型、获取操作、增量与研究读取能力；Dataset 表示稳定业务含义；Revision 是不可覆盖的内容快照。行情 revision 记录市场、标的范围、字段、粒度、时区、覆盖和复权口径，宏观与披露 revision 使用对应的主体、期间、单位和发布时间字段；三类都保存三元身份、生成过程和质量报告。

来源获取合同与研究读取合同分开。`data/sources/provider_contracts.py` 定义严格的查询类型、能力目录和分块；`providers.py` 隔离 OpenBB Fetcher 与自定义官方接口，保留完整来源结果并产生按类型检查的表；`provider_transport.py` 管理凭据、工作区共享限流与有限重试；`ingestion.py` 统一恢复、发布、审计和分批读取。旧行情适配器继续服务既有 DatasetRef，新增来源无须实现无业务含义的行情方法。OpenBB 包按可选依赖安装，模型类路径只存在获取边界。

`data/sources/deribit/deribit.py` 接入官方 BTC 当前反向期权链及对冲永续，复用上述来源生命周期。共享报价、交割事实及风险计算位于 `data/instruments/options.py`；来源读取通过 `iter_snapshot_frames` 核对审计身份后转换为共享模型。该来源仅开放当前决策核验，`research_ready=false`，不开放正式行情读取或历史回填；字段及时间规则集中见 来源快照。

来源快照 Schema `provider-snapshot-1.0` 保存完整请求、代码与依赖身份、块清单、来源 JSON 和 Parquet 文件哈希，`capture_level` 区分原始响应与供应商标准化结果。暂存目录位于 Dataset 下的 `.staging/<revision>`，完成块写入 `progress.json`，恢复核对请求、转换身份与哈希；全部完成才原子移动至正式 `revisions/<revision>` 并登记 Registry。来源调用失败保留脱敏诊断，暂存事实不登记为正式 Dataset；索引失败后可按已发布 revision 重登或重建。

FRED 历史研究使用 `fred_history` 与 `data/sources/fred/fred.py`，官方年度版本窗口完整分页，跨窗口持续值合并为原频率版本表；普通 `fred_series` 保持当前快照边界。`audit_snapshot` 对历史表重算并验证日期政策，以 `fred_date_precision_research` 声明研究范围。`read_as_of` 核对精确 revision 与文件哈希后选择可知版本；纯研究的 `auxiliary_fred` 冻结定义和决策时刻，注册、运行均验证，Run 保存 `fred_observations.parquet` 并纳入原 manifest。历史更新默认回看 45 天发布与修订窗口并沿用已审计父事实，每推进 30 天完整核对历史，保存父引用和差异后发布新 revision。`data/research/fred_state.py` 复用历史选择生成原单位状态与同日配对的期限差，`state_policy` 冻结最大年龄与定义；CLI 导出配方、覆盖及状态并断网审计，纯研究 Run 启用后追加 `fred_states.parquet`。研究导出位于来源 revisions 之外，详细定义见 FRED。

显式审计将报告绑定到 manifest 摘要，来源完整性范围用 `scope=provider_snapshot_integrity` 表示，研究资格单列 `research_ready`。`iter_snapshot_frames` 按批读取已审计来源表并附加三元身份，供检查与后续标准化复用；正式行情仍由 `data/assets/store.py` 读取。Alpaca 通过官方 REST 保存 SIP 日线和分钟线、分页响应及显式复权与代码映射日期；`data/sources/alpaca/alpaca_daily.py` 从已审计宽日线确定性生成年度紧凑表、当前资产目录和 Universe 诊断，保留父版本身份并继续标记 `research_ready=false`。Massive 时点参考目录按 XNYS 交易日保存当日活跃代码、证券类型、交易所与 FIGI，用于后续生成有历史有效期的证券主表；来源目录审计与 Universe 资格审计保持分离。Alpaca 两层的详细边界见 Alpaca 数据设计。IBKR 历史分钟来源通过 `data/sources/ibkr/ibkr.py` 复用只读账户连接与官方历史回调，保留 WAP、成交笔数、合约和完成证据；日历覆盖复用已有日内检查，研究资格保持待验收，实时与历史的数据流见 IBKR 数据设计。各来源字段与读取合同见 来源快照设计，宏观与财务历史版本、分钟会话与公司行动，以及实验辅助输入依照 数据体系升级计划 分阶段接入，禁止仅凭来源审计通过就开放正式研究。

数据经过来源适配器、不可变原始 revision 与质量报告，再由标准读取接口供因子、策略和执行使用。Yahoo 原始文件保留供应商压缩 CSV，标准 Bar 确定性生成并保留原始价、来源、复权与公司行动血缘。收益特征使用冻结的复权口径，成交额使用真实成交额或显式原价原量代理；真实执行使用匹配股数及公司行动的交易口径。标准 Bar 覆盖 VN.py 数据字段，标准 Parquet 按复用需求物化，VN.py 数据库仅作运行缓存。

OpenBB 日线复用来源快照生命周期，由 `openbb_daily.py` 核对拆股与分红两份口径、完整交易日历，并确定性生成标准 Bar；`sources/openbb.py` 只放行通过专用审计且显式冻结收盘可用假设的 DatasetRef。因子与 VN.py 回测继续调用同一 `data/assets/store.py`，不直接访问 OpenBB。获取时刻保留为独立血缘，研究审计通过不改变历史发布时间未验证的事实。

比较基准与看盘进入标准 DataFeed；核心基准为 `benchmark.global_core.1d`。目录保存稳定 `benchmark_id`、上游工具和交易日历，来源适配获取原件，`data/pipelines/display_feeds.py` 审阅后发布不可变版本。Query Service 按 Run 日期读取已审计版本，返回收益、回撤、代理代码和 revision，不改写 Run 工件。历史 Dataset 的读取能力与旧维护记录分别保留，新的维护和扩展使用标准源合同，详见 基准设计。

Universe 独立保存候选集合或带有效区间的成员关系，Instrument Mapping 版本化连接供应商 symbol、内部 `instrument_id`、VN.py `vt_symbol` 和 IBKR ConId 或合约描述。跨频动态候选在 Experiment 前由冻结日线生成 Universe revision，再按候选窗口获取分钟线并发布单一派生 Dataset。`CrossFrequencyDatasetRef` 冻结一个派生 revision、跨频合同和要求的质量等级，窄适配器返回经过哈希与行数复核的具名表；静态日线继续使用原有 `DatasetRef`。具体边界见 [标准数据源设计](design/DataFeed.md)。Factor 可以在 Run 内按需计算，也可以发布为派生 Dataset Revision；字段、可用时间、血缘与评价合同统一见 Factor.md。

运行只能通过 Dataset 读取接口获取研究数据，并验证合同要求的 revision、时间范围、字段和 Universe。完整文件哈希与行情质量检查由显式 `data audit` 执行一次并形成质量报告，Experiment 和 Run 读取已通过的报告并核对身份，不在每次运行时重复扫描整个数据集。缺失数据、重复键、异常时区、日历不一致和公司行为处理状态进入质量报告；超过合同允许范围时运行失败。

跨频数据的表名、版本与时间边界可通过工作区 `data_contract` 入口登记。实验只冻结其数据引用选择的合同、策略与依赖。执行时用冻结合同对照不可变版本的文件集合、摘要、覆盖和用途资格。

## 策略到 VN.py 的运行边界

```mermaid
flowchart LR
    D[版本化数据] --> S[普通或组合 Strategy]
    D --> F[可选 Factor 与决策组件] --> S
    S --> RE[纯研究计算与评价] --> AR[Run 工件]
    S --> T[交易目标] --> P[资金合成与账户约束]
    P --> A[VN.py 回测或 QRS 回放] --> O[订单成交与账户事实] --> AR
    P --> B[部署冻结发布] --> C[实时账户事件]
```

Factor 的完整 Alpha101／Alpha158／FactorMiner 目录通过内部 `factor/engine` 执行，标准时点输入经纯计算输出进入已有处理、评价与Run；CPU基础环境无Torch依赖，GPU通过可选扩展显式启用。既有外部适配通过窄接口复用 VN.py Alpha，横截面统计保留 Alphalens Reloaded；自定义公式与可选 Qlib Worker 共用带身份、时间、数值、状态和可用时间的标准研究记录。正式结果保存为项目 Run 工件，不接管 AlphaLab 存储，不引入 Alpha 自带回测引擎。Strategy 声明研究输出或投资目标；Signal 仅作内部记录，交易出口使用带 `decision_at`、`effective_at`、资产和策略身份的目标权重或持仓。研究型组合复用纯决策核心，各组件独立管理预热、时钟与状态，交易执行保持单层 VN.py 生命周期。

通用因子评价 Strategy 在 `research` 模式计算原始、处理及组合数值，按用途评价覆盖、信息系数（Information Coefficient，IC）、分组、风险目标或事件影响，无须生成订单。数据版本、实例参数、可用时间、处理、标签成熟与分段均进入冻结合同；交易回测可以同时声明这些工件。运行服务按策略声明收集输出，禁止按策略名称维护工件白名单。

资产配置方法由 Strategy 调用，账户级 Portfolio 合成各策略目标并保存资金分配与约束调整。权重基数明确为初始本金或决策时权益，总／净敞口、融资和跳空成交规则显式冻结；目标校验唯一键及生效时间。VN.py Adapter 转换标准数据与执行对象，Gateway 回报写入统一交易事实并接受对账。

QRS 回放和部署复用决策驱动、订单检查及账户协议。回放使用独立模拟时钟和账户，持续部署使用实际时钟及明确选定的券商；VN.py 保留原生撮合事实。查询使用已发布证据，纯研究按研究工件验收。

交易 Experiment 冻结 `performance.annual_risk_free_rate` 和 `performance.periods_per_year`：前者默认十进制年化 `0.02`，美股日线每年 252 期，加密日线 365 期，其他市场频率要求显式配置。指标 Schema `1.1` 使用逐日对数收益几何年化，夏普使用 `ln(1 + r_f) / periods_per_year`，各分段口径一致。VN.py 原生统计保留为 `vnpy_annual_return` 与 `vnpy_sharpe_ratio` 供审计，历史结果按其 Schema 解释，不因默认值更新而改写。

## 工件与 Registry

逻辑存储结构如下，具体介质可以变化：

```text
storage/
├── data_sources/<source_id>/datasets/<dataset_id>/revisions/<revision>/...
├── data_feeds/<feed_id>/objects/<sha256>.parquet / revisions/<revision>/manifest.json
├── data_ops.db / data_ops/runs/<data_run_id>/...
├── universes/<universe_id>/revisions/<revision>/...
├── source_snapshots/<source_sha256>/src + pyproject.toml + uv.lock
├── experiments/
│   └── <experiment_id>/
│       ├── experiment.yaml
│       ├── source_ref.json
│       └── runs/
│           └── <run_id>/
│               ├── run.yaml
│               ├── manifest.json
│               └── metrics / equity / positions / orders / trades / signals / weights / factors / benchmark / diagnostics / logs
└── registry/
```

`experiment.yaml` 是冻结合同，`run.yaml` 是最终运行配置与状态事实，`manifest.json` 列出工件类型、相对路径、Schema 版本、行数或大小以及校验摘要。大表使用 Zstandard 压缩的 Parquet，小型合同与清单使用 YAML 或 JSON。因子明细在写入时按各视图声明的查询键稳定排序，Query Service 使用 Arrow 下推筛选并按批跳过分页；精确总行数仍需扫描匹配元数据或数据，不能按常数成本解释。

工件先写入同一存储根下的临时 Run 目录，完整性校验通过后原子提交到最终目录。失败 Run 同样提交 `run.yaml`、日志和已有诊断，但不得生成代表完整成功的 manifest。Registry 支持按策略、实验、市场、频率、状态、日期和指标查找。SQLite Registry 保存版本化 Run 查询投影和 Experiment 摘要；实验注册、Run 登记、完成、失败、冷化和恢复都会先使旧摘要失效，再从冻结事实刷新。列表只读取摘要，详情继续读取冻结合同和必要工件；缺失、过期或重建失败的摘要会明确报错。`registry rebuild` 以 Experiment Packages 为输入恢复全部索引与摘要。Run 发布持有短期发布锁；重建识别中断暂存目录，将未完成执行明确登记失败，并补登记已经原子发布但尚未写入索引的完整结果。

完成时间超过保留期的确定性回测通过 `storage_maintenance` 显式分层：`storage prune` 默认预览温态方案，`--apply --tier warm` 保留 `run.yaml`、原 `manifest.json`、`metrics.json`、`equity.parquet`、`trades.parquet` 及 Registry 指标；`--tier cold` 延续全结果冷却合同。`experiment run` 与 `run-batch` 的 `--artifact-profile compact` 从源头跳过重表写盘，初始为 warm，默认 full 仍完整落盘。状态与运行完成状态正交；温态恢复中或失败时，经过校验的轻核心继续可读，冷态恢复完成前保持不可用。MT5 等外部 raw、部署账本、研究模式和不可验证来源始终豁免。

`source_snapshots` 在跨进程锁内按完整源码、资源、项目声明和 uv.lock 的规范摘要原子发布只读目录；`source_ref.json` 记录 Git 或共享来源及依赖锁摘要，历史内嵌源码沿原摘要校验。`runs/frozen_replay` 在独立子进程执行已验证的冻结源码，Git 提交按需导出到临时目录；依赖锁不匹配明确拒绝。复原保留原 Run 身份和清单，逐项核对所有原摘要；compact 先校验常驻核心再发布重表，首次物化后扩充完整清单。请求先持久化，进程重启后接续；CLI 与 API 使用同一维护服务。`storage_observation` 按六类目录统计文件逻辑字节与分配块，按设备及 inode 去重硬链接，符号链接不跟随；报告同时列出温态与冷态的可回收字节。详细合同见 design/StorageLifecycle.md。

## Query Service、API 与前端

各领域查询从可重建索引读取列表，从合同和已发布工件读取详情。外部账户可以保留逐票据原件，展示时按日期与标的合并实际仓位。摘要与工件冲突会报错，索引由维护入口重建。

`registry.db` 的实验索引保存 `mode/status/source_id/start/end_exclusive` 与独立版本化 `list_json` 轻量目录；完整 `summary_json` 继续服务 CLI 与历史读取。启动迁移和显式重建从冻结合同及完整摘要回填目录，运行提交与摘要刷新同步更新投影；摘要更新会使旧目录版本失效，损坏、缺失或归属矛盾直接报错。目录只保存短假设、少量参数与标的摘要和列表所需指标，不保存执行历史、年度收益或评价切片。合同、Run 与 Dataset 原件保持只读。策略目录通过一条分组 SQL 读取实验数量、最近实验时间与 Run 成败数量，不逐实验查 Run；策略定义按本机登记文件路径、大小及修改身份缓存，文件变化即重新校验，实验进度每次读取。

`GET /api/experiments` 返回 `{items,total,offset,limit,facets}`，默认 50 条、上限 50 条。`mode/strategy_id/status/source_id/functional_kind/business_family/q/start/end_exclusive` 在服务端筛选，日期按半开区间重叠判断，起点须早于结束日；分类多选使用逗号分隔。`sort_by/sort_desc` 使用白名单字段在完整筛选范围排序，空指标排后，并以实验编号稳定消除并列。`facets` 提供当前实验类别的全部策略、来源和状态选项。计数、行与选项在同一读取事务内取得；`q` 检索完整冻结假设，界面只显示其短摘要。策略详情复用轻量目录，完整方案和执行事实仅在实验详情读取。实验详情通过 `factors` 提供按身份去重、稳定排序的当前可访问因子引用（身份、名称），定义已撤下时回到因子库导航；Run 页复用所属实验响应。公开投影只保留有已审阅详情的完整引用集合，名称取公开版本，缺项时返回空数组。`strategy_detail_available` 与部署能力的 `strategy_detail` 共同限定上级策略链接，浏览器无需为导航追加目录请求。历史单方案完成结果读时统一为 `single`，不改变冻结选择合同。

实验目录逐项校验父策略存在，缺失定义保留该行并标记 `missing_strategy`，详情和比较返回明确错误；其余实验和策略可独立浏览。Run、合同和索引的身份冲突仍直接失败。日常结果通过 `/api/experiments/{id}/diagnostics|weights|benchmarks|logs|factors|rehydrate` 读取，`variant` 仅选择所属历史方案；旧 Run API 服务折叠执行审计。恢复接口只接受已冻结方案，不接受正文或新研究参数。

源码开发通过 `qrs api serve --reload` 与 `cd frontend && pnpm dev` 分别启用后端和前端热更新；已构建网页使用 `cd frontend && pnpm start`。两个进程继承同一 `QRS_WORKSPACE`。

FastAPI 提供概览、数据源、资产池、策略、因子详情及研究视图、实验、Run、数据集与交易状态查询；唯一写入例外是已有温态或冷态回测按原合同恢复，不暴露普通创建、启停、部署或下单接口。数值查询使用稳定分页、过滤及同侧排序，注明总行数与抽样规则；汇总使用完整冻结样本，不能使用截断行计算。小规模定义目录允许完整读取后本地排序。

`GET /api/runs/{run_id}/diagnostics?view=account` 只读取 `equity.parquet` 与 `metrics.json`，现场返回初始本金锚定的净／毛账户路径、回撤、主要回撤事件、月度损益和历史日期切片；`trade-performance`、`risk` 与 `trades` 分别在用户展开时读取所需交易生命周期或持仓工件。派生表和分箱不写入 Registry、数据库、Run 目录或 manifest。旧 `/equity` 查询继续兼容现有调用。`GET /api/runs/{run_id}/weights` 支持 `limit/offset` 稳定分页；普通组合策略只在完整权重状态变化时写快照，稀疏日内策略只写发生变化的证券，前端统一按账户日重建并延续状态。历史空工件保持为空，查询不会用实际持仓推测策略权重。

Experiment 结果页承载回测诊断。回测按紧凑实验身份及折叠合同、六项核心指标、统一策略复盘、收益路径、交易表现、风险与执行、交易复盘、折叠冻结策略参数和执行审计排列。回测和部署各自确定运行身份、权限与观察时点，复用 `StrategyPerformance`。领域查询分别核验标的行情、账户权益、持仓和决策流水。前端并行读取可用事实，联动时间范围与所选时点，独立展示各区缺项，温态重明细保留显式恢复入口。因子来源通过已有决策及输入引用追溯。因子统计实验维持独立评价布局。审计区按需复用 Run 日志、解析配置及工件接口，Run 页面继续展示执行身份与时间、日志、解析配置和 manifest，不重复绩效与净值图。累计收益使用冻结初始本金；扣费前路径作为现有收益和回撤图的可选线。分布和交易序列图使用按需加载的模块化 ECharts，金融时间轴继续使用 TradingView，普通聚合固定使用现有表格组件。

数据目录由 `data/query/data_catalog.py` 读取可重建 Dataset 列表投影，`audit_state=pending|passed|failed` 与 `eligibility=none|exploration|research` 分开保存，data_kind 仅表达规范数据形态。历史策略私有类型在读取边界转换，商品看盘显示为 `commodity_bars`。`/api/datasets` 默认返回各数据键最新版本的简表，`all_versions=true` 可查全部版本；精确详情和主体清单仅在抽屉打开时读取。`asset_layer=derived|legacy_slices` 将派生输入与旧来源快照分开，`/api/data-catalog` 继续提供供应商能力和资产池元数据。

`data/assets/feeds.py` 集中登记标准源，Registry 的 `data_feeds`、`feed_revisions` 保存可重建索引；`qrs data import-feeds` 核验并登记磁盘上已按标准分区发布的版本，网页不执行迁移。`feed_sources.py` 核对精确来源、审计与文件摘要，`feed_merge.py` 在同源独占锁内执行四道门禁，以年／月分区复用未变内容，原子提交新 manifest，失败保留逐字段冲突。正式日线研究通过 `DatasetRef.feed_id` 接入既有标准 Bar 与实验注册，历史引用继续走原适配器；来源快照资格不会自动升级。核心基准以 `benchmark_series` 声明复权收盘合同，开高低收原件继续参与历史冲突检查。`/api/data-feeds` 只返回轻量摘要，`/api/data-feeds/{feed_id}` 按需提供版本、运行、分页标的检索与十行样本。

独立 `data_ops.db` 用 `data_pipelines`、`data_runs`、`scheduler_heartbeats` 分别保存定义、执行与心跳。单一 `qrs data maintain-all` 按声明式清单启动到期任务子进程，每 30 秒提交独立心跳；下载子进程使用直连包装器。Yahoo 在工作区明确授权后默认使用现有代理：Chart 会话校验域名、重定向和累计内容字节，OpenBB Yahoo 子进程向自身的获取库传递同一路由；全局代理不改写。接口拒绝、限流和超时按 5 分钟、15 分钟、1 小时、下一纽约盘后退避；审计与配置错误不自动重试。异常和恢复通过统一通知入口记录边沿事件。`/api/data-pipelines`、`/api/data-runs` 和兼容 `/api/data-jobs` 共用 `data/query/data_operations.py`，迁移后不再枚举旧任务目录或读取旧状态文件。后续成功只替代同数据键且已覆盖目标日的失败索引，历史取证保持只读；看盘查询以 `persist=False` 构造视图，普通读取不生成报告或重写质量文件。

目录缓存绑定 manifest 和审计报告的文件身份，身份变化时重新校验。完整数据摘要保留在审计和显式样本核验边界，高频目录查询不重复哈希全部文件。看盘从已审计 Dataset 读取真实覆盖日和品种元数据，目标日未发布时默认展示最近已发布日并声明滞后；覆盖之外的旧归档保持只读兼容，损坏或身份冲突明确失败。

前端保持以下一级导航：

| 页面 | 回答的问题 |
|---|---|
| 概览 | 工作区整体运行和研究概况是什么 |
| 策略库 | 当前已登记了哪些策略，各策略研究到了什么程度 |
| 因子库 | 当前已登记了哪些可复用因子及数据要求 |
| 实验结果 | 当时研究了什么，各参数方案有何差异 |
| 数据 | 系统拥有哪些数据，质量和版本如何 |
| 部署（模拟交易）／部署（实盘交易） | 对应环境的持续账户事实、权限和健康状态是什么 |
| 文档 | 如何理解系统模型、查阅操作流程与开发规范 |

品牌导览使用懒加载路由 `/about`，由左上角 QRS 标志进入；侧边栏“概览”继续指向 `/`，底部“文档”位于“设置”上方。`/docs` 自动进入 `/docs/tldr`，`/docs/$slug` 展示全书索引、当前正文与本页大纲，窄屏索引使用已有 Sheet 抽屉。`start-frontend.sh` 的构建输入指纹包含 `docs/manual/`，正文与目录变化均须重新准备发布。

手册以 `docs/manual/manifest.json` 维护章节标题、卷属与顺序，Markdown 文件名使用稳定 slug。Vite 的 `@manual` 别名与文件访问白名单连接仓库手册目录，`src/lib/docs-loader.ts` 使用 `import.meta.glob('@manual/*.md', { query: '?raw', import: 'default' })` 逐章读取独立异步原文，不增加后端接口。搜索输入非空时才加载其余章节，并与逐章阅读共享缓存；检索、大纲和正文共用语法树标题提取与中英文去重锚点规则。Markdown 使用标准 GFM 渲染，站内链接交给 TanStack Router；Mermaid 仅在图表代码块挂载时动态导入，按当前主题串行生成 SVG，加载与渲染错误直接呈现。手册与图表引擎均不进入业务入口的静态依赖，两种构建使用同一阅读器。

实验结果页以 Experiment 为阅读单位，按模式使用交易或纯研究展示器；历史选择结果与浏览默认均使用中性标记。因子和策略详情共用关联实验表，完整研究结果从实验详情读取。Run 身份、失败和重试进入执行审计入口，普通研究与交易控制从 CLI 进入。

## 统一核心与滚动预测的数据流

`strategy/adapters/vnpy/` 的组合模板由历史引擎和部署共同装配。历史撮合与日结在 `experiment/backtest/engines/vnpy/`，部署的 `deployment/runtime/vnpy/` 将原生订单交给账户会话，并把权威委托与逐笔成交送回模板。账户预算、发送权与未知撤单按券商账户持久化。

`experiment/research/forecasting.py` 管理三段清洗、训练和标准预测输出，`model_artifacts.py` 管理所属 Run 的内容摘要引用与真实可用时刻；组合构建及矩阵估计分别位于 `strategy/composition/cross_sectional.py` 和 `experiment/backtest/screening/cross_sectional.py`。业务、字段与当前能力边界集中见 `design/StrategyCoreParity.md`，不新增一级模型实体。

历史阶段的多因子回放及合成资产会计用例保存在测试夹具中。生产实验从显式登记的引擎读取结果，已冻结的运行和因子工件仍按原身份查询。

多因子代表通过 `strategy/implementations/multi_factor_rank.py` 声明配方、`strategy/composition/factor_rank.py` 计算决策、`strategy/adapters/vnpy/factor_rank.py` 复用原生双端模板；实际原值在历史撮合前装配。结清代表在原 Run 发布前生成 `canonical/` 并独立验账，持续端保存实际上下文、分数、目标与输入身份。公开入口见 `examples/factor_to_deployment/`，全天行情协议与质量合同见 `DataFeed.md`。

## 账户控制与运行安全

账户停单锁按环境和账户摘要共享，本地与公开部署网页只读。CLI 提交停单和恢复，账户账本保存操作者与时间。解除停单锁后仍需运行器原有授权，恢复操作不触发自动下单。冻结 Release、持续部署、模拟券商和真实券商共用领域门禁，具体合同见 [BrokerDeployment.md](design/BrokerDeployment.md) 与 [StrategyCoreParity.md](design/StrategyCoreParity.md)。
