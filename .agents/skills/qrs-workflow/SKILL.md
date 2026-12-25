---
name: qrs-workflow
description: QRS 平台研究合规规程（严格执行）：规定策略与因子研究在平台内的登记、数据引用、实验冻结、运行执行、网页核验与发布交接流程。适用于在 QRS 中发起策略回测、参数对照、因子评价或因子组合研究；具体科学方法按课题自由选用 research-* 技能。
---

# QRS 研究合规规程（策略 / 因子 -> 实验 -> 运行）

已有研究先用 `qrs workspace resolve` 确认工作区，再核对研究对象和数据范围。新工作区用 `qrs init` 在空目录生成独立本地 Git，按[工作区流程](../../../docs/GettingStarted.md#工作区的创建与接续)选择位置。`workspaces/examples/` 是随平台发布的原件，用户研究写进自己的工作区。对象含义查 [Principle.md](../../../docs/Principle.md#共同语言)。涉及数据接入或外部引擎时再进入对应 Skill。

本技能属于 **`qrs-*` 平台合规层**，负责统一约束研究在 QRS 中的登记、冻结、数据引用与可复现工件交付（严格执行），不干涉具体量化研究方法（科学方法按课题自由选用 `$research-*` 技能）。系统围绕 `Factor` 与 `Strategy` 两个正交模块组织研究，不设立独立的 Alpha 架构层。所有正式研究必须严格遵循 **先立对象 -> 再登记冻结实验 -> 再执行运行 -> 最后从平台目录核验** 的单向顺序。策略经回测充分验证后，通过 `Release` 冻结再交接至 `Deployment`（模拟或实盘部署），禁止直接上线未冻结脚本。

用户策略、因子、专属输入、研究方案、报告和测试留在工作区或独立插件中。专属扩展放在工作区 `extensions/`，随实验冻结源码与依赖，默认不提交平台主仓库。历史实现先原样归档，确需复跑时按现行合同重新适配，不恢复旧运行器或别名。

执行前核对当前命令帮助与插件接口。工作区策略和因子分别用 `qrs workspace register strategy NAME` 和 `qrs workspace register factor NAME` 登记或刷新。重要更新后或大规模实验前，适时在工作区做一次本地 Git 提交，粒度由 Agent 判断。冻结时保留基准提交和实际文件摘要。

验收完整账户时，先独立冻结手算期望，再用两端各自消费的原始事件核对输入、决策、成交、剩余保护、现金和下一次决策。用零成本和明确成交成本各跑一次。记录原生回调的第一处顺序差异，在两端已知事实相同的时刻核对活动单、保护、费用、待发动作及恢复水位。生成新数据时登记原始创建时间，并在隔离目录验证索引重建。合成深度只能证明工程行为，真实收益和券商执行须分别验收。

选择工作区回测引擎时，先用 `qrs workspace register engine NAME` 登记，再在实验填写相同的 `engine`。运行使用事前冻结的实现和依赖。

## 零、研究入口分流与温和引导（因子研究与策略回测平权）

研究开始前先用 `qrs data status --json` 核对工作区的已发布版本、异常和动态标的池。指定标的时用 `qrs data status --symbol AAPL --json` 精确反查各版本。先核对标的区间（不含结束日）、交易日缺口、复权和可知时间。研究只选符合要求的 `research_ready` 版本，待审核、修订冲突和仅限看盘的版本不能直接用于研究。缺少合适数据时再按 `$qrs-data` 补齐。

想看信号的预测力和有效期时，优先推荐因子研究（`mode=research`）。想看完整买卖规则、仓位和成本下的净值与回撤时，做策略回测（`mode=backtest`）。两条路径可以独立进行，也可以先检验信号再回测。

按 [Agent 自主处理与用户决策](../../../docs/Principle.md#agent-自主处理与用户决策) 先查已有配置和记录，用户意图明确时直接推进。两种解释会改变研究结论且上下文不足时，用通俗语言说明差异并确认。只有一个标的时，可研究事件触发后的收益路径，或补充标的再做横向比较。说明数据限制，不自行将因子研究改成交易回测。

## 一、策略回测合规路径（`mode=backtest`）

**VN.py 是主回测与实盘引擎，交易策略研究默认采用 VN.py**（VeighNa，Python 量化框架），优先复用同一策略模板与原生双端能力。MT5（MetaTrader 5）原生程序可直接使用自身测试器和终端，无须复制为 Python 或经过 VN.py；选择例外时记录实际需求与能力，不仅按资产品种机械选引擎。各路线经引擎适配层声明能力、产出标准 Run 工件，并接受同等验账；默认能力不足时报告缺口，不静默替换。无论选用哪个引擎，均遵守四步合规顺序：

冻结前核对按初始本金还是按当前权益换算、持有期间何时重算股数。意图明确时直接冻结，仅在歧义会改变交易规则时确认。按实际方案报告整股、费用、限价与现金缓冲，核对再平衡成交，不为消除资金失败自动改变规则或融资权限。

1. **先立策略（Strategy）**：先运行 `qrs strategy list` 检查是否已有匹配策略。同一交易规则跨标的、换时间窗口或调参时复用同一个 `strategy_id`；交易逻辑发生实质变化时才新增策略。新策略及专属输入就近放在用户工作区或插件包，通过 `qrs.strategy_plugins` 入口或当前正式原生引擎登记接口接入；禁止为普通研究修改平台中央注册表。填写自包含的 `description`（思想、规则与失效条件）、适用范围、引擎能力以及每项参数的非空说明，多因子组合仍注册为 Strategy。冻结插件代码、必要资源与依赖，使用登记后的实际版本。
2. **在策略下登记冻结实验（Experiment）**：根据 `qrs data status --json` 选择版本，确认标准 `DataFeed` 版本通过研究审计，按 `feed_id + revision + symbols` 只读引用。实验配置放在当前工作区的 `experiments/`，可按策略分目录。使用外部引擎时准备事前登记计划。冻结代码与数据版本、日期区间、单套固定参数、自包含的 `hypothesis` 与 `description`。平台托管执行使用 `qrs experiment register CONFIG.yaml`，外部引擎使用 `qrs experiment register-plan PLAN.json`，取得编号后用 `qrs experiment show EXPERIMENT_ID` 核对归属和条件。已结束的一次性配置归档到工作区非活跃位置，保留冻结原件与来源，不在活跃目录留旧入口或软链接。
3. **执行运行（Run）**：平台托管引擎执行 `qrs experiment run EXPERIMENT_ID`。MT5 等外部引擎转交 `$qrs-backtest-ingest` 按对应适配器执行测试、生成标准包、完成四层验账并将结果绑定回该 `experiment_id`。
4. **平台目录核验与沉淀**：从策略详情页 `/strategies/$strategyId` 进入对应实验驾驶舱 `/experiments/$experimentId`（或运行 `qrs run show RUN_ID`），按统一策略复盘核对核心指标、标的交易、账户收益与实仓、冻结策略参数、成交数与引擎能力声明，并在工作区研究文档中记录结论、负结果与限制。条件变更时在同一策略下新建实验，保留历史实验原样不动。

**准备部署时核对双端一致性。** 从研究阶段按[双端合同](../../../docs/design/StrategyCoreParity.md)维护同一份决策实现和状态转换，适配层分别处理事件来源与执行环境。冻结源码、参数、输入版本、预算与可知时间。用相同输入、时钟和账户反馈比较逐事件决策及恢复状态，覆盖资金释放、底仓、保护与收盘规则。再分别核对回测撮合与模拟账户回报。

仅研究信号或局部规则时，在实验中写明省略范围。把一端生成的候选送给另一端只能核验后续处理。能力登记以实际实现为准，交接时列明未验证的执行和恢复能力。

## 二、因子实验合规路径（`mode=research`）

因子设计的科学方法与统计验真标准见 `$research-factor`，平台入库与冻结严格遵循以下三步：

1. **先立因子（Factor）**：运行 `qrs factor list` 与 `qrs factor show FACTOR_ID` 查重复用；同一公式调窗优先复用参数。用户因子放在工作区或插件包，经 `qrs.factor_plugins` 注册，声明状态型或事件型、`description`、`formula`、`time_rule`、`output_unit` 与输入字段单位；用 `qrs factor validate FACTOR_ID` 核验合同和样本。核心 `factor/library/` 承载平台维护的标准库，用户研究不向其中直接添加私有实现。
2. **冻结独立因子实验**：在当前工作区编写 `mode=research` 配置，在 `factor_research` 声明研究对象，冻结标准 `DataFeed` 版本、因子实例、预测标签、样本切分、预处理与自包含 `hypothesis`/`description`，运行 `qrs experiment register CONFIG.yaml`。
3. **执行与目录核验**：运行 `qrs experiment run EXPERIMENT_ID`，通过 `qrs factor show-run RUN_ID --view summary` 或网页 `/factors/$factorId` 进入对应实验驾驶舱 `/experiments/$experimentId` 核查顶部 KPI、两行对偶矩阵与折叠的冻结因子定义和参数。

因子定义与数值产物分开：单次计算值保存在实验工件，需要跨实验复用时按数据层派生资产规范发布，记录输入版本、代码、参数和可知时间。纯因子统计可独立完成，按课题选择研究方法与计算后端，无需交易引擎。声明的参数、数值语义和因果边界须有效。

纯因子输入由统一数据入口准备。核对冻结版本中的日历、价格及可知时间，区分固定范围、当前成分回看和历史成员。单标的事件保留完整事件数、成熟数和未定义原因。已发布原值只有在计算输入、代码和因子来源一致时才能用于新的标签或分析。裁剪区间或标的也须重新冻结并显式重算，不能暗中切换计算路径。详细合同见[因子研究设计](../../../docs/design/FactorResearch.md)。

## 三、平台合规红线

- **研究与系统开发分开。** 普通研究不擅自改动平台代码、通用模型、接口或页面。平台能力有缺口时，核对已有授权。已获授权的通用修复按 `$qrs-development` 处理，说明公共职责并用公开样本验证。超出授权的变更先汇报并取得授权。
- 禁止跳过策略/因子注册或实验登记，直接把 `temp/` 下的零散脚本输出当作正式研究结果。
- 禁止原地改写已冻结实验或既有运行目录；任何条件变更都以新实验追加保存。
- 禁止为调参复制 `v2`、`final` 策略文件，同一策略的不同参数通过同一策略下的多个实验管理。
- 禁止在策略、因子、实验或研究报告说明中引用 `temp/` 路径或使用“同上”“详见某文件”等省略写法，确保删除临时目录后研究解释依然自包含。
- 禁止使用 `Alpha` 作为独立架构对象，预测特征归入 Factor，交易规则与因子组合归入 Strategy。
- **交付附带直达链接**：从实际访问站点或当前工作区的受管服务配置取得前端地址，在汇报中给出 `/experiments/<experiment_id>` 的完整链接并核对可访问性；不猜测默认端口，不为构造链接恢复旧环境变量别名。

## 四、快速命令参考

```sh
# 1. 查看可复用版本和标的覆盖，再按需展开目录
qrs data status --json
qrs data status --symbol AAPL --json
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
