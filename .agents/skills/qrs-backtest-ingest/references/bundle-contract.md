# 回测规范包 Canonical v1.1

使用一个目录冻结单策略、单次回测；v1.1 支持多品种，v1.0 字段保留用于识别既有单品种原件。现行平台不以本文要求保留旧格式兼容；历史接入通过显式转换记录来源并重新验账，原件保持只读。校验器核对目录和原件身份，按币种记账单位复算逐笔与日终账；引擎适配器从原件核对统计语义、成交配对与日历，平台按已登记策略校验参数。执行时核对各组件实际接受版本，迁移缺口不得靠修改版本标签掩盖。

```text
bundle/
  bundle_meta.json
  trades.parquet
  daily_equity.parquet       # 完整日终层
  daily_positions.parquet     # 可选逐仓明细
  reference_prices.parquet    # 可选同源收盘价
  weights.parquet            # 可选逐日组合权重，v1.1
  orders.parquet             # 可选委托与成交状态，v1.1
  cash_events.parquet         # 可选已兑现现金事件
  raw/                        # 文件清单中的原件
```

## 元数据

`bundle_meta.json` 为 UTF-8 JSON 对象。禁止重复对象键、非有限数和未列字段。下表未标可选的字段均须提供。

| 字段 | 类型与规则 |
|---|---|
| `schema_version` | 本文描述 `"1.1"`；`"1.0"` 为历史单品种格式。工具能辨识的版本与现行入库要求分别核对 |
| `engine_id` | 引擎标识，例如 `mt5`、`tradingview`、`custom` |
| `strategy_id` | 冻结策略标识。入平台时须已登记 |
| `native_run_id` | 引擎运行身份。用于辨识同一引擎运行 |
| `parameters` | 冻结参数 JSON 对象。按策略参数合同另行验证 |
| `market`、`symbol`、`timeframe` | 非空文本。品种须与各行情、成交行相等。市场说明应区分交易合约、差价合约和价格代理 |
| `symbols`、`universe` | v1.1 可替代单 `symbol` 的非空唯一品种数组；同时声明时必须完全一致，全部成交与参考价须属于集合 |
| `capabilities` | v1.1 必填，五项布尔值：`has_daily_equity`、`has_daily_cost_breakdown`、`has_portfolio_weights`、`has_intraday_orders`、`has_tick_drawdown`；须与实际表及列一致 |
| `dataset_id` | 可选的非空数据来源标识。通常引擎名与品种足以定位，另行指定的身份将随冻结核心摘要核对。MT5 按原生品种定位。 |
| `requested_start`、`requested_end` | 冻结请求区间，含开始、排除截止 |
| `actual_start`、`actual_end` | 同样采用半开区间，从原生运行覆盖事实得出。空仓和提前策略平仓仍保持观察边界 |
| `time_basis` | `utc` 或 `server_clock` |
| `initial_capital` | 大于零的账户起始资金，按声明精度保存 |
| `currency` | 3 至 12 位大写币种代码，首位为字母，如 `USD`、`JPY`、`USDT` |
| `currency_decimals` | 账户货币记账小数位，0 至 18 的整数。USD 可用 2，JPY 可用 0 |
| `cost_model` | 非空 JSON 对象，描述行情档位、实际成交价来源、费用及任何额外成本假设。建议填 `execution_model`，并注明信号、价差、隔夜费与执行归因的来源；同时提供 `commission_rate` 与 `contract_size` 时核对逐笔双边名义金额佣金，`commission_rounding_decimals` 可显式冻结每侧费用精度，缺省采用账户币种精度 |
| `native_metrics` | 原生指标 JSON 对象，可空。可选的通用 `net_pnl`、`total_commission`、`total_financing`、`ending_balance` 如有值须与标准表相差至多一个最小货币单位，`closed_trade_count` 必须与成交分片计数完全相等，计数按闭仓分片。原生风险以 `sharpe_ratio`、`max_drawdown_percent` 提供时属于原生统计 |
| `coverage_status` | `complete` 表示实际边界等于请求边界。 `early_stop` 保留请求开始，并将实际截止定位在请求截止前 |
| `terminal_boundary` | 可选。柱级引擎若在排他截止的午夜为前一日末柱记账，可在完整日终包明确声明 `previous_session_close`。账户和参考价须归属日历中最后一天且为午夜的前一日。允许已开仓位在该时刻以 `end_of_test` 结清及对应现金入账。新开仓、常规交易及次日结算继续服从半开区间。记录真实时刻，保留原柱和结算依据。MT5 按原生报价和账户时钟执行。 |
| `termination_reason` | 提前终止必需的文本，例如 `margin_stop_out`。完整覆盖时可省略或置空 |
| `evidence_tier` | `trades_only` 或 `reconciled_daily_equity` |
| `expected_sessions` | 完整层必需，升序无重复交易日数组。应独立来自冻结交易日历、可信原生行情覆盖或明确约定的执行日历。交易层可省略 |
| `model_sha256` | 可选的 64 位小写十六进制模型身份摘要，纳入核心摘要 |
| `performance` | 可选的固定日终年化口径。对象恰含 `periods_per_year` 正整数和 `annual_risk_free_rate` 有限数且大于 −1，0.05 表示年无风险利率 5%。绑定核心摘要。缺省时平台保留可计算的日终原值，年度比率留空 |
| `hypothesis`、`description` | 可选研究说明，纳入整个包摘要。附加观测时应沿用已登记合同的说明 |
| `raw_files`、`table_files` | 非空数组，记录每个文件的原字节数量和 SHA-256。原件记录另有证据角色和范围，见下文 |

所有时间字段应使用同一个时钟。字符串含完整日期、时分秒，可带最长九位小数。UTC 使用 `Z` 或零偏移，例如 `2024-01-02T11:00:00Z`。服务器原生钟面使用无偏移值，例如 `2024-01-02T11:00:00`。也可使用同一时钟的 Parquet 时间类型。禁止在引擎时区未知时填入 UTC 标签。

交易日标签使用 `YYYY-MM-DD` 或 Parquet Date 类型。交易日按市场规则归属，夜盘可能与时间戳的日期不同。已有时刻与日期标签相差最多一天。完整层要求日终账正好覆盖冻结交易日历，且成交和现金事件位于前一日与本日采样边界之间。同一时刻的收盘与次日开盘按各自交易日标签分开。

## 文件清单与保密

每个原件记录包含 `path`、`bytes`、`sha256`、`role`、`scope`。例如：

```json
{"path":"raw/report.json","bytes":812,"sha256":"<实际64位小写摘要>","role":"engine_report","scope":"core"}
```

`path` 写成 `raw/文件名`，所有原件直接放在这一层。稳定角色由适配器定义。报告、源成交、源提交通常使用 `core`，日终采样、行情和复跑证据使用 `observations`。至少有一个核心原件。每个标准表记录只有 `path`、`bytes`、`sha256`，路径就是合同给出的文件名，共同描述实际 Parquet 字节。

文件清单须与目录完全一致。文件是正常文件，目录不使用符号链接，路径没有绝对路径、上级目录或大小写冲突。原件可移交的文本扩展名为 JSON、CSV、TSV、TXT、LOG、HTML、HTM 或 XML。支持 UTF-8 或带字节序标记的 UTF-16。不可直接检查的源件由适配器脱敏并说明来源与转换。

打包前剔除登录凭据、私人机器绝对路径与不必要的账号标识。扫描器检查常见认证字段、密钥材料、本机路径，以及标准表的结构和元数据。扫描只作为额外验证，发布者仍须复核任意引擎的容器内容和文本附件。两个摘要可让适配器或平台识别字节变化。对可读却不懂语义的原始引擎报告，适配器须额外从原件复算金额、数量和覆盖。

## 标准表

标准表使用 Parquet。列集合固定，列顺序可以不同。价格和数量为正数。金额为在账户币种的有限十进制数，整数、十进制 Arrow 类型或落在货币精度的浮点数均可。写入前按来源记账精度处理二进制浮点尾差。校验时转换为最多 38 位的整数最小单位，避免浮点误差累积。带有货币主单位的输入值须与 `currency_decimals` 一致。

### trades.parquet

一行代表一个配对完毕的闭仓分片。某个开仓成交存在分次平仓时，适配器按原始成交与费用合理分配成分片。分片数量加总要与原生参与数量相同。完整原生配对由适配器复算。排序主键为 `exit_time`、`entry_time`、`trade_id`。零成交也要提供带完整列的空表。

| 列 | 规则 |
|---|---|
| `trade_id`、`symbol` | 该包内唯一分片标识、冻结集合中的品种代码 |
| `entry_time`、`exit_time` | 原生开平时刻。窗口内允许同毫秒开平 |
| `entry_session`、`exit_session` | 开平的归属交易日，顺序与生命周期一致 |
| `side` | `long` 或 `short` |
| `quantity`、`entry_price`、`exit_price` | 正分片数量与买卖成交价；`exit_reason=delisting` 的有证据退市现金清算允许 `exit_price=0`，其他原因继续要求正价格 |
| `gross_pnl` | 按原生价和账户币种的毛损益，允许负值 |
| `commission`、`fees` | 已归因的非负支出，可为空 |
| `financing` | 已归因的融资或隔夜费，按现金流有符号，可为空 |
| `slippage` | 以货币单位表示的独立归因值，可为空。正值为不利，负值为有利。成交价所含差额在归因列展示，账面不重复扣取 |
| `other_cash_adjustment` | 已知有符号的其他或尚未细分的账面调整。没有这类调整时为零 |
| `net_pnl` | 可核验的实际净损益。等于毛损益减已归因佣金、费用，加已归因融资和有证据的其他调整。成本归因为空时继续保留为空 |
| `unknown_cost_reasons` | JSON 对象字符串。每个空成本列填一个原因。非零 `other_cash_adjustment` 需以同名键记载来源。无需说明时为 `{}` |
| `exit_reason` | 明确的稳定原因标识，例如 `signal`、`end_of_test`、`margin_stop_out`、`unknown` |
| `entry_cash_pnl` | 该分片开仓时实际计入已兑现余额的金额，可取零，按现金流有符号 |

独立模型将滑点直接扣进现金时，金额须在费用或其他现金调整列体现并说明来源。只有已知总净额、且个别费用无法拆分时，用明确有证据的残余归到账面调整，具体费用列保留空值。追加模型成本须与原生金额分开说明，并具有可复查的金额或预先约定规则。

### daily_equity.parquet

可选逐日费用列为 `total_pnl`、`commission`、`slippage`、`net_pnl`，完整提供时逐日验证毛额减费用等于净额及权益变化；缺列时净收益与回撤仍可读取，扣费前归因以原因说明其缺失。

整档日账使用 `session_date`、`as_of`、`cash`、`equity`、`unrealized_pnl`。每交易日一行，按日和时刻严格升序。这里的 `cash` 是期初本金加已兑现效果的账户余额。现金证券的原始可用现金如扣过购买名义本金，适配器须转换为与已兑现盈亏一致的余额口径。

每日现金等于期初资金加截至当日实际账面结算。无独立现金事件表时，在开仓日记 `entry_cash_pnl`，在平仓日记该分片净额减已在开仓计入的数额。每日 `equity = cash + unrealized_pnl`，空仓时浮盈亏为零。最终快照须已经反映全部闭仓和期末自动清算，现金与权益相等。全段外部入金、出金以及无法逐笔归属的独立调整暂超出本版本范围。

### daily_positions.parquet

可选明细列为 `session_date`、`trade_id`、`quantity`、`marked_pnl`，排序键为日加分片标识。每个在仓分片当日计一行，方向取对应成交分片，数量为正。每日集合须与采样时刻仍在仓的分片完全一致。当日 `marked_pnl` 求和须与日终浮盈亏相等。盘中开平且日末已平的分片不写入当日日末持仓。

### reference_prices.parquet

可选同源收盘表，列为 `session_date`、`as_of`、`symbol`、`close`，收盘价为正，日和时间严格升序。完整层中日序列及采样时刻逐行与日终权益表相同。用同一个品种的同源收盘事实作为价格对照。

### cash_events.parquet

适用于有跨日、预付或分段结算的交易。列为 `event_id`、`event_time`、`session_date`、`trade_id`、`kind`、`amount`。事件标识唯一，按时刻和标识排序，与对应闭仓分片生命周期一致。 `entry` 类型事件对齐分片开仓时刻和交易日，其合计等于 `entry_cash_pnl`。其它类型可描述已归属分片的价格结算、融资或费用。每个分片的事件金额和最终净盈亏须相等，日终现金使用事件实际归属日。v1 保持期初资金单一，禁止资金进出事件。

### weights.parquet 与 orders.parquet

权重列为 `session_date`、`symbol`、`weight`，按日和品种排序且主键唯一，覆盖全部日终日期，权重必须为有限数。默认总敞口与净敞口上限为 1；可在 `cost_model.weights_constraints` 冻结 `gross_limit`、`net_limit` 与可选 `target_sum`，验证每日绝对权重之和、净权重及目标合计。空仓以真实零权重记录，空值拒收。

委托列为 `order_id`、`symbol`、`submitted_at`、`filled_at`、`status`、`quantity`、`filled_quantity`，按提交时刻与编号排序。状态取 `submitted / filled / partial / cancelled / rejected`，数量及成交时刻须与状态一致；提交与成交均处实际覆盖内，成交不可早于提交。

## 四层验账与受控对照

第一层按最多38位整数最小货币单位核对逐笔、逐日现金、权益和持仓恒等式，完整覆盖冻结日历。第二层核对原生总量，并强制 `native_metrics.tick_max_drawdown_percent >= 日终最大回撤绝对值`；成交必须处实际窗口内，零成交胜率、零回撤卡玛与无负波动索提诺保持空值并在回执给出原因。

第三层用 `compare_engine_bundles.py LEFT RIGHT --stage A` 核对冻结 OHLC 摘要、参数、品种方向、数量、时刻与成交价，要求价格差不超过一个最小跳动，逐笔毛盈亏及期末净值相对误差小于 `1e-4`。阶段 B 加 `--stage B --baseline-left ZERO_LEFT --baseline-right ZERO_RIGHT`，须先通过同一双引擎的零摩擦基准；按生命周期匹配计算信号、成交价格、显性费用与未解释残差，要求残差占初始资金小于 `0.0005`，`cost_model.friction_sources` 逐项记录来源。禁止把不同引擎名称套在同一组模拟结果上充作对照。

VN.py 已结清冻结目录可用 `vnpy_to_bundle.py RUN --identity IDENTITY.json --out NEW_BUNDLE` 导出；身份文件显式提供时钟、区间、账户币种精度与成本合同，工具保存完整原生表、先进先出配对成交并运行同一验账器。期末未结清或费用舍入无法对平时明确拒收，原目录保持只读。

第四层用 `verify_strategy_sync.py` 沿策略目录核对实验、文件权益、账户图表与比较接口；详情锚定原始资金，对比按共同日期起点重新归零定基，逐点误差小于 `1e-9`。浏览器另核对实际图表输入及画布。完整日终验收回执为 `verified_complete`。

## 证据等级、回执与复用

`trades_only` 从算明白的逐笔只支持已兑现现金。正式命令默认要求完整日终，显式指定 `--allow-trades-only` 才登记仅成交包。没有日终权益、日终持仓等资格，CLI 与 JSON 回执均说明缺口。期末无交易时胜率保留数学无定义。提前终止和强制平仓都会单独警告。 `reconciled_daily_equity` 需有完整日历和日终结算，缺少可选逐仓及参考行情时保留警告。原生风险统计与根据完整日终权益算出的风险统计分别引用。

独立命令与可导入接口如下：

```bash
python scripts/validate_bundle.py /path/to/bundle
```

`verify_external_bundle(bundle_dir)` 返回 `VerifiedBundle`。包含 `meta`、`trades`、`daily_equity`、`daily_positions`、`reference_prices`、`cash_events`、`content_digest`、`core_digest`、`warnings`。未给出的可选表取 `None`。命令成功输出 JSON 回执，缺口同时写标准错误。拒绝时返回状态码 2 和错误码，可能涉及秘密的输入值不回显。

整包摘要覆盖规范化后的元数据与其全部文件清单。核心摘要仅绑定核心元数据、模型摘要、标准成交表与 `scope=core` 原件，排除新增采样、证据等级、独立日历和研究说明。补录用核心摘要核对同一次原生运行。发布入库应在原子发布前再次校验实际暂存工件，以识别验证后又被改掉的文件。

数学上可接受的年化配置仍须通过平台已登记的绩效合同。QRS 当前的注册边界为每年 1 至 100,000 期，年无风险利率 −0.20 至 1.00。这些区间在平台导入时单独验收，保留超界错误与源值，不改写便携包。
