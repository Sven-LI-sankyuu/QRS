---
name: qrs-backtest-ingest
description: QRS 回测入库与验账合规协议（严格执行）：将各引擎回测转换为标准包，核对成交与日终权益，导入或补录后从策略目录核验关联实验。适用于接入回测引擎、批量同步策略结果、核查网页上缺少的回测及离线验账。
---

# 回测结果入库与验账

一次运行对应一套已执行的参数、一份原生报告和一份能独立核对的成交记录。对外结果须说明证据能支持哪些指标。

回测执行与原件转换归实验领域，持续模拟和真实账户连接归部署与券商接入，回测不创建 Deployment。平台使用正式包内能力；本技能的 `scripts/` 可保留薄命令入口及离线验账用途，平台不得反向加载技能目录。执行前检查当前命令帮助、依赖及标准包版本，迁移中的目标入口不等于已实现能力。

入库关联实验身份与能够核实的源码版本。保留外部引擎原件、账本和证据；历史来源未知时记为未知，当前提交只描述当前代码。

## 工作流程

1. 先注册策略，再登记实验，最后执行。先用宿主平台的策略登记方式保存交易规则，再运行 `qrs strategy list` 或打开策略目录核对其唯一编号、程序、可用市场、周期及参数。MT5 私有登记的例子见引擎手册。为新研究冻结假设、资产、周期、区间、资金、费用、参数、程序版本和报价模型，运行 `qrs experiment register-plan PLAN.json`。取得正式实验编号并确认策略下出现待运行实验，才向外部引擎提交。将该编号保存在执行队列、原始提交记录和导入回执中。历史上已完成且没有事前编号的结果按历史补录，保留真实执行及登记时间。登录凭据仅由本机环境变量或忽略提交的凭据文件提供。
2. 收集原件。保存报告、逐笔成交、请求起止时间及执行覆盖依据。需要日终绩效时，同时保存账户快照、交易日历或核验过的同源行情。记录测试模型、服务器时钟、费用假设和提前终止原因。使用 MT5 时按引擎手册运行测试器。
3. 打包。按合同生成 `bundle_meta.json`、标准 Parquet 表和 `raw/`。为原件及标准表记录大小和 SHA-256（安全散列算法 256 位）摘要。新引擎需用自己的适配器核对原生字段和标准字段的含义。
4. 验账和绑定。独立工具核对包内金额、覆盖、仓位及证据摘要。新实验使用 `--experiment-id` 将实际结果与冻结计划逐项匹配，并把运行挂回同一实验。历史补录明确注明来源。MT5 还从原件复算标准表。错误退出码为 2，处理原因后重新验收。警告保存在回执中。补充已有运行的日终观测使用原 Run 标识。
5. 通过策略目录验收发布。以使用者访问的站点为准，从 `/strategies` 找到登记的策略，在其关联实验中找到回执的实验编号，再进入详情核对运行编号、实际参数、品种、周期、请求区间、成交数、净盈亏与日终权益。使用下方的只读命令逐条核验。浏览器按同一路径抽查，确认页面实际呈现了对应数据。

同一交易规则跨资产、时间尺度、期限或调参使用同一策略标识，各次运行保留自己的配置与证据。改变入场、出场或仓位归属等交易逻辑的独立版本应有可辨识的策略身份。实验矩阵是研究者的覆盖清单，用它对照应有的运行与策略页的关联实验。批量同步应纳入合格的亏损与零成交样本。交付回执列出各策略的可访问链接、已发布数、缺口及具体原因。网页核查脚本同时核对逐日账接口和页面绘图接口。净值或回撤不符会阻断验收。完整日终包须返回 `verified_complete`，缺逐日费用拆分只限制扣费前归因，收益与回撤主图仍须通过验收。事前登记的 MT5 实验还须在实验详情展示实际原生编号、报价模型及风险区；若仅运行详情有此配置，回执同样记录展示缺口。保留成功的入库回执，页面交付仍待处理。浏览器抽查需等收益图和回撤图加载完毕。仅写入文件、浏览器收到应用首页，或直接打开一个孤立的实验链接，都不足以确认策略目录已同步。

## 证据口径

`trades_only` 能核对平仓净盈亏及已实现余额；隔夜未平仓的浮亏只有账户采样才能反映。此等级的日终账户风险指标留空。`reconciled_daily_equity` 须逐日证明现金与成交一致，权益等于现金加未实现盈亏，期末与已结清的交易对平。账户整期空仓、交易提前结束和测试器提前停止是三种不同事实；前两种保留完整请求窗口，最后一种记录实际截止与原因。

滑点未知时填空并说明原因。成交价中已含的滑点只用于归因，不能在盈亏中再次扣除。日终净值回撤和测试器逐 tick（逐次报价）权益回撤保留各自的名称及取样频率。标准包校验能证实金额自洽；数据是否由独立可信来源生成仍取决于原件来源和适配器核验。

原生测试器多次执行时保存各次原生运行编号、编译产物摘要、原始逐笔与统计回执，复算手续费、隔夜费和账户币种现金。只有已兑现成交时，用 `--allow-trades-only` 如实导入，日终权益和依赖它的风险指标保持缺失。

## 离线演练

使用已安装匹配版本 `qrs-sven` 及所需数值依赖的 Python 环境；随附命令入口调用正式包内转换和校验模块，复制技能目录本身不足以提供这些运行依赖。离线验账不需要启动平台服务或连接券商。以下脚本路径相对本技能目录，命令中的输入见合成样例与引擎手册，输出统一放入调用者的 `temp/`。

```sh
python scripts/mt5_to_bundle.py --help
qrs experiment register-plan PLAN.json > registration.json
python scripts/verify_strategy_sync.py --site SITE_ORIGIN --pending --receipt registration.json
python scripts/validate_bundle.py BUNDLE
qrs run verify-bundle BUNDLE --experiment-id EXPERIMENT_ID
qrs run ingest-bundle BUNDLE --experiment-id EXPERIMENT_ID
qrs run attach-observations RUN_ID FULL_BUNDLE
python scripts/verify_strategy_sync.py --site SITE_ORIGIN --bundle FULL_BUNDLE --receipt IMPORT_RECEIPT
```

执行前的 `--pending` 从站点读回策略、实验、冻结计划及模型摘要、登记时间和参数，确认平台尚无运行记录。成功时输出 `verified_pending` 和实验地址。提交前同时检查引擎队列或本地提交日志。发现已有提交意图或原生编号时，按原请求查询进度和取回结果。这样也能处理引擎已经启动、平台仍在等待结果的情况。

默认发布命令要求已核对的日终权益。只有明确需要保存已实现成交、随后再补录日终时，才给 `ingest-bundle` 加 `--allow-trades-only`，该选项仍执行仓位、资金、原件和策略参数核验。平台命令在拥有相应策略登记的环境执行；演练使用全新临时存储，先核对实际解析的路径，合成登记不写入现有研究或部署存储。运行依赖以正式安装包和本技能包元数据为准，不在平台缺模块时动态导入技能源码补洞。

Canonical v1.1 支持多品种 `symbols` 或 `universe`、显式 `capabilities`、可选权重与委托表。旧格式原件只读保留，需进入新平台时显式转换并重新验账；离线工具识别旧包的能力不构成现行平台保留兼容分支的要求。转换器、校验器与平台接受版本须一致，发现尚未迁移时报告具体缺口，禁止只改版本号伪装升级。跨引擎接入使用 `scripts/compare_engine_bundles.py` 核对零摩擦与摩擦归因，阈值见 `references/bundle-contract.md`。

字段、成本符号、时间区间、原件清单和拒绝条件见 [标准包合同](references/bundle-contract.md)。无头环境、模拟示例、命令及补录见 [MT5 引擎手册](references/engines/mt5-headless.md)。

事前登记的可执行示例见 [MT5 引擎手册中的登记演练](references/engines/mt5-headless.md#事前登记演练)。`examples/mt5-synthetic/prospective/plan.json` 给出完整字段。在真实研究中，`model_sha256` 应取实际程序或冻结模型的摘要。演练使用随附合成模型的摘要。计划先保存输入，测试器产生的原生编号、报告、成交和日终事实随后归入同一实验。

在技能目录中可直接演练先登记成交、再补日终的过程。以下命令使用新建的临时存储及虚构的欧元账户。

```sh
mkdir -p ../../../temp/backtest-ingest
WORK=$(mktemp -d "$PWD/../../../temp/backtest-ingest/demo.XXXXXX")
export QRS_STORAGE_ROOT="$WORK/storage"
mkdir "$QRS_STORAGE_ROOT"
SAMPLE=examples/mt5-synthetic
cp "$SAMPLE/mt5_strategies.json" "$QRS_STORAGE_ROOT/"
python scripts/mt5_to_bundle.py --report "$SAMPLE/eur/report.json" --deals "$SAMPLE/eur/deals.csv" --submission "$SAMPLE/eur/submission.json" --identity "$SAMPLE/eur/identity.json" --registration "$SAMPLE/mt5_strategies.json" --out "$WORK/trades"
python scripts/validate_bundle.py "$WORK/trades"
qrs run ingest-bundle "$WORK/trades" --allow-trades-only > "$WORK/import.json"
RUN_ID=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$WORK/import.json")
python scripts/mt5_to_bundle.py --report "$SAMPLE/eur/report.json" --deals "$SAMPLE/eur/deals.csv" --submission "$SAMPLE/eur/submission.json" --identity "$SAMPLE/eur/identity.json" --registration "$SAMPLE/mt5_strategies.json" --account "$SAMPLE/eur/account.csv" --bars "$SAMPLE/eur/bars.csv" --replay-report "$SAMPLE/eur/replay-report.json" --replay-deals "$SAMPLE/eur/replay-deals.csv" --out "$WORK/full"
qrs run verify-bundle "$WORK/full"
qrs run attach-observations "$RUN_ID" "$WORK/full"
```
