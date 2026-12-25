---
name: qrs-data
description: QRS 数据治理与接入合规规程（严格执行）：规范标准数据源 DataFeed 三层资产模型、声明式传输策略、外部供应商与用户自有数据（CSV/Parquet）接入、动态 PIT 标的池与 PITDataPanel 防泄漏读取，以及 qrs data doctor 故障排查。适用于接入新数据源、导入用户自有行情或成分表、配置调度依赖与排查数据异常。
---

# QRS 数据治理与接入合规规程

本技能属于 `qrs-*` 平台合规层（严格执行）。凡涉及数据源设计、外部供应商接入、用户自有数据导入、动态标的池构建、时点读取或数据异常排查，必须严格遵守以下规程；详细设计契约见 `docs/design/DataFeed.md`，数据源选型、凭据申请分工与本地代理排查见 `references/providers-and-credentials.md`。

数据治理复用当前正式登记、发布与读取入口；供应商获取、传输、资产版本、流水线、时点读取和质量检查按职责分层。策略专属输入在用户工作区或插件，通用运行能力不放入仓库 `scripts/`。执行前核对当前 CLI 与有效合同，迁移期间路径变化不能成为恢复旧模块的理由；新增平台能力按 `$qrs-development` 与已有授权范围处理。

内部数据源的采集、查询映射、专属合同和配置保存在私有接入包或工作区，经通用发布与读取合同接入平台；公开核心不硬编码内部源身份、表结构或凭据名。公开数据源清单只登记获准分发的适配能力，样本数据另核对分发依据；尚缺通用接入能力时明确记录，不能只删除文件而留下断裂调用。

用户接入代码、配方与非秘密配置在工作区 Git 留存，数据与发布资产进入数据池。记录接入实现版本；业务研究始终引用已发布数据。

按 [Principle.md 的贡献边界](../../../docs/Principle.md#平台与工作区的贡献边界) 判断接入归属：公开供应商协议和通用时点读取可以由单个实际需求推动，内部表结构、本机路径及专属特征计算留在工作区。新增公共能力须声明适用市场、频率和口径；当前时点的窗口完整性核验只证明该次消费范围，不能提升整个源的研究资格或授予交易权限。回测与部署共用特征时间规则，不以部署预热为由复制原始数据或加入策略专属审计豁免。

跨频表结构放入工作区 `extensions/`，在 `qrs-workspace.json` 的 `entries.data_contract` 声明工厂，再执行 `qrs workspace register data_contract <合同名>`。登记名称与工厂返回的唯一合同名称相同。核对版本清单、原始可知时间和 `research_ready` 资格，当前成员回放须保留选择偏差。

拉取或导入前先运行 `qrs data status --json`。核对已有源、复权口径、动态标的池、待处理问题和准入缺项。已知标的时直接用 `qrs data status --symbol AAPL --json`，按准确代码查所有已发布版本。以 `symbol_matches` 中标的自己的起止日判断候选范围，结束日不含当天，另查区间内缺口与可知时间。优先复用已满足要求的精确版本，按需补缺。配置齐全不证明已获订阅权限。

## 按需维护的操作顺序

遇到旧数据缺少归属标记，按[旧数据的使用范围迁移](../../../docs/design/DataFeed.md#旧数据的使用范围迁移)自行查证。原范围可核实且能原样保留时直接接续并验收。区分读取和派生，只隔离证据不足的部分，不把技术清单交给用户审批。

先用 `qrs data feeds` 查标准源，`qrs data feeds --contract FEED_ID` 查口径，`qrs source list` 查来源适配能力；三者分别回答标准资产、合同和连接器问题。对本次候选再用 `qrs data source-status FEED_ID` 核对维护决定与本地许可，暂停、退场及无获取权限的来源不推荐新取。陌生来源再查 `references/providers-and-credentials.md`，不能因一个目录未命中就重建接入。

明确本次证券、半开日期窗口、用途与交付截止后，只补缺失的最小可靠单位。已有精确版本满足时零下载、零新增版本；运行实验、打开页面和重放日志均不补数。新增来源默认手动，一次请求不形成长期订阅。持续维护须有明确消费者、范围和停止条件。

快照出现重复记录时，按[发布用途与一致性](../../../docs/design/DataFeed.md#按发布用途核对快照)判断。先核对成员、分页和时间，再按事先声明的必需字段比较。影响不明或影响结果的冲突阻断发布。无关变化留证，不能直接用于新用途。禁止为通过一次采集临时忽略出错字段。

发布后按实际范围回读，核对行数、日期、单位、原件摘要及用途。日线独立块失败时保留已发布块，整次请求仍记失败。未申请的间隔与承诺窗口漏采分别处理，连续研究窗口补齐后才可用。资格跟随实际发布：同值重采保留原资格，异值更正使用新值自己的资格。研究先按决策时刻取值，再核该次资格；无资格新值须拒绝，其他证券仍按各自范围使用。

同值重采保持原可知时间；普通异值更正须有更晚的可用时刻。有证据的时间纠错使用 `qrs data merge FEED --batch FILE --contract FILE --availability-correction '证据说明' --availability-correction-revision REVISION --accept-historical-revision`，只改指定发布，审阅差异并保留旧版。冻结后按决策时刻读取当时发布，收盘假设也不能越过已证实的时间屏障。

收窄证券权限后，目录计数、默认预览和运行记录只显示获准范围；后续追加沿同一授权范围的当前提交继续，池内保留未涉及事实。动态选择、排名和聚合须冻结完整比较范围，包括未入选成员。撤权对直接读取、派生报告和热缓存同时生效；缺少证券列表不能视作获得全量许可。

核对派生父链时保留各输入自己的主体与日期范围。股票代码、公司标识和宏观序列名不能混用；辅助表需要请求起点以前的完整可知历史。当前值已取代的原件与冻结资产保留的前值分别核验，禁止通过换成当前版绕过旧冻结依赖的撤权。

中证价格指数可使用独立命名目录：声明 `price_field: close` 后执行 `qrs market-watch view --session YYYY-MM-DD --dataset DATASET --source csi`，先核对两日价格及准确来源引用。`build` 保存本地报告，`view` 只读；显式选源不改默认流水线。未知量额保持空，收益注明价格指数；采集与读取定义分开，停采后获准冻结数据仍可回读。配置和接口见 `docs/design/BenchmarkLibrary.md`。

故障先按下文体检顺序排查。来源暂停、弃用与退场通过 `qrs data source-decision --help` 登记维护决定，获取、读取和派生许可在工作区分别管理。换供应商建立独立来源并比较重叠样本，禁止静默替换。停止新取后，获准旧版可继续读取；撤权后缓存和冻结引用仍须拒绝。恢复须真实补取原缺失目标并回读，旧失败保留原记录。授权、版本与停用规则集中见 `docs/design/DataFeed.md`。

## 一、三层数据资产模型与分层审计红线

1. **三层资产严格区分**：
   - **层 1 标准数据源（`DataFeed`）**：唯一身份格式为 `<provider>.<topic>.<frequency>[.<adjustment>]`（例如 `alpaca.us_equity.1d.raw`、`sec.us_financial_facts`、`custom_vendor.cn_equity.1d.raw`）。严禁在 `feed_id` 中写入策略名、日期片段、标的数量或验收字样。
   - **层 2 派生输入（`DerivedInput`）**：策略输入、动态标的池与需要跨实验复用的因子值记录父级数据版本及生成代码、参数；因子定义和算法属于因子领域，数值资产复用数据发布机制，策略专属构建代码不进入通用数据核心。
   - **层 3 历史归档**：既有碎片、原件与版本只读保存，现行读取不增加旧格式自动解析或双轨缓存；确需使用的旧资料显式转换为现行合同并记录来源，原件不改写，禁止新增同类历史碎片。
2. **研究源与展示源分层审计边界**：
   - **研究源**（因子计算、回测与训练输入）：坚持单源同口径、零插值、历史重叠冲突硬报 `HISTORICAL_REVISION_CONFLICT` 拦截，以及全版本不可变 SHA-256 分区原子发版。
   - **展示源**（看盘行情与比较基准，如 `benchmark.global_core.1d`、`market_watch.*`、`eastmoney.cn_core.1d`）：支持逐标的水位（`manifest.symbol_freshness`）隔离部分发布；仅当单标的暂缺且在目录 `freshness_lag_sessions` 预算内时保留上一审计历史并继续后台重试，严禁在同一标的序列内无边界拼接两家供应商历史价格。

## 二、用户自有数据接入标准路径（CSV / Parquet）

禁止让策略或实验直接读取散落的本地 CSV/Parquet 文件；用户自有数据必须通过标准门禁入库后按 `feed_id@revision` 只读消费：

1. **导入自有行情、财报、行业或宏观数据**：
   - **登记稳定合同**：通过当前标准数据源登记入口提供 `DataFeedDefinition`，明确 `provider`、`topic`、`data_kind`、`frequency`、`price_adjustment`、`time_basis`、`calendar`、`timezone`、`key_columns`。普通数据导入不直接修改平台内置源名单；当前接口无法登记用户合同的，明确记录能力缺口，不虚构可用入口。开发新适配器时由数据资产层维护相应合同。
   - **强类型与时点规范化**：经 `data/assets/canonical_schema.py` 将输入转为 Parquet 批次：`timestamp` 为带 UTC 时区的纳秒时间戳，`date` 为 `YYYY-MM-DD` 字符串，价格与成交量为 `float64`；每一行必须携带真实可知时刻 `available_at`（财报按申报时间 `reported_at`，行情按收盘发布时刻），禁止把导入时间倒填为历史可知时间。
   - **走四道门禁合并发版**：准备与 `DataFeedDefinition.contract()` 一致的口径 JSON，运行 `qrs data merge <feed_id> --batch BATCH.parquet --contract CONTRACT.json`，依次通过契约核验、历史重叠防篡改、日历与防未来审计及 SHA-256 分区复用发版。
2. **导入自有历史成分表建立动态 PIT 标的池**：
   - 准备含 `symbol`、`entity_id`、`effective_from`（含）、`effective_to`（不含，空值表示至今有效）、`status`（`active | delisted | suspended`）、`delisted_at`、`delisting_return`（未知留空，不得凭空填零）、`source_revision` 列的 CSV 或 Parquet，同一标的区间不可重叠。
   - 运行 `qrs universe build-pit <universe_id> --table FILE` 发布不可变版本（美股亦可由已审计证券主档经 `--security-master-revision REVISION` 构建），随后用 `qrs universe inspect <universe_id>@<revision> --as-of YYYY-MM-DD` 核验。严禁用当前静态成分快照（`current_snapshot`）冒充历史成员。

## 三、外部新供应商接入与传输调度规范

1. **统一声明式传输策略（`data/transport/transport_policy.py`）**：
   - 所有 HTTP 适配器必须通过 `ProviderTransportPolicy` 注册 `allowed_domains`、连接与读取超时、重试退避及跨进程共享令牌桶限速；配置按 `QRS_TRANSPORT_<PROVIDER>` JSON > `configs/data/transport-policy.yaml` > 供应商默认值解析。
   - 代理仅作用于单次供应商会话（`direct` / `env_proxy` / `explicit_proxy` 或命名代理档案），禁止修改进程全局代理，禁止硬编码本机脚本路径；凭据统一由环境变量读取，禁止进入日志或诊断输出。
2. **上游协议归一化与调度依赖 DAG**：
   - 已知上游协议怪癖（如 Yahoo 连续期货跨日结算边界重复行）在适配器内做确定性、可审计归一化，将原始响应与剔除明细写入 `normalization_notes`；遇到实质价格冲突、非法消费字段或缺失证据必须明确报错。
   - 存在先后顺序的定时源在 `DataFeedDefinition.depends_on` 中显式声明上游（排除在 `contract()` 摘要之外），由调度器以 `waiting_dependency` 承接直至上游覆盖同一目标日，避免盘前竞态假失败。

## 四、统一防泄漏读取与运维排查规程

1. **研究读取唯一入口（`PITDataPanel`）**：新因子与策略统一使用 `data/research/pit_panel.py` 的 `PITPanelRequest` 与 `PITDataPanel`，所有输入必须是精确 `id@revision`（拒绝浮动 `latest`），全表受同一 `available_at <= decision_at` 屏障约束，并将 `panel.lineage()` 写入实验冻结清单。
冻结输入由 `data/research/input.py` 与 `PITDataPanel` 共同校验；注册与执行使用同一入口。市场语义读取精确版本 `manifest.json["contract"]`，可编辑目录不覆盖历史。固定研究范围、当前选择回看和历史成员分别声明，成员掩码与观测完整性分别核对。收盘假设保留原发布时间与获取证据，合成输入的决策时刻上界明确标注，晚于决策的依赖不可参与计算；字段定义见 `docs/design/DataFeed.md`。

2. **故障排查标准顺序**：
   - 定时任务先核对数据调度锁、进程身份、心跳、下次到期、上次耗时及下载授权余量。独立观察不负责数据采集。看盘按发布版本、报告生成、入箱与渠道回执逐步定位，同一市场交易日重抓不再群发。
   - 核对数据缺口时回到原来源、目标期和标的范围，逐项确认已审计发布的覆盖。只结清能举证的部分，次日成功、任务停用或报告送达都不能证明旧缺口已补齐。
   - 根据 `issues` 运行 `qrs data doctor --json`（离线排查注册表索引、凭据配置状态、调度器心跳、启用源滞后、展示源 `symbol_freshness`、依赖图与未解决历史冲突）；仅排查网络时使用 `qrs data doctor --online --json` 检查代理与已覆盖来源的域名根路径。字段和网络结果均不证明订阅有效。
   - 遇到 `HISTORICAL_REVISION_CONFLICT` 必须核对结构化新旧值差异并确认上游修订原因后，再显式传 `--accept-historical-revision` 发布带变更留痕的新版本，严禁静默覆盖历史。
   - 无外部密钥开发与回归测试统一使用 `qrs demo seed --storage-root PATH` 生成确定性合成标准集。

## 五、快速命令参考

```sh
# 1. 先查看已有数据和单个标的的覆盖，再按需诊断
qrs data status --json
qrs data status --symbol AAPL --json
qrs data doctor --json
qrs data doctor --online --json
qrs data feeds

# 2. 用户自有数据合并入库与动态 PIT 标的池构建
qrs data merge FEED_ID --batch BATCH.parquet --contract CONTRACT.json
qrs universe build-pit UNIVERSE_ID --table INTERVALS.csv
qrs universe inspect UNIVERSE_ID@REVISION --as-of 2024-07-02

# 3. 零密钥离线研究演示包与单条定时流水线补跑
qrs demo seed --storage-root temp/demo-storage
qrs data pipelines
qrs data run-pipeline PIPELINE_ID
```
