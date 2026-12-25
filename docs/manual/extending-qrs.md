# 扩展开发

QRS 将用户策略与因子、外部数据源、回测引擎和通知渠道收拢在明确的合同边界之后。扩展新能力时，只需实现对应适配接口并通过校验门禁，上层查询服务与网页端即可自动复用。

## 一、策略与因子插件扩展

在平台之外扩展策略、因子或定制适配逻辑，系统提供两类正式入口：

### 1.1 标准 Python 插件包

仓库在 `workspaces/examples/` 中提供了两个最小可运行插件模板：

- `workspaces/examples/custom_strategy_plugin/`：演示如何通过标准包入口暴露自定义策略定义、参数 Pydantic 模型与元数据。
- `workspaces/examples/custom_factor_plugin/`：演示如何注册带 `available_at`（最早可用时间）和完整语义说明的自定义因子。

插件随实验冻结代码摘要与依赖版本，安装后通过 `qrs.plugins` 机制被平台发现，无需修改核心仓库代码。

### 1.2 工作区源码与本地定制扩展

日常研究中的策略与因子直接放在独立工作区 `workspaces/local/` 内，通过 `qrs workspace register <kind> <name>` 显式登记，退役旧版本指针时使用 `qrs workspace retire <kind> <name> <version>`（已冻结历史快照与运行事实保持完整）。涉及本机专有协议、定制回测引擎或机构专属券商适配时，统一放入 `workspaces/local/extensions/<用途>/`，经显式配置选择并随实验或发布版本冻结。

## 二、接入新数据源

先区分通用公开供应商协议与用户自有数据：通用接入归属 `backend/src/qrs/data/sources/`，机构专属接入及本机配置留在工作区。完整接入按四步完成：

1. **定义标准 `DataFeed` 合同**：标识严格遵循 `<provider>.<topic>.<frequency>[.<adjustment>]`（例如 `alpaca.us_equity.1d.split`），并在合同中显式固定供应商、数据类型、频率、币种、复权口径、行情范围与时间基准。
2. **实现抓取器或自有文件转换**：产出包含标准时间列、标的列、必填数值列及真实 `available_at` 的数据表；需要自定义代理或直连策略时复用项目的传输封装。
3. **复用标准合并入口**。通过 `data/assets/feed_merge.py` 核对数据口径、重叠历史、日历和可用时间，验证通过后原子发布不可变版本。保留冲突证据，禁止直接修改旧分区。
4. **声明更新调度与依赖**：按需在工作区 `configs/data/feed-schedules.yaml` 中声明刷新频率与依赖顺序，并使用 `qrs data feeds`、`qrs data doctor` 和网页 [数据](/data) 核验覆盖区间与样本数据。

## 三、接入新回测引擎

交易策略优先核验主框架 VN.py 的现成能力；面对 MT5 等原生测试器或自研回测器时，只需产出 **Canonical Backtest Bundle v1.1（规范回测包 1.1）** 即可统一验账并接入同一套复盘界面。

### 3.1 规范回测包结构

| 目录或文件 | 必填级别 | 内容要求 |
| --- | --- | --- |
| `raw/` | 必填 | 原引擎原始报告、逐笔成交、账户快照与同源行情原件字节，清理凭据与本机绝对路径 |
| `bundle_meta.json` | 必填 | `schema_version: "1.1"`、`engine_id`、`strategy_id`、参数、起止区间、`coverage_status`、单一声明时钟（`utc` 或 `server_clock`）、期初资金、币种精度、`cost_model`、`performance`、`evidence_tier`、`capabilities`、`native_metrics` 与全部文件 SHA-256 摘要 |
| `trades.parquet` | 必填 | 闭仓分片或逐笔成交流水，区分 `gross_pnl`、各项费用与 `net_pnl`，未知成本留空并在 `unknown_cost_reasons` 说明原因 |
| `daily_equity.parquet` | 完整日终层必填 | 按冻结交易日历升序覆盖 `session_date`、`as_of`、`cash`、`equity`、`unrealized_pnl`，锚定 `initial_capital` |
| `daily_positions.parquet` / `weights.parquet` / `orders.parquet` / `cash_events.parquet` / `reference_prices.parquet` | 按引擎能力可选 | 存在即在 `capabilities` 中声明为 `true`，并在 `daily_positions` 存在时核对持仓浮盈汇总等于当日 `unrealized_pnl` |

### 3.2 双重校验门禁

新引擎接入上线前需通过两道自动化校验：

- **单包四层验账**：使用 `qrs run verify-bundle` 与 `qrs-backtest-ingest` 技能随附校验脚本，按最小货币整数单位核对会计恒等式、原引擎报告总量一致性及物理不等式（如逐笔最大回撤大于等于日终收盘最大回撤）。
- **跨引擎受控基准**：使用 `compare_engine_bundles.py` 在受控单品种样本上与现有引擎做零摩擦和含摩擦对照，逐项归因成交价、手续费与隔夜费残差。

## 四、接入新通知渠道

通知模块位于 `backend/src/qrs/notifications/`，新增推送渠道只需扩展适配器层：

1. **实现渠道适配器**：在 `notifications/adapters/` 下参考 `feishu.py` 与 `webhook.py` 实现新适配器，将统一内部事件合同（`contracts.py`）渲染为目标平台消息并返回真实投递回执。
2. **遵循时区与故障展示规范**：按工作区配置时区格式化时间，以真实故障边沿时刻作为开始时间，将简明摘要与可折叠的原始技术报错分离。
3. **注册路由并离线预览**：在 `notifications/router.py` 注册渠道路由，由 `incidents.py` 推进告警状态，复用 `store.py` 的投递去重键；上线前先用 `qrs notifications preview-routes` 核对收件范围，再用 `qrs notifications preview --event-file EVENT.json --output OUTPUT` 与 `qrs notifications status` / `list` 核对渲染与队列状态。

## 五、测试与验证纪律

所有开发验证脚本与临时产物统一放入仓库 `temp/` 子目录（如 `temp/test_new_engine/`），保持正式工作区与 Git 历史洁净。每次验证完成后必须检查实际输出的 JSON、Parquet 内容或网页渲染结果，遇到输入缺失、参数不支持或口径冲突时直接抛出明确异常。

下一章介绍前端架构、组件规范与仓库内置 Agent 技能体系：[开发规范](/docs/frontend-and-skills)。
