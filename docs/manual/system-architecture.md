# 系统架构

本章面向平台开发者与二次开发工程师，深入介绍 QRS 的整体分层、后端领域边界、双端兼容层、独立工作区隔离、命令行控制面与常驻进程托管模型。

## 一、总体分层与数据流

QRS 由 Python 后端领域层、只读 HTTP API、React 前端与轻量进程托管器四部分组成。CLI（Command-Line Interface，命令行界面）负责登记和交易控制，运行服务持续记录事实。实验索引可从冻结工件重建。部署的 `events.sqlite3` 保存原始事件，须保留账本和审计链。网页读取后端投影，本地还支持保存看盘布局和受限恢复可复算的回测明细。

```mermaid
flowchart TB
    CLI["CLI 控制面（qrs）<br/>登记与控制 · 结构化 JSON 输出"] --> SVC["领域服务层<br/>strategy · factor · experiment · deployment · data · brokers"]
    SVC --> DISK["持久记录<br/>DataFeed 分区 · Experiment 工件 · Deployment events.sqlite3"]
    DISK --> REG["SQLite Registry（可重建索引）"]
    DISK --> QS["QueryService（统一只读查询与状态投影）"]
    REG --> QS
    QS --> CLI
    QS --> API["FastAPI 只读接口（默认 18999）<br/>外加受限 rehydrate 恢复端点"]
    API --> WEB["React + TanStack 前端（默认 16888）<br/>单一应用构建：本地工作区 / 公网只读登录"]
    OPS["qrs ops supervise（单一进程托管器）<br/>services.yaml + ops.db"] -.->|"分级托管"| API
    OPS -.->|"分级托管"| WEB
    OPS -.->|"分级托管"| WORKERS["maintenance · deployment_runtime · gateway · notifications"]
```

## 二、后端四领域与核心模块

后端使用 `uv` 管理 Python 3.13 依赖，核心源码位于 `backend/src/qrs/`，围绕四个核心业务领域与基础设施层组织：

| 目录或模块 | 核心职责 |
| --- | --- |
| `contracts.py`、`config.py`、`io.py`、`plugins.py` | 公共 Pydantic 合同模型、运行时路径解析、文件读写与插件发现机制 |
| `workspace.py`、`workspace_git.py` | 独立工作区初始化（`qrs init`）、工作区入口登记与退役（`register` / `retire`）及工作区本地 Git 管理 |
| `data/` | `assets/` 管理不可变版本，`sources/` 接入公开与外部数据源，`pipelines/` 负责合并与看盘调度，`quality/` 负责审计诊断，`research/` 提供 `PITDataPanel` 时点无泄漏读取 |
| `strategy/` | 策略定义、注册、组合、原生薄模板及统一决策核心适配器 |
| `factor/` | 因子定义、内置经典因子、公开来源目录（`library/catalogs/`）、计算引擎（含 Polars / 可选 PyTorch CUDA GPU）与统计评价（`evaluation/`） |
| `experiment/` | `definition/` 负责不可变实验登记与索引，`runs/` 管理执行状态，`backtest/engines/` 适配 VN.py 与 MT5，`artifacts/` 完成标准回测包验账与热温冷存储管理 |
| `deployment/`、`brokers/` | 持续运行、不可变 Release、检查点与恢复归属 `deployment/`；账户合同、本地模拟账户（`simulated`）、盈透证券（`ibkr`）、Alpaca、MT5 协议与对账归属 `brokers/` |
| `analytics/`、`api/`、`cli/` | 统一绩效与交易归因计算、FastAPI 只读查询接口（共享 `QueryService`）及 Typer 命令行控制面 |
| `notifications/` | SQLite Outbox 发件箱、事件合同、工作区配置驱动路由、飞书/Webhook 适配器与独立投递工作进程 |
| `storage/`、`ops/` | 源码内容寻址去重、SQLite 索引工具、声明式进程管家、两级保活与熔断告警 |

后端查询层遵守两条洁净约束：全部复合状态枚举（例如数据的 `audit_state × eligibility`、部署的 `lifecycle × execution_gate × health`）均由后端单一投影函数产出，前端直接展示；列表查询严禁触发 N+1 查库或夹带大体积明细数组。

## 三、两条兼容层与工作区边界

### 3.1 VN.py 主框架与策略兼容层

VN.py 是 QRS 的主交易框架，交易策略优先复用其原生策略模板、历史回测与实时引擎。**策略-回测和部署兼容层**统一输入、决策、状态与回报合同，将资金释放、仓位上限、保护单与收盘约束纳入同一套核心规则，保障回测与持续部署语义一致。单次运行只存在唯一撮合事实来源与最终发单者；已有 MT5 原生程序时可复用其测试器与终端，并遵守同等的登记、冻结与四层验账标准。

### 3.2 部署-券商兼容层

部署与外部券商之间按职责拆分为两层适配逻辑：

- **券商事实适配层（Broker Fact Adaptation）**：负责把外部账户快照、成交回报、官方对账单与外部资金流转换为本地标准账户事实；公共绩效层在此基础上统一计算剔除出入金影响的收益率用于展示，实际权益与风控继续使用真实账户事实。
- **券商指令适配层（Broker Command Adaptation）**：负责把标准交易请求转换为具体券商接口调用，并与部署层共同守住账号停单锁、下单门禁与幂等去重。

### 3.3 平台核心与独立工作区隔离

策略、因子、实验方案、账户配置及机构专属适配保存在独立工作区 `workspaces/local/`（拥有独立本地 Git），用户定制引擎与专属扩展位于 `workspaces/local/extensions/<用途>/`。平台核心与公共回归测试始终不导入用户工作区，工作区通过正式命令和公开合同调用平台能力。

## 四、CLI 控制面与可选依赖

### 4.1 常用命令族

命令行入口为 `qrs`（源码位于 `backend/src/qrs/cli/app.py`），具体参数以 `qrs <子命令> --help` 为准：

| 命令族 | 代表子命令 | 职责 |
| --- | --- | --- |
| `qrs init` | `--dir` / `--with-examples` / `--with-demo` | 初始化独立工作区配置、本地 Git 与可选公开案例 |
| `qrs workspace` | `register` / `retire` / `publish-view` | 显式登记或退役工作区策略、因子、数据合同与部署钩子 |
| `qrs source` / `qrs data` / `qrs universe` | `feeds` / `merge` / `import-feeds` / `audit` / `doctor` / `publish-factor-values` | 管理数据源能力、四步校验合并、自有文件导入、时点标的池与故障诊断 |
| `qrs strategy` / `qrs factor` | `list` / `show` / `validate` / `show-run` | 浏览已注册策略与因子定义、校验纯计算与因果时间、读取因子统计视图 |
| `qrs experiment` / `qrs run` | `register` / `register-batch` / `run` / `verify-bundle` / `ingest-bundle` | 冻结实验合同、执行回测（支持 `full` / `compact` 落盘档位）、验账导入外部回测包 |
| `qrs execution` | `inspect` / `freeze` / `check` / `status` / `audit` / `replay` | 核对独立模拟账户、冻结版本、原单和策略回调 |
| `qrs deployment` / `qrs broker` | `create` / `prepare-release` / `set-state` / `halt` / `resume` / `view` | 管理模拟与实盘部署、冻结发布版本、查看账户事实与停单锁状态 |
| `qrs storage` / `qrs registry` | `report` / `prune --tier warm\|cold` / `rehydrate` | 空间报告、热温冷分层清理、按原合同校验恢复与索引重建 |
| `qrs notifications` | `produce` / `status` / `list` / `preview` / `serve` | 生产通知事件、核对队列与回执、离线预览卡片、运行独立发送进程 |
| `qrs market-watch` / `qrs api` / `qrs ops` | `serve` / `supervise` / `status` / `up` / `down` / `restart` | 刷新三市场看盘、启动只读 API、运行声明式常驻进程管家 |

### 4.2 安装分发与可选依赖

Python 分发包名为 `qrs-sven`（命令与导入名均为 `qrs`），基础包覆盖数据治理、离线因子研究与本地模拟账户。重型依赖通过 optional extras 按需安装：`vnpy`（VN.py 原生回测与部署）、`ibkr`（含 `vnpy` 与 IBKR 网关）、`data`（OpenBB 可选源）、`research`（因子分析工具与 Polars）、`ml`（LightGBM 与 scikit-learn）、`gpu`（PyTorch CUDA）及 `full`（含 data、research、ibkr 和 ml，GPU 需另装）。缺失可选能力时系统直接抛出清晰指引，不静默替换计算后端。

接入盈透时，`ibkr` 与 `full` 都需要按[官方说明](https://www.interactivebrokers.com/docs/tws-api/doc/unique-configurations/updating-the-python-interpreter)在同一环境单独安装 `source/pythonclient` 中的 `ibapi`。冻结前核对实际导入和版本。

## 五、常驻进程托管与通知解耦

生产及长期模拟环境通过 `qrs ops supervise --config <services.yaml>` 统一托管常驻进程。服务清单以声明式 YAML 描述命令数组、健康探针（`http` / `heartbeat` / `process`）与自动日志轮转，运行态统一写入工作区的 `ops.db`：

- **`infra` 级服务**（Web API、前端、维护调度、独立通知发送进程）：异常退出后按指数退避自动拉起，短时间连续崩溃触发熔断并告警。
- **`trading_stateful` 级服务**默认在意外退出后进入 `crashed_locked`，由管家调用停单命令。人工核对持仓与账本后显式解锁恢复。

独立模拟账户可为 `trading_stateful` 显式指定 `reconcile_account` 和 `account` 健康检查。管家只准按既有账户、冻结版本和原账本执行 `start … resume`。账户进程独占发送权，先按原引用查清未决委托，再向策略子进程交付反馈。人工停单、暂停、全部禁写和已用额度随账本保留。网页与通知读取已提交的记录。

行情按用途分配。生成完整分钟的连续线保留席位，保护缺口优先使用双边报价。策略用当时已知的输入决策。即使费用次日才到，账户仍在收到逐笔时核对保护，之后按成交身份补记费用。

通知系统在工作区 `configs/notifications/settings.yaml` 中按需启用，采用“领域事件写入 SQLite Outbox（`produce`）→ 独立受管发送器（`serve`）物理投递”的解耦设计，新部署自动纳入默认订阅并支持 `metadata.notifications` 稀疏覆盖，确保外部网络超时完全隔离在交易与维护主进程之外。

下一章介绍如何按合同扩展插件、数据源、回测引擎与通知渠道：[扩展开发](/docs/extending-qrs)。
