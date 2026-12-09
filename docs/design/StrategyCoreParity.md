# 统一策略核心、事件回放与滚动预测

本文定义阶段三的代码合同、事实流向和验收边界；长期业务原则以 `../Principle.md` 为准。默认 VN.py 路径、既有外部引擎和独立部署适配包继续保留各自生命周期。

## 目标与对象归属

新策略可把决策写成不依赖交易引擎的纯核心，在研究回放和持续部署中复用。`TargetWeightCore.decide` 输出目标权重；`BarEventCore.on_bar` 输出券商中性意图，可选提供 `on_preopen`、`on_fill`、`dump_state` 和 `load_state`。有状态核心须能从冻结检查点完整恢复。

模型属于已有 Experiment／Run 的工件，预测属于 Factor，发布引用模型摘要。系统继续使用 Factor、Strategy、Experiment、Deployment 四个一级对象。

```mermaid
flowchart LR
    Input[可知输入及版本] --> Core[纯策略核心]
    Clock[统一事件时钟] --> Core
    Core --> Target[TargetDecision或OrderIntent]
    Target --> Translator[精确目标翻译与分阶段资金推进]
    Translator --> Session[BrokerDeploymentSession统一风控]
    Session --> Broker[BrokerAdapter]
    Broker --> Facts[成交与账户事实]
    Facts --> Core
    Facts --> Observation[既有网页投影]
    Journal[TradingStateStore决策与检查点] --> Shadow[同输入重算与执行差归因]
    Facts --> Shadow
```

## 时间、输入和意图

`ExecutionTimingContract` 显式冻结日历名称、触发类型、信号时刻、报价可见上界、激活和失效时刻，要求 `quote_visible_until <= signal_at < effective_at < expires_at`。日历名称表达冻结来源，事件生产者负责用相应交易日历生成实际时刻；合同本身不把周末自动转换成交易日。

`StrategyContext` 保存输入版本、真实可知时刻、报价、组合快照、特征和模型摘要。未来输入直接失败。`PortfolioView` 的数量按券商单位保存，持仓市值包含合约乘数；多因子核心拒绝缺少持仓市值的旧仓输入。

`OrderIntent` 继承 `BrokerOrderRequest` 的全部经济字段，并增加带时区的有效区间。转换在有效期内执行，数量、价格、独立仓位身份和减仓声明保持精确。旧 `TradingIntent` 及其 `con_id` 字段继续可读。

`translate_targets_to_intents` 全程用 Decimal。完整目标关闭未列持仓，增量目标仅调整列出的标的；资金基数显式区分权益与现金。目标数量在首次激活时固定，减仓委托全部结束后重新读取真实现金再推进开仓，部分成交不提前释放预期资金。

## 唯一风险路径和模拟会计

通用部署与回放均通过 `BrokerDeploymentSession.submit_order` 发送。共享检查函数位于 `account_trading_risk.py`，核对价格时效、交易步长、币种、单笔金额、在途数量及资金、卖空授权、空头／净／总敞口、减仓身份和初始保证金。账户停单、日内损失、回撤、连续拒单、未知发送结果和跨重启订单身份沿用原状态库。

`PaperSimBroker` 支持下列显式账户类型，配置变化与同一事件身份冲突均拒绝：

| 类型 | 现金和权益 | 可用资金及日终处理 |
|---|---|---|
| `equity_cash` | 买卖本金改变现金，多空持仓按清仓侧报价计入权益 | 空头抵押从现金中扣除；融券费按实际跨日数／365计提；公司行动支持拆股、分红和退市清算 |
| `margin_netting` | 开仓只扣费用；平仓兑现按乘数计算的损益 | 初始与维持保证金按名义额和显式费率计算；时间表从实际生效时刻改变费率；日终盯市重置成本并计提隔夜费用 |

对冲账户模拟、未知账户类型和缺少保证金证据在初始化时失败。维持保证金不足的事实进入会话停单检查；系统不伪造已完成强平。

`SystemClock` 用于真实会话，`SimulationClock` 只向前推进。回放的账户快照、决策日志、发送检查和日终记录共用同一个时钟，报价时效门禁持续生效。

## 驱动、持久化和正式运行

`GenericStrategyRuntimeAdapter` 保存决策前后状态、完整输入、发布身份、目标、翻译结果、风险裁决、真实成交及执行观察。提交结果未知时会话锁定并要求对账；恢复根据真实在途订单与账户事实继续执行，禁止重复提交。

`ParityBacktestRunner` 在隔离账户中按事件推进：先撤销到期意图，再使行情可见，激活已有决策、撮合及回调，计算新决策，最后日终估值。`ReplayEvent` 的执行时刻、输入可知时间、公司行动和结算天数均由冻结事件生产者明确提供。

正式结果使用 `write_parity_bundle` 生成 `qrs_parity` 的 Canonical v1.1 包，再通过 `publish(..., experiment_id=...)` 接入已有验账、Run 发布和查询。调用方必须先 `qrs experiment register-plan`，并提供独立冻结的日终日期清单；当前完整包要求明确终端平仓。原生回放输出单独保留，不能用原生 JSON 替代正式入库。

规范包写入器按原生平均成本同比例分配闭仓分片，并为每个分片保留真实时刻的开仓、盯市、融资、分红和平仓现金事件。拆股对来源数量和价格做可逆的统一单位换算，原件保留实际单位；独立持仓损益与日终现金共同验账。明确退市清算允许零价，其余平仓继续要求正价格；无持仓归属的外部资金流明确拒绝。

## 滚动模型与部署工件

`iter_purged_splits` 按观测交易时刻产生训练、验证和测试位置索引，同一时刻的多个标的不会拆到不同分区。清洗逐样本读取 `label_start`、`label_end`、`label_available_at`，在训练／验证与验证／测试两个边界移除跨界或未成熟标签。整数隔离带表示观测交易日，`timedelta` 表示自然时间。

Ridge 和 Lasso 使用已有 scikit-learn 依赖。LightGBM 入口要求 `qrs-sven[ml]`，缺失时提供明确安装指引。填补、分位裁剪、均值和标准差只拟合训练子集；验证集只负责选参，选参完成后的模型至少从测试窗起点才可用。

`rolling_forecast` 逐窗训练、冻结工件并生成标准 `model_prediction` Factor 长表。模型耗时使用显式冻结的历史重训假设；耗时使模型迟到的测试样本记为 `not_yet_available`，不回填预测。未来收益未知的测试行仍参与预测；标签起止和可用时刻须同时为空，只有成熟且有限的标签能进入训练和验证。当天候选由当时特征与成员资格决定。

模型 JSON 保存参数、预处理器、精确特征列顺序、输入版本、标签合同、依赖版本、种子和时间。文件名就是实际字节 SHA-256，跨进程重载核对摘要，并按冻结列名对齐；缺列或多列失败。`ModelArtifactSchedule` 核对实际可用时间后原子切换指针。Release 按 `run_id + sha256` 复制并核验工件，模型没有独立注册表。

## 组合与矩阵估计

`TopKBufferConstructor` 优先保留前 `K + buffer` 内旧仓，再按分数和标的代码稳定补位。停牌仓占用容量并保留权重；缺分且可交易的旧仓退出。`K=2, buffer=1`、旧仓 A/B、新排名 C/A/B 的结果为 A/B。默认全额多头；多空模式显式给出 `short_k`、`long_budget` 和 `short_budget`，低分侧反向排名、独立缓冲。停牌空仓优先锁定；其余名额先多后空去重，同一标的只进入一侧。任一侧停牌仓超过容量或预算都失败。

`ConstrainedCrossSectionalConstructor` 使用 SciPy 线性规划实现多空行业中性、单票上限、总净敞口、L1 换手惩罚及 ADV 流动性上限，无解返回具体错误。行业中性为行业内有符号权重和为零。

矩阵 `run_cross_sectional` 明确输出 `research_estimate`，仅支持 `next_open`。旧仓承担前收至开盘变化，开盘漂移权重决定换手，成本从现金扣除，新目标承担开盘至收盘变化。停牌保留实际数量；退市按事件前真实权重结算并回收剩余现金，退市后再次配置直接失败。

## 两步差异归因

`qrs deployment shadow-diff ID --start ... --end ... --json` 读取真实 Run 日志。优先使用已保存的受控重放报告，也能从决策、执行路径、成交和可核验的核心构造配方直接重算。源码、发布实现或执行观察不足时返回 `undeterminable`。

第一步将同一输入和状态送回核心。第二步按固定顺序比较原始目标、数量约束、真实成交、费用及融资；剩余金额显式保留为 `unexplained_residual`，全部贡献和残差严格等于总差。代码只使用已登记核心，不能从日志任意导入模块。Bar 意图分别按自己的有效区间和限价寻找首个可执行报价，到期先撤单再处理新报价。复杂执行逻辑可注入受控重放器；缺少实际输入、构造配方或执行路径时返回不可判定。

## 正式研究案例与验收

持久回归位于计划列出的 `backend/tests/test_*` 文件，执行日志和隔离账户位于 `temp/stage3/`。独立手算覆盖空头、融券费、公司行动、期货保证金及融资；双驱动覆盖股票与净额期货，另核对部分成交重启、网页投影、CLI 查询和矩阵口径。

`qrs demo stage3` 在独立存储目录生成四组正式研究：等权、滚动 Ridge、滚动 LightGBM、估值与质量行业内中性化的 Top-K 缓冲组合。默认要求安装 `[ml]`；`--no-with-lightgbm` 显式运行其余三组。`experiment/research/portfolio_cases.py` 先冻结所有实验，再经 PIT 面板读取当时财报、行业及历史成员，训练窗／验证窗／测试窗为80／20／20个交易日，隔离带为1个交易日。每组账户覆盖2024-06-17至2024-07-12的18个XNYS交易日，收盘形成决策、下一开盘执行，末次决策清仓。案例三真实持仓跨越SYN15于2024-07-03的退市，按前收65%清算。

`experiment/backtest/engines/qrs_parity/core_session.py` 建立本地模拟部署；原生账户、规范包、正式Run、模型及预测均位于指定 `QRS_STORAGE_ROOT`。`experiment/artifacts/forecast_artifacts.py` 从已验账原件恢复精确预测值及冻结定义，因子来源绑定事前 `factor_data` 引用，随后调用既有 `publish_factor_values` 发布派生值。每行预测保留真实模型摘要，可沿策略目录进入实验查看账户与成交。入口重复运行会核验并复用同合同的完成Run，失败尝试保留原件。

网页按独立能力读取账户、权重和成交，缺逐日费用拆分仍可展示已提供的仓位。规范权重表不强制提供目标数量；查询保留权重浮点精度。闭仓记录数与实际成交笔数分别标注，持有时间由真实开平仓时刻计算，无候选身份时返回空值。

案例使用固定种子的合成数据，用于验证数据时点、模型复现和账户会计。收益不支持真实市场有效性结论。最终测试、实际浏览器回执与压测范围记录于阶段三计划及 `temp/stage3/receipt.json`。
