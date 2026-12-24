# 多引擎回测统一存储、兼容与误差检验设计

日期：2026-12-03。本文档定义 QRS（Quant Research System，量化研究系统）在平权回测引擎架构下的统一结果保存机制、跨版本只读兼容方案与四层误差检验规程，适用于 VN.py（VeighNa）、MT5（MetaTrader 5）、TradingView 及未来接入的任意回测引擎。

## 设计原则与术语收口

1. **引擎平权，淘汰“内外部”二元命名**：所有回测引擎通过统一的 `BacktestEngineAdapter` 接入 QRS，仅按引擎标识（`engine_id`）与声明能力（`capabilities`）区分，不划分“内部特权格式”与“外部二等格式”。对应平台合规技能统一命名为 **`qrs-backtest-ingest`（QRS 回测入库与验账协议）**，替代历史名称 `external-backtest-import` / `backtest-ingest`。
2. **原生事实永不丢弃，公共事实统一口径**：每个引擎保留完整原始输出与校验摘要，同时投影到同一套规范事实表供查询、画图与跨引擎对比消费；缺少某项明细时如实标注缺口，严禁填零伪造。
3. **历史数据零改写**：既有 3,300 余条历史 VN.py 与 MT5 实验目录保持只读不动，全部兼容逻辑收敛在读时适配层。

## 三层保存与兼容架构

```mermaid
flowchart LR
    subgraph Engines["平权回测引擎"]
        E1["VN.py (默认)"]
        E2["MT5 (期货等推荐)"]
        E3["TradingView / 自研引擎"]
    end

    subgraph Storage["三层结果保存架构"]
        L1["第一层：不可变原生证据 raw/<br/>原件报告 / 成交 / 委托 / 权重 + SHA-256"]
        L2["第二层：规范事实层 Canonical v1.1<br/>bundle_meta + trades + daily_equity<br/>+ 可选持仓/权重/委托/现金事件/参考价"]
        L3["第三层：读时兼容适配层<br/>BacktestEngineAdapter 投影<br/>(零改写兼容历史 3,300+ 运行)"]
    end

    subgraph Verify["四层误差检验门禁"]
        V1["1. 单引擎会计恒等式"]
        V2["2. 原生报告保真与物理不等式"]
        V3["3. 跨引擎受控基准与残差归因"]
        V4["4. 存储到页面端到端零误差"]
    end

    E1 & E2 & E3 --> L1 --> L2 --> V1 --> V2 --> L3 --> V4
    L2 -.->|"新引擎接入或双引擎对照"| V3
```

### 第一层：不可变原生证据层（`raw/`）

所有引擎产物在打包或落盘时冻结原件字节，并在文件清单中登记字节数、SHA-256（安全散列算法 256 位）摘要、证据角色（`role`）与范围（`scope`：`core` 核心成交报告或 `observations` 日终补充观测）。原件清单严禁包含登录凭据、私密密钥或个人机器绝对路径。

### 第二层：统一规范事实层（Canonical Backtest Bundle v1.1 与现货余仓扩展 v1.2）

在既有单品种标准包 v1（`bundle-contract.md`）的基础上做向下兼容的 v1.1 扩展，使其成为 VN.py、MT5 及全部未来引擎的统一事实载体：

| 组成部分 | 必填等级 | 核心内容与 v1.1 兼容扩展 |
|---|---|---|
| `bundle_meta.json` | 必填 | `schema_version`（`"1.0"` 向下兼容，`"1.1"` 支持多品种与能力声明）、`engine_id`、`strategy_id`、`native_run_id`、`parameters`、`requested_start/end`、`actual_start/end`、`coverage_status`（`complete` / `early_stop`）、`time_basis`（`utc` / `server_clock`）、`initial_capital`、`currency`、`currency_decimals`、`cost_model`、`performance`（年化口径）、`evidence_tier`、`capabilities`、`native_metrics` 与双摘要（`core_digest`、`content_digest`）。v1.1 允许以 `symbols`（或 `universe`）替代单品种 `symbol`，同时继续兼容旧包单 `symbol` 字段 |
| `trades.parquet` | 必填 | 闭仓分片或逐笔成交流水，列集合固定；显式区分 `gross_pnl`、`commission`、`fees`、`financing`、`slippage`、`other_cash_adjustment`、`net_pnl` 与 `unknown_cost_reasons`，未知成本项保持空值并记录原因 |
| `daily_equity.parquet` | 完整日终层必填 | 交易日级 `session_date`、`as_of`、`cash`、`equity`、`unrealized_pnl`，统一以 `initial_capital` 为起点锚定，按冻结日历 `expected_sessions` 严格升序覆盖 |
| `daily_positions.parquet` | 可选扩展 | 日末在仓逐仓明细（含 MT5 对冲账户多仓位场景与多品种组合），汇总 `marked_pnl` 须等于当日 `unrealized_pnl` |
| `weights.parquet` | 可选扩展（v1.1 新增） | 按原始证据区分目标权重与实际权重，分别标明生效或观测时点。目标只用于对照，实际仓位和实际换手须有独立依据 |
| `orders.parquet` | 可选扩展（v1.1 新增） | 盘中委托与状态流转记录，用于执行诊断与拒单/滑点复盘 |
| `cash_events.parquet` | 可选扩展 | 跨日结算、隔夜融资或分段入账的现金流事件表 |
| `reference_prices.parquet` | 可选扩展 | 同源收盘价对照表，与 `daily_equity` 逐日对齐 |
| `open_lots.parquet` | v1.2 必填 | USDT 现货多头分片的余量、入场价、时间、交易日及入场现金变动 |

现货期末持仓使用 1.2，闭仓成交数单独统计。必须同时提供逐日权益、持仓、原生参考价格和现金事件。独立重建数量、入场费、每日浮盈与利润余额，校验至报价精度。UTC 零点的收盘估值归前一天，同一边界的新成交归新一天。原生现金和持仓市值另保存在盘中权益表。此扩展未授权永续资金费入账。

### 能力声明矩阵与解耦展示（消除缺费用拆分的 409 阻塞）

每个规范包与读时适配器显式输出 `evidence_tier`（`trades_only` 或 `reconciled_daily_equity`）及 `capabilities` 布尔映射，前端与查询层严格按能力渲染，避免因为缺少某项次级明细而阻断主曲线展示：

| 能力字段 | 依赖事实表 | 缺失时的合规行为 |
|---|---|---|
| `has_daily_equity` | `daily_equity.parquet` | `true` 时收益与回撤双图必须正常渲染；`false`（`trades_only`）时隐藏日终净值图与日终风险指标并展示证据等级说明 |
| `has_daily_cost_breakdown` | 逐日毛盈亏/佣金/滑点列 | `false` 时扣费前收益叠加与逐日成本拆解区置灰或留空并说明原因，**严禁阻断主收益图与回撤图（消除旧接口 409 缺图）** |
| `has_portfolio_weights` | `weights.parquet` 或多品种 `daily_positions.parquet` | 声明可读的仓位资料。按证据分别展示目标、实际权重或净数量，独立判断明细是否齐备，不决定整页布局 |
| `has_intraday_orders` | `orders.parquet` | 控制诊断区“风险与执行”中的委托统计是否展开 |
| `has_tick_drawdown` | `native_metrics` | 与 QRS 统一日终回撤并列展示，分别注明取样频率（逐 tick 与日终收盘） |

`intraday_equity.parquet` 是可选的真实权益观测，包含带时区的 `at`、实际 `equity`，以及已有证据支持的 `cash/market_value/net_position`。适配器在真实行情或实际估值事件之后记录，不由日终净值插值；`has_intraday_equity` 依据实际时间分辨率声明。日终收益、年化和日终回撤继续沿用原工件。只有同一范围内的日终端点均存在且金额一致时，才核对已观测盘中回撤绝对值不小于日终回撤绝对值；覆盖不足时分别报告并说明原因。极值采样只返回原观测，并保留仓位变化前后的真实点；变化数超过返回上限时要求缩小窗口。

### 第三层：读时兼容适配层

`BacktestEngineAdapter` 为两类存量目录与新规范包提供统一读时投影：
1. **既有 VN.py 目录**（`metrics.json` + `equity.parquet` + `trades.parquet` + `weights.parquet` 等）：读时映射为同一规范视图，期初基线统一取 `metrics["capital"]` 并填充完整 `capabilities`。
2. **既有 MT5 归档与 v1 外部包**：保留既有原件与运行标识，读时按 v1.1 规范视图与能力矩阵输出，兼容历史 `mt5` 扩展统计与对冲持仓。
3. **新增引擎适配器**：只需产出符合 v1.1 的标准包并通过独立校验器，即可零代码修改直接获得全站列表、详情、诊断与跨引擎对比能力。

### 交易绩效与实际换手

新策略回测冻结 `performance.annual_risk_free_rate`（十进制年化值，默认 0.02）与 `periods_per_year`（每年观测期数）。美股 `us-equity-smart-v1` 日线可推导 252，无法推导时显式填写。币安连续现货按协调世界时（UTC）日结，须指定 365。纯因子统计不继承交易账户假设。

实际双边换手按当日买卖成交金额合计计算，不除以二。VN.py 使用账户 `turnover`，其他来源须能从成交、乘数和计价币种核验。每日百分比用成交金额除以前日权益再乘 100，首日分母为冻结本金。累计值取和，日均值包含无成交日，年化值为日均值乘冻结的每年观测期数。真实无成交记零，缺失事实不可补零。汇总和逐日查询使用同一公式，目标仓位变化单独解释。

按决策时权益定仓的无融资多头账户，从本金、已成交流水、费用和按乘数计价的市值核对净账本。已计入成交价的滑点不得再扣。目标上限约束发单计划，实际仓位因跳空等原因越界时，检查频率与调整时点另由策略或部署合同声明。

## 四层误差检验规程

系统将回测结果核验划分为四个互不重叠的层级，严格区分“必须修复的程序错误”与“需要透明披露的建模口径差异”。

### 第一层：单引擎内部会计恒等式（零容忍，退出码 2 拒收）

校验器按 `currency_decimals` 将全部金额转换为整数最小货币单位（最高 38 位十进制整数），彻底消除二进制浮点尾差，强制验证四条恒等式：

1. **单笔盈亏恒等式**：每一行成交满足 `net_pnl == gross_pnl - commission - fees + financing + other_cash_adjustment`（空值按 0 参与加减且必须在 `unknown_cost_reasons` 记录原因）。
2. **逐日现金恒等式**：每一交易日 `cash == initial_capital + 截至当日已兑现净现金流`（有 `cash_events.parquet` 时按事件归属日累计，否则按开仓 `entry_cash_pnl` 与平仓残余累计）。
3. **逐日权益与持仓恒等式**：每一交易日 `equity == cash + unrealized_pnl`；空仓日 `unrealized_pnl == 0`；提供 `daily_positions.parquet` 时 `sum(marked_pnl) == unrealized_pnl`；全部平仓结清后的期末快照满足 `equity == cash == initial_capital + sum(trades.net_pnl)`。
4. **时间与覆盖恒等式**：所有时间使用单一声明时钟（`utc` 或 `server_clock`），禁止在时区未知时伪造 `Z` 后缀；完整层 `daily_equity` 精确覆盖冻结日历 `expected_sessions`，无缺日、无重复、无未来时间；提前终止（如保证金强平 `margin_stop_out`）必须标为 `early_stop` 并填写终止原因。

### 第二层：原生报告与标准表保真核验（适配器正确性）

验证引擎适配器从 `raw/` 转换为标准表时未丢失、截断或错配任何事实：

1. **硬核对总量（允许至多 1 个最小货币单位报表舍入差）**：标准表汇总的 `net_pnl`、`closed_trade_count`、总手续费、总隔夜费与期末余额，须与引擎原生报告（如 MT5 `report.json` / `deals.csv`）逐项对平。
2. **派生指标分口径对照与物理不等式防呆**：原生报告中的回撤或夏普比率往往采用不同采样频率或年化基准，系统将原生指标与 QRS 按冻结 `PerformanceConfig` 重算的日终指标并列展示，同时强制执行物理防呆不等式：
   - **回撤单调不等式**：原生逐 tick 最大回撤必须大于等于日终收盘最大回撤（若日终回撤反超逐 tick 回撤，立即报错排查采样时刻、汇率换算或复权映射错误）。
   - **交易覆盖包含关系**：任意成交的 `entry_time` 与 `exit_time` 必须完全落在 `[actual_start, actual_end)`（或声明的 `terminal_boundary`）之内。
   - **无定义指标不伪造**：零成交时胜率与盈亏比留空，零回撤时卡玛比率留空，无负波动时索提诺比率留空，并在回执中记录数学无定义原因。

### 第三层：跨引擎受控基准与分层残差归因（接入新引擎与跨引擎对比必做）

当接入新回测引擎，或将同一策略分别在两个引擎（如 VN.py 与 MT5）上实现并对照时，必须执行两步受控验证，避免把策略翻译 Bug 误当成正常撮合差异：

1. **阶段 A：零摩擦同源基准对照（排逻辑 Bug）**
   - **受控输入**：向两个引擎喂入完全相同的冻结 OHLC（开高低收报价）K 线数据；关闭滑点、价差与隔夜息（或设为相同的固定每手费用）；固定同一撮合时机（例如信号触发后的次根 K 线开盘价）；运行确定性基准策略（固定日期买卖清单与经典双均线交叉各一份）。
   - **硬门禁阈值**：

| 核对维度 | 阶段 A 通过门禁 | 失败常见根因 |
|---|---|---|
| 成交笔数与方向 | 100% 完全一致（0 差异） | 指标暖机长度、信号边界 `>` 与 `>=`、缺 Bar 处理不一致 |
| 开平仓时间戳 | 完全一致（或仅差已知的 Bar 开始/结束打点约定） | 时区偏移、交易日归属切分或夜盘归日错误 |
| 逐笔成交价 | 误差 `<= 1` 个最小跳动价位（同源开盘价应为 `0`） | 复权口径不一致、合约换月拼接差异 |
| 单笔毛盈亏与期末净值 | 相对误差 `< 1e-4`（万分之一） | 合约乘数、汇率换算或保证金计息配置错误 |

2. **阶段 B：逐项开启真实摩擦的剥洋葱归因（量化合理差异）**
   - 在阶段 A 全绿的前提下，依次单独打开真实行情源差异（如经纪商 CFD 差价合约报价与交易所连续合约）、买卖价差与滑点、佣金与隔夜融资费、以及盘中 tick 级止损/强平，将双引擎总净值差拆解为四项：
     $$\Delta \text{NetPnL} = \Delta \text{信号触发} + \Delta \text{成交价差} + \Delta \text{显性费用} + \Delta \text{未解释残差}$$
   - **通过标准**：未解释残差占初始资金比例 `|Δ残差| / initial_capital < 0.05%`，且前三项差异全部对应到明确的 `cost_model` 或数据源事实并记录在对比报告中。

### 第四层：存储到前端界面的端到端一致校验

从磁盘标准包、后端查询与对比 API 到前端图表渲染执行闭环抽检：
1. **首日锚定一致**：所有引擎的累计收益率起点统一锚定 `initial_capital`，`daily_equity`、后端 `/api/experiments/{id}`（含对比接口）与前端收益/回撤图三方数值误差 `< 1e-9`。
2. **跨引擎对比同口径对齐**：多实验对比严格截取重叠交易日区间，按重叠起点重新归零定基，并同步并列展示各实验的 `engine_id`、`evidence_tier`、`cost_model` 与年化口径差异，确保比较结论真实可靠。

## QRS 统一核心事件回放接入

已归档的 `qrs_parity` 实验保留原生分片、逐笔配对、日终、持仓损益和权重。相同数据的回放器留在测试夹具中，用于核对事件时钟和账户会计。新组合实验使用登记的 VN.py 或工作区引擎。

写入器按原生平均成本分配闭仓来源，并将盯市、融资、分红和退市清算按真实时刻归入相应分片的 `cash_events.parquet`；拆股保留可逆的统一单位换算及原件。独立校验仅对 `exit_reason=delisting` 允许零价清算，普通平仓继续拒绝零价。外部入出金等无持仓归属事件继续拒绝。矩阵路径始终标为 `research_estimate`，完整事实与边界见 `StrategyCoreParity.md`。

## 原生多因子结清样例的发布门禁

`exit_date` 明确安排退出且实际结清的多因子回测，在同一 Run 的 `canonical/` 保存标准包，`canonical-verification.json` 保存验账摘要。发布前从冻结交易日历确定期望日期，独立保留研究输入中的未复权参考价格；以逐笔先进先出分片重建每日数量、利润现金、已发生费用和浮盈，再核对原生权益。`daily_equity.cash` 为标准包的利润余额口径，原生股票账户现金与持仓本金继续保存在 `raw/`。

融资和借券支出保持发生日期，通过 `cash_events` 关联闭仓分片；每日持仓和参考价进入标准包，成本仅从同次原生结果归因一次。股票结清样例仍要求期末结清，现货余仓采用上文的 1.2 扩展；空仓、费用篡改、缺日和错误参考价分别验收。
