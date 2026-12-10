---
name: qrs-workflow
description: QRS 平台研究合规规程（严格执行）：规定策略与因子研究在平台内的登记、数据引用、实验冻结、运行执行、网页核验与发布交接流程。适用于在 QRS 中发起策略回测、参数对照、因子评价或因子组合研究；具体科学方法按课题自由选用 research-* 技能。
---

# QRS 研究合规规程（策略 / 因子 -> 实验 -> 运行）

先确认当前工作区、研究对象和数据范围。交易策略默认以 VN.py 为主框架，从研究开始复用完整规则；纯因子研究独立选择计算后端。对象含义查 [Principle.md](../../../docs/Principle.md#共同语言)，策略双端合同查 [StrategyCoreParity.md](../../../docs/design/StrategyCoreParity.md)，具体登记步骤按下文执行。只在任务涉及数据接入或外部引擎时进入对应 Skill，无需先读整套平台实现文档。

本技能属于 **`qrs-*` 平台合规层**，负责统一约束研究在 QRS 中的登记、冻结、数据引用与可复现工件交付（严格执行），不干涉具体量化研究方法（科学方法按课题自由选用 `$research-*` 技能）。系统围绕 `Factor` 与 `Strategy` 两个正交模块组织研究，不设立独立的 Alpha 架构层。所有正式研究必须严格遵循 **先立对象 -> 再登记冻结实验 -> 再执行运行 -> 最后从平台目录核验** 的单向顺序。策略经回测充分验证后，通过 `Release` 冻结再交接至 `Deployment`（模拟或实盘部署），禁止直接上线未冻结脚本。

用户策略、因子及专属输入在用户工作区或独立插件中维护，通过平台正式入口注册，新增研究实现无需改平台包。执行前核对当前 CLI 帮助、插件接口与实际工作区；重构目标尚未实现时如实报告能力缺口，禁止补旧目录、旧别名或另起脚本流程绕过登记。归档的旧实现按实际研究需求选取重写，不因打开历史研究而恢复旧运行器。

研究源码与方案在用户工作区内修改；先用 `qrs workspace register strategy|factor 身份` 登记或刷新。重要更新后或大规模实验前，适时在工作区做一次本地 Git 提交。具体粒度由 Agent 判断，冻结时保留基准提交和实际文件摘要。

同一策略计划用于部署时，从研究阶段维护一份决策实现、参数和状态转换，按 [StrategyCoreParity.md](../../../docs/design/StrategyCoreParity.md) 用显式时间与可知输入驱动。回测适配和部署适配分别处理事件来源与执行环境；交接须比较代表事件的决策、账户反馈及恢复后状态，声明尚未验证的能力。研究报告与专属测试跟随用户工作区；拟贡献平台的机制按 `$qrs-development` 提炼，以公开样本验证，不随研究源码一并移入核心。

回测与部署对照包含实际影响交易的资金、底仓和收盘规则。仅研究信号或局部规则时，在实验中明确省略范围；把一端生成的候选送给另一端，只能核验后续处理，不能据此声明整条路径一致。能力与范围按实际实现登记，尚未完成的正式入口或恢复验收继续列为缺口。

选择工作区回测引擎时，先用 `qrs workspace register engine NAME` 登记，再在实验填写相同的 `engine`。运行使用事前冻结的实现和依赖。

## 一、策略回测合规路径（`mode=backtest`）

**VN.py 是主回测与实盘引擎，交易策略研究默认采用 VN.py**（VeighNa，Python 量化框架），优先复用同一策略模板与原生双端能力。MT5（MetaTrader 5）原生程序可直接使用自身测试器和终端，无须复制为 Python 或经过 VN.py；选择例外时记录实际需求与能力，不仅按资产品种机械选引擎。各路线经引擎适配层声明能力、产出标准 Run 工件，并接受同等验账；默认能力不足时报告缺口，不静默替换。无论选用哪个引擎，均遵守四步合规顺序：

1. **先立策略（Strategy）**：先运行 `qrs strategy list` 检查是否已有匹配策略。同一交易规则跨标的、换时间窗口或调参时复用同一个 `strategy_id`；交易逻辑发生实质变化时才新增策略。新策略及专属输入就近放在用户工作区或插件包，通过 `qrs.strategy_plugins` 入口或当前正式原生引擎登记接口接入；禁止为普通研究修改平台中央注册表。填写自包含的 `description`（思想、规则与失效条件）、适用范围、引擎能力以及每项参数的非空说明，多因子组合仍注册为 Strategy。冻结插件代码、必要资源与依赖，使用登记后的实际版本。
2. **在策略下登记冻结实验（Experiment）**：运行 `qrs data feeds` 与 `qrs data list` 确认标准 `DataFeed` 版本通过研究审计，按 `feed_id + revision + symbols` 只读引用。在当前用户工作区中按策略组织实验配置（如 `configs/experiments/<strategy_id>/`，具体根目录由工作区配置确定），外部引擎准备事前登记计划；冻结代码与数据版本、日期区间、单套固定参数、自包含的 `hypothesis` 与 `description`。平台托管执行使用 `qrs experiment register CONFIG.yaml`，外部引擎使用 `qrs experiment register-plan PLAN.json`，取得编号后用 `qrs experiment show EXPERIMENT_ID` 核对归属和条件。已结束的一次性配置归档到工作区非活跃位置，保留冻结原件与来源，不在活跃目录留旧入口或软链接。
3. **执行运行（Run）**：平台托管引擎执行 `qrs experiment run EXPERIMENT_ID`。MT5 等外部引擎转交 `$qrs-backtest-ingest` 按对应适配器执行测试、生成标准包、完成四层验账并将结果绑定回该 `experiment_id`。
4. **平台目录核验与沉淀**：从策略详情页 `/strategies/$strategyId` 进入对应实验驾驶舱 `/experiments/$experimentId`（或运行 `qrs run show RUN_ID`），核对顶部 KPI、收益/回撤/仓位三行矩阵、冻结策略参数、成交数与引擎能力声明，并在工作区研究文档中记录结论、负结果与限制。条件变更时在同一策略下新建实验，保留历史实验原样不动。

核对同一核心时，冻结源码、参数、输入版本、分配预算和实际可知时间。先比较逐事件决策与恢复后的状态，再分别核对回测撮合与模拟账户回报。实验登记与数据的研究资格分别检查。

## 二、因子实验合规路径（`mode=research`）

因子设计的科学方法与统计验真标准见 `$research-factor`，平台入库与冻结严格遵循以下三步：

1. **先立因子（Factor）**：运行 `qrs factor list` 与 `qrs factor show FACTOR_ID` 查重复用；同一公式调窗优先复用参数。用户因子放在工作区或插件包，经 `qrs.factor_plugins` 注册，声明状态型或事件型、`description`、`formula`、`time_rule`、`output_unit` 与输入字段单位；用 `qrs factor validate FACTOR_ID` 核验合同和样本。核心 `factor/library/` 承载平台维护的标准库，用户研究不向其中直接添加私有实现。
2. **冻结独立因子实验**：在当前工作区编写 `mode=research` 配置，在 `factor_research` 声明研究对象，冻结标准 `DataFeed` 版本、因子实例、预测标签、样本切分、预处理与自包含 `hypothesis`/`description`，运行 `qrs experiment register CONFIG.yaml`。
3. **执行与目录核验**：运行 `qrs experiment run EXPERIMENT_ID`，通过 `qrs factor show-run RUN_ID --view summary` 或网页 `/factors/$factorId` 进入对应实验驾驶舱 `/experiments/$experimentId` 核查顶部 KPI、两行对偶矩阵与折叠的冻结因子定义和参数。

因子定义与数值产物分开：单次计算值保存在实验工件，需要跨实验复用时按数据层派生资产规范发布，记录输入版本、代码、参数和可知时间。研究方法与计算后端可按课题选择，声明的参数、数值语义和因果边界须有效。

框架能力确有不足时，专属扩展归工作区 `extensions/<用途>/`，源码与依赖随实验冻结，默认不提交平台主仓库；纯因子统计不强制使用交易引擎。旧策略先保留原样归档，未来需要时在工作区按现行合同重新适配与登记，使用归档结论不要求现行平台保留旧运行接口。

## 三、平台合规红线

- **研究与系统开发严格分离**：开展研究任务时禁止曲解意图擅自修改平台核心代码、通用数据模型、API 合同或前端页面；发现平台能力缺口先核对已有授权，已包含必要通用修复时按 `$qrs-development` 完成并说明范围，未覆盖的变更先汇报并取得授权。
- 禁止跳过策略/因子注册或实验登记，直接把 `temp/` 下的零散脚本输出当作正式研究结果。
- 禁止原地改写已冻结实验或既有运行目录；任何条件变更都以新实验追加保存。
- 禁止为调参复制 `v2`、`final` 策略文件，同一策略的不同参数通过同一策略下的多个实验管理。
- 禁止在策略、因子、实验或研究报告说明中引用 `temp/` 路径或使用“同上”“详见某文件”等省略写法，确保删除临时目录后研究解释依然自包含。
- 禁止使用 `Alpha` 作为独立架构对象，预测特征归入 Factor，交易规则与因子组合归入 Strategy。
- **交付附带直达链接**：从实际访问站点或当前工作区的受管服务配置取得前端地址，在汇报中给出 `/experiments/<experiment_id>` 的完整链接并核对可访问性；不猜测默认端口，不为构造链接恢复旧环境变量别名。

## 四、快速命令参考

```sh
# 1. 查看已有策略、因子与标准数据源
qrs strategy list
qrs factor list
qrs data feeds
qrs data list

# 2. 校验新因子定义与纯计算合同
qrs factor validate FACTOR_ID

# 3. 冻结实验并核对策略归属
qrs experiment register CONFIG.yaml
qrs experiment show EXPERIMENT_ID

# 4. 执行平台内实验并查看运行事实
qrs experiment run EXPERIMENT_ID
qrs run show RUN_ID
qrs factor show-run RUN_ID --view summary
```

关联合规与方法技能：数据治理与自有数据接入见 `$qrs-data`；外部回测入库与四层验账见 `$qrs-backtest-ingest`；模拟与实盘部署运维见 `$qrs-deployment`；系统开发规范见 `$qrs-development`；因子科学检验方法见 `$research-factor`；单品种期货归因方法见 `$research-futures-attribution`；详细领域合同见 `docs/Principle.md`、`docs/Strategy.md` 与 `docs/Factor.md`。

工作区账户摘要通过 `qrs workspace register report NAME` 登记，源码与依赖进入现有插件快照，输出随报告冻结；只能追加摘要和小表格，不能覆盖公共资金事实。研究及历史回放默认不触发真实外部通知，通知验收使用隔离渠道。
