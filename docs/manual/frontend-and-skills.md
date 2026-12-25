# 开发规范

本章总结 QRS 平台修改的职责边界、前端双消费构建与组件规范、仓库内置 Agent 技能体系，以及通往底层架构设计文档的完整索引。

## 一、平台开发与研究任务分离

QRS 将“开展量化研究”与“修改平台核心”清晰隔离：

- **研究任务**：研发策略、挖掘因子、批量对照或管理模拟与实盘部署时，所有用户产出留在独立工作区 `workspaces/local/`，平台核心目录（`backend/src/qrs/`、`frontend/`、`scripts/`）保持只读稳定。
- **平台开发**：通用领域模型、查询层、API 与前端组件严格保持资产中性与通用化，所有公共机制必须能脱离具体策略、账户和本机路径独立说明合同，并通过公开合成样本（如 `workspaces/examples/classic_channel/run.py`）完成端到端回归验证。

代码风格方面，Python 后端执行 `ruff format` 与 `ruff check`，模块、类与函数头部编写简明中文 docstring；TypeScript 与 TSX 前端遵循 2 空格多行排版与清晰的组件拆分，前后端接口类型优先由后端 OpenAPI Schema 自动生成。

## 二、前端架构与组件规范

首次打开时按浏览器语言偏好匹配，无法匹配或读取时显示英文。在「设置 → 外观 → 界面语言」选择简体中文、简体中文（中文优先）、English、日本語或 한국어。非英文界面在该设置旁标注 (Language)。两种中文共用同一套翻译，中文优先会省去重复的英文全称。日语和韩语缺译的句子显示英文。个人偏好保存在当前站点，其他同源标签页同步切换。手册按章切换中、英、日、韩四语，两种中文选项共用正文。研究名称和历史记录保留原文。

概览的「查看全部」和数据页的「待处理」共用右侧告警抽屉。默认复制修复指令。勾选「向开发者反馈」后，指令会要求 Agent 先查已有问题，确有必要时再提交脱敏反馈。网页只复制文字，用户自行粘贴给 Agent。使用引导支持 Esc 跳过、左右方向键切换步骤。

### 2.1 双消费构建架构

前端位于 `frontend/`，基于 Vite、React 19、TypeScript、Tailwind CSS v4、TanStack Router 与 TanStack Query 构建，使用 `pnpm` 管理依赖，以同一份源码和 `docs/manual/` 文档源服务两种构建目标：

- **QRS 主应用构建（`pnpm build`）**：本地工作区与公网只读入口共享同一份构建产物，由后端 `GET /api/runtime-config` 在运行时下发访问模式与能力开关。
- **静态官网与文档站构建（`pnpm build:pages`）**：面向 GitHub Pages 的纯静态构建，零 `/api` 依赖，复用官网展示模块、三栏手册阅读器与 `docs/manual/` 正文，支持子路径 `basepath` 与逐页静态 HTML 入口。

### 2.2 组件白名单与界面约定

前端基础控件通过薄导出层统一复用 `frontend/src/components/ui/`（基于 `vendor/next-shadcn-dashboard-starter` 与 `@base-ui/react`）：

| 场景 | 统一复用的组件或库 |
| --- | --- |
| 基础控件（表单、弹窗、抽屉、标签、侧边栏、提示） | `@/components/ui/*`（下拉选择统一使用 `ui/select`） |
| 目录与列表表格 | `@/components/data-table`（内置搜索、动态字段筛选、排序与分页） |
| 页面内同级视图切换 | 基于 `TabsList variant="line"` 的 `ViewTabs`（透明底色与 2px 底部下划线） |
| 金融时序与统计图表 | TradingView Lightweight Charts（净值、回撤、看盘）、按需加载的 Apache ECharts（统计分布） |
| 官网与文档中心 | `/about` 遵循单色几何工程风格；`/docs/*` 使用 `react-markdown`、`remark-gfm` 与按需加载的 Mermaid |

全站界面遵守四条布局约定：

1. **正交侧边栏结构**：顶部独立 `概览`（`/`），中部四个正交分组（策略研究、因子研究、策略部署、基础设施），底部收纳 `文档` 与 `设置`；明暗模式与主题预设集中在 `/settings`。明暗模式默认跟随系统，选定浅色或深色后保持固定。
2. **策略与因子对偶结构**：目录列表页采用同构 `DataTable` 并将全部字段筛选收敛进表格工具栏；定义详情页采用镜像四段结构（双列身份表 → 策略思想或因子公式 → 关联实验表[策略页附关联部署表] → 参数定义表）。
3. **单页驾驶舱布局**：回测详情、部署观察与因子实验采用顶部紧凑身份条、单行细线 KPI 条、12 列横纵等高联动矩阵与底部默认折叠重内容区，保持首屏清爽克制。
4. **零次生附注文本**：通过标题、列名、单位与交互直接表达用途，仅保留影响数据解读的真实事实（缺失原因、滞后声明、口径差异与报错）；数值列统一右对齐并使用等宽数字（`font-mono tabular-nums`）。

## 三、内置 Agent 技能体系

仓库在 `.agents/skills/` 下采用两层正交命名体系，使编程 Agent 在不同任务中自动载入对应边界：

- **`qrs-*` 平台合规层（严格执行）**：规定在 QRS 中修改系统、执行研究入库、治理数据、验账外部回测与管理部署的硬流程与契约红线。
- **`research-*` 研究方法层（按课题自由选用）**：沉淀特定研究范式的科学方法、防未来数据核查与深度归因工具。

| 层级 | 技能名称 | 适用场景 | 核心定位 |
| --- | --- | --- | --- |
| 平台合规 | `qrs-development` | 修改 QRS 核心后端、API、数据内核与前端 | 约束开发与研究分离、四领域模型、数据与进程红线及前端白名单 |
| 平台合规 | `qrs-market-watch` | 切换看盘布局、管理自选和预览手写指标 | 核对配置版本、行情覆盖与绘图结果，按需要转入正式研究 |
| 平台合规 | `qrs-workflow` | 在 QRS 内开展策略回测、参数对照与因子实验 | 规范登记对象、标准 `DataFeed` 只读引用、实验冻结与网页目录核验 |
| 平台合规 | `qrs-data` | 接入外部与自有数据、构建 PIT 标的池与排查数据异常 | 规范三层数据资产、传输策略、调度依赖、`PITDataPanel` 与 `qrs data doctor` |
| 平台合规 | `qrs-backtest-ingest` | 接入 MT5 等外部回测引擎、离线验账与批量同步 | 规范 Canonical v1.1 打包、四层会计核验与目录端到端验收 |
| 平台合规 | `qrs-deployment` | 模拟与实盘上线、`qrs ops` 进程维护、对账与告警排查 | 规范 `Release` 冻结、下单安全门禁、进程拓扑与券商权威对账 |
| 研究方法 | `research-factor` | 因子设计、防未来数据核查与样本外衰减归因 | 聚焦纯计算因果、数据质量先行、横截面/事件型统计检验与冗余排查 |
| 研究方法 | `research-futures-attribution` | 单品种期货、连续价格或差价合约策略深度复盘 | 核验半年、一年与三年实验，归因周月收益、市场状态与回撤来源 |

## 四、深入契约文档索引

本手册卷三面向开发者概述系统架构与扩展路径；如需查阅逐字段数据结构、边界约束与协议细节，请直接阅读公开仓库中的长期契约文档：

- [核心原则（Principle.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Principle.md)：共同语言、长期边界与平台和工作区的贡献原则。
- [总体架构（Architecture.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/Architecture.md)：模块边界、配置体系与数据流总览。
- [安装与首次验证指南（GettingStarted.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/GettingStarted.md)：依赖扩展、合成案例验收与本地启动步骤。
- [数据源设计（DataFeed.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/DataFeed.md) · [标准回测包合同（BacktestEngineCanonical.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BacktestEngineCanonical.md) · [策略双端一致（StrategyCoreParity.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/StrategyCoreParity.md) · [因子研究设计（FactorResearch.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/FactorResearch.md) · [部署与券商适配（BrokerDeployment.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/BrokerDeployment.md) · [通知系统设计（Notifications.md）](https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/design/Notifications.md)。
