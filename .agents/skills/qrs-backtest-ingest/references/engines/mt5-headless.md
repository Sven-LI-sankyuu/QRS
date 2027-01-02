# MT5 测试器原件导入

本流程从 MetaTrader 5（MT5）策略测试器的已完成单次历史回放取得证据。打包脚本仅读本地文件。策略使用的执行程序、成交模型、资金、币种、窗口和实际覆盖应在运行前冻结。

## 无头运行

在操作系统许可的目录使用独立的便携 MT5 安装和数据目录。Linux 下可用兼容的 Wine 和专用虚拟显示运行 Windows 终端。先用独立进程核对安装版本和程序身份，再确认终端已识别要运行的已编译专家顾问（EA）。安装、网络和账户沿用操作者已授权的环境。测试器从可用数据同步历史，因此源与可用时段需要实查。 [便携模式与配置启动](https://www.metatrader5.com/en/terminal/help/start_advanced/start) · [测试器历史数据准备](https://www.metatrader5.com/en/terminal/help/algotrading/test_preparation)

只对有授权的历史行情准备会话使用本机环境变量或仅限当前用户读取的私有凭据文件。不要复制账户配置、令牌、券商服务器约定或含认证信息的完整日志进导入包。若终端提供模型上下文协议（MCP），仅使用本机回环上的已授权测试器与只读导出工具，先核对实际工具列表，保持令牌只在本机进程。用户的生产终端和已有代理配置无需变更。

从审核过的源编译 EA，初始化应检查 `MQL_TESTER`，并在生产或图表环境拒绝启动。这份导入只接受单组历史回放。配置生成器固定关闭图表实盘交易、动态库、远程代理、云代理及可视化测试，生成内容没有凭据。以下品种和文件名是示例，提供实际冻结的程序、参数文件和资金。Model=1 表示一分钟四价，Model=4 表示基于真实逐笔。后者仍需核对历史覆盖与测试器的生成报价告警。 [测试器启动配置](https://www.metatrader5.com/en/terminal/help/start_advanced/start) · [测试器逐笔生成行为](https://www.metatrader5.com/en/terminal/help/algotrading/tick_generation)

```bash
python scripts/mt5_tester_config.py --expert ResearchExample.ex5 \
  --preset ResearchExample.set --symbol TEST.EUR --period H1 --currency EUR \
  --model 1 --start 2024-01-02 --end 2024-01-05 --deposit 10000 --leverage 100 \
  --out tester.ini
```

把程序和参数文件放在独立终端的对应目录，先核对配置路径确实存在。Windows 在该便携安装中可用 `terminal64.exe /portable /config:<已解析的测试配置路径>` 启动。Linux 通过已授权的专用 Wine 前缀和虚拟显示启动同一命令，并以该前缀的 `winepath -w` 转换 INI 文件路径。生成器设置回放后退出终端，供专用终端使用。错误的启动参数可能让 MT5 使用默认配置。在检查无任何默认图表 EA、图表自动交易已禁用，并确认日志进入测试器后才继续。勿从图表、默认启动配置或普通自动交易入口启动 EA。 [命令行配置与默认值回退](https://www.metatrader5.com/en/terminal/help/start_advanced/start)

行情同步、测试和报告保存完成后再归档。已停止状态仍需鉴别技术停机、保证金强平与正常结束。技术停机缺原生报告时保留失败证据，直到取得核验事实才导入。真实早停保留实际半开边界和原因。策略提前平掉最后一笔仓位后，观察器继续采样请求期间实际存在的交易日。

## 事前登记与离线验账

### 新实验须先登记真实构建

在目标工作区执行 `qrs strategy register-mt5 登记文件 终端安装目录`，使用单个专家的登记定义与同目录同名源程序。核对受控编译回执、生成的模型摘要和 `qrs strategy list` 中的策略、市场、周期及参数。构建原件与登记身份都要能在同一存储中复核。只复制策略目录或给规则说明文件计算摘要，无法通过事前登记。

以 `examples/mt5-synthetic/prospective/plan.json` 查看计划字段。实际计划须使用本次构建回执中的模型摘要并显式给出全部实际参数。运行 `qrs experiment register-plan 计划文件`，先从策略目录核对待运行实验，再提交测试器。保存原生运行身份和原件，转换后用同一个实验编号执行 `qrs run verify-bundle` 和 `qrs run ingest-bundle`，两次均指定 `--experiment-id`。

### 隔离演练仅用已有合成原件

在技能根目录用已安装的正式包执行。示例验证历史补录、仅成交证据的限制和同一运行补齐日终账。合成样本没有真实编译原件，不用于新实验登记或真实交易。下方子进程只使用新建的临时存储。

```sh
(
  set -eu
  unset QRS_PROJECT_ROOT QRS_WORKSPACE
  mkdir -p ../../../temp/backtest-ingest
  WORK=$(mktemp -d "$PWD/../../../temp/backtest-ingest/eur.XXXXXX")
  export QRS_STORAGE_ROOT="$WORK/storage" QRS_RUNTIME_ROOT="$WORK/runtime"
  mkdir "$QRS_STORAGE_ROOT"
  SAMPLE=examples/mt5-synthetic
  cp "$SAMPLE/mt5_strategies.json" "$QRS_STORAGE_ROOT/"
  set -- --identity "$SAMPLE/eur/identity.json" --report "$SAMPLE/eur/report.json" \
    --submission "$SAMPLE/eur/submission.json" --deals "$SAMPLE/eur/deals.csv" \
    --registration "$QRS_STORAGE_ROOT/mt5_strategies.json"
  python scripts/mt5_to_bundle.py "$@" --out "$WORK/trades"
  qrs run ingest-bundle "$WORK/trades" --allow-trades-only > "$WORK/import.json"
  RUN=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$WORK/import.json")
  python scripts/mt5_to_bundle.py "$@" --account "$SAMPLE/eur/account.csv" \
    --bars "$SAMPLE/eur/bars.csv" --replay-report "$SAMPLE/eur/replay-report.json" \
    --replay-deals "$SAMPLE/eur/replay-deals.csv" --out "$WORK/full"
  qrs run verify-bundle "$WORK/full"
  qrs run attach-observations "$RUN" "$WORK/full" > "$WORK/attached.json"
  echo "$WORK"
)
```

核对两份回执的实验与运行编号一致。首次仅有已实现余额，补录后有三次日终采样。期初 10,000 欧元，一笔闭仓，净损益 46.50 欧元，期末余额 10,046.50 欧元。年化依据和起点基准报价缺失时保留警告。

## 原件角色

| 角色 | 文件形状 |
|---|---|
| `mt5_report` | JSON 对象含 `configuration`、`report`、`status`。每段的 `run_id` 一致，配置声明 `tester_mode=backtest` 和 `profit_in_pips=false`，状态为 `stopped`。如果终端提供本地 MCP 报告工具，可将所获三个实际对象置于对应键下。转换器直接使用这种机器原生记录。 |
| `mt5_deals` | UTF-8 CSV（允许 BOM），纯买卖成交，按券商原生时间排序。列为 `time,deal_id,position_id,symbol,type,entry,reason,volume,price,profit,swap,commission,fee`。可选 `initial_stop` 记录开仓时挂在原生订单上的止损，原生未挂接时填明确的 `0`。 |
| `mt5_submission` | 可选 JSON，`run.run_id` 及 `config.inputs`。每个输入为单一 `键=值` 文本，保留原生名称。登记过的参数接受严格类型解析，缺席的正规值保留为空。 |
| `mt5_account` | 可选 UTF-8 CSV，列为 `time,symbol,currency,contract_size,balance,equity,position_id,signed_lots,bid,ask`。空仓用一行 `position_id=0,signed_lots=0`。同一日末有多个仓位时每仓一行，各行共享时刻、账户和双边报价，另含 `position_profit,position_swap` 两列。 |
| `mt5_bars` | 与账户文件成对提供。UTF-8 CSV 必需 `time,eligible,open,close`，`eligible=1` 的总数须与报告生成柱数一致。可带 `symbol,period,high,low`。区间内最后一柱收价须与各日最后实际报价的买方价一致。 |
| `mt5_replay_report`、`mt5_replay_deals` | 同配置重跑补采样时成对提供。重跑有自己的原生编号，允许程序位置迁移。各段内的运行号须一致。与旧账逐字段复算，原始成交保持原顺序，初始止损只允许补上此前缺席的值。 |

原生 CSV 使用 `YYYY.MM.DD HH:MM:SS` 的服务器钟面。时间偏移和夏令时规则未证实时，规范包以 `server_clock` 保存，各观察日按同一服务器日历。当日结算时间之后的报价不能回填到日终。本适配器保留单品种、一笔开仓再一笔平仓的仓位合同。初始入金来自原生报告。每个日末按仓位编号与成交重建的在仓清单核对，逐仓用多头买一或空头卖一验证价格浮盈，再加有符号隔夜费，对平原生权益减余额。存在多个仓位时毛敞口取绝对敞口之和，净敞口保留多空方向。独立资金进出和分笔平仓仍需要各自的原生适配。

余额与权益应在每个有报价的交易日分别采样。日终用当天最后实际报价，观察末尾用 OnTester 刷新尚未写出的最后一天。账户中仍有浮动持仓时需要保留权益、余额和确切仓位手数。若程序按柱只更新账户，柱首快照不能充当真实日末。日至时间校验同时使用独立原生行情，防止把周末停盘或采样中断写成多余日账。 [测试器与历史访问](https://www.mql5.com/en/docs/runtime/testing) · [OnTester 事件](https://www.mql5.com/en/docs/basis/function/events)

自包含合成样例 `examples/mt5-synthetic/hedged/` 演示同时持有两个方向的欧元账户，复用 `eur/identity.json` 和 `eur/bars.csv`。该例可核对三日日末权益 10,009.80、10,006.80、10,002.90 欧元，前两日各有两仓。

需要在实验页逐笔复盘时，一并保存原生柱的高低价、品种、周期及逐笔成交编号。测试图与信号周期分别核对。服务器时间不附加未知的 UTC 偏移。切换周期后抽检一笔开仓、一次平仓和一个有仓日的日末手数。仅有开收价的样本可核验日账，无法核验 K 线。

需要年化指标时，事前计划和转换身份须冻结相同的 `performance`，包含 `periods_per_year` 与 `annual_risk_free_rate`。旧实验未登记时保留缺项。MT5 原生夏普单独核对，不能代填 QRS 日终夏普。

对已确认复算假设、日账完整的旧运行，在工作区 `configs/experiments/mt5-posthoc.json` 中列出 `run_ids`（QRS 运行编号数组）、`periods_per_year` 和 `annual_risk_free_rate`。重新加载查询服务后核对列表、详情和原始回执。只展示带“事后复算”标记的派生结果，保留已冻结口径。新运行不自动加入。单个观测不外推，零波动时夏普无定义。

## 独立转换

在技能根目录运行下方命令。转换脚本调用 QRS 包内的转换器，需要匹配版本的 `qrs-sven` 和相应数值依赖，版本要求见[工具包依赖声明](../../pyproject.toml)。仅复制技能目录无法提供这些依赖。转换已有原件时无需启动平台服务，也无需安装或连接 MT5 终端。

```bash
python scripts/mt5_to_bundle.py \
  --identity examples/mt5-synthetic/eur/identity.json \
  --report examples/mt5-synthetic/eur/report.json \
  --deals examples/mt5-synthetic/eur/deals.csv \
  --registration examples/mt5-synthetic/mt5_strategies.json \
  --submission examples/mt5-synthetic/eur/submission.json \
  --account examples/mt5-synthetic/eur/account.csv \
  --bars examples/mt5-synthetic/eur/bars.csv \
  --replay-report examples/mt5-synthetic/eur/replay-report.json \
  --replay-deals examples/mt5-synthetic/eur/replay-deals.csv \
  --out work/mt5-eur-bundle
```

`--identity` 的字段可从示例复制。请求与实际区间使用无偏移 ISO 半开边界。完整覆盖的两组边界相同，停盘日不会改动边界。窗口内实际首末行情仍在原件。提前停止声明 `coverage_status=early_stop`、`termination_reason` 和观测到的实际边界。可用 `--parameter-model examples/mt5-synthetic/parameter-model.json` 代替登记文件。Python 调用 `convert_mt5_to_bundle(...)` 时这两个模型输入和规范身份也可用同形字典。

转换器从显式身份清单读取市场、策略和请求窗口。采样尾部缺少窗口内工作日时，应检验独立交易日历 `expected_sessions` 或原生状态中的实际半开结束边界 `actual_end`。节假日和非常规停市可由独立日历证明。原生早停同时声明 `termination_reason`，实际开始若有差异使用 `actual_start`。仅成交级报告若只提供原请求，元数据将其标为 `native_requested_range` 依据，日终覆盖仍无法核实。登记示例可以直接复制到隔离存储的 `mt5_strategies.json`，原始策略与参数定义留在登记中。

标准表的手续费及佣金是正支出，融资保留现金方向。MT5 成交价已经反映实际撮合，缺乏可比较报价时滑点留空并说明原因。额外每手双边佣金来自冻结身份，一开一平各扣一半，不能重复叠加原生费用。非美元币种使用已证实的原生位数、明确指定精度或受支持的常见货币主单位。完整日账要求已经证明线性合约乘数和成交盈亏在该账户币种下能直接对账。

终端在零成交时可返回简短报告。原报告必须明确给出成交笔数 `deals=0`、闭仓笔数 `trades=0`、净盈亏为零，并且原生成交表只有表头。这时可省略多头和空头闭仓计数；若有其中任何字段，其值须能对平。有成交的报告必须提供两侧计数。完整账户仍逐日核对，原报告缺少的盘中回撤、原生夏普留空，操作员可从警告查到缺项。

若原生报告提供 `rel_drawdown_percent_equity`，在保留原字段时也写入 `native_metrics.max_drawdown_percent`。它表示测试器按原生报价计算的最大相对权益回撤百分比。日终净值回撤独立从验收后的日账复算。

`eur` 样例用欧元计价。一笔完整长仓的价格损益为 50.00 欧元，融资 -1.00 欧元，佣金及费用共 2.50 欧元，期末相对 10,000.00 欧元本金净增 46.50 欧元。第一日的余额 9,999.00 欧元、权益 10,019.00 欧元，分别核对已扣成本与浮动损益。第三日虽无仓位，仍有有效的日终观察。重跑在同一成交记录补记 98.30 的初始止损。

`zero` 样例用空成交表演练零交易，两日均有同源价格，资金始终 10,000.00 美元。仅成交证据使用同一份身份，调用时省略账户和行情。身份中的预期日历用于核对实际观察，未提供观察时自然不生成日账或已观察日期。该等级的原生利润可以核查，日终权益及价差路径留空。零交易胜率没有定义。独立验账、平台导入与补录使用 [标准导入包合同](../bundle-contract.md)。
