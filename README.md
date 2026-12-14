<p align="center">
  🌐 <strong>🇨🇳 中文</strong> · <a href="README.en.md"><strong>🇺🇸 English</strong></a> · <a href="README.ja.md"><strong>🇯🇵 日本語</strong></a> · <a href="README.ko.md"><strong>🇰🇷 한국어</strong></a>
</p>

> **早期预览版（Early Preview）**：QRS 处于活跃演进阶段，欢迎用你的 Coding Agent 本地体验、提出 Issue 或一起参与共创（网页界面已支持中 / 英 / 日 / 韩四语即时热切换，完整手册当前提供中文版）。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/qrs-banner-light.svg" />
  <img src="docs/assets/qrs-banner-light.svg" alt="QRS · 为 Coding Agent 而构建的量化研究工作区" width="100%" />
</picture>

# QRS：为 Coding Agent 而构建的量化研究工作区

🌐 [官网](https://qrs.sven-li.com/) · 🎬 [演示视频](https://qrs.sven-li.com/media/qrs-launch-zh.mp4) · 📖 [在线手册](https://qrs.sven-li.com/docs/tldr) · 🤖 [llms.txt](https://qrs.sven-li.com/llms.txt) · 🤝 [贡献指南](CONTRIBUTING.md)

**QRS**（*Quant Research System*，量化研究系统）是**为 Coding Agent 而构建的开源量化研究与交易工作区**。使用 Claude Code、Codex、DeepSeek Harness（`dsh`）、WorkBuddy、Cursor、Windsurf、OpenCode 或 Antigravity，将市场假设转化为可复现的因子研究、策略回测与持续运行的交易策略。

使用 QRS 时，研究员专注市场假设、交易规则和复盘判断，把数据入库、代码编写、回测执行和异常排查交给自己的 Coding Agent。仓库内置完整的工作指引（Skills）、防泄漏数据校验与冻结合同约束；你在对话里提出研究想法，跑完后打开只读网页复盘图表和账本即可。

## 从一句话开始

在能够读写本机目录并执行终端命令的编程 Agent（例如 Claude Code、Codex、DeepSeek Harness、WorkBuddy、Cursor、Windsurf、OpenCode 或 Antigravity）中，直接发送下面这段话：

```text
帮我把 https://github.com/Sven-LI-sankyuu/QRS 部署到本地，跑通自带的案例并启动网页，确认我能打开页面查看实验结果。
```

自带的离线合成案例可直接走通因子检验、VN.py 策略回测与本地模拟运行；接入外部行情或券商账户时再按研究需要配置。你的策略源码、私有数据和券商凭据全部保存在本机独立工作区，QRS 平台本身纯本地运行。

> **有疑问直接让 AI 帮你读仓库**：不确定某个概念或想确认 QRS 能不能跑你的想法？直接把仓库链接 `https://github.com/Sven-LI-sankyuu/QRS` 与索引页 `https://qrs.sven-li.com/llms.txt` 发给 ChatGPT、Claude、DeepSeek、WorkBuddy 或任意支持联网读仓的 AI 助手，用大白话直接提问即可。

## 演示视频与界面预览

<a href="https://qrs.sven-li.com/media/qrs-launch-zh.mp4">
  <img src="docs/assets/qrs-teaser-20s.gif" alt="QRS 20 秒产品精华演示：因子验真、K 线买卖复盘与盘中回撤对比（公开示例）" width="100%" />
</a>

> 点击预览图或链接观看 88 秒完整有声演示片：[中文版（MP4）](https://qrs.sven-li.com/media/qrs-launch-zh.mp4) · [English（MP4）](https://qrs.sven-li.com/media/qrs-launch-en.mp4)

<img src="docs/assets/preview-backtest.png" alt="QRS 单资产 K 线复盘驾驶舱：叠画策略冻结通道上下轨、买卖标记、成交理由与收益回撤双子图（公开示例）" width="100%" />

<img src="docs/assets/preview-portfolio.png" alt="QRS 多资产 4h 组合复盘：多标的走势对比、盘中与日终回撤对照及交易活动定位（公开示例）" width="100%" />

<img src="docs/assets/preview-factor.png" alt="QRS 两行紧凑因子研究驾驶舱：候选排行、6 格核心指标、分层累计净值与分组均收益（公开示例）" width="100%" />

[手册阅读器预览](docs/assets/preview-docs.png)

## 四个核心概念与平台能力

| 核心概念 | 在 QRS 中承载的内容 |
| --- | --- |
| **策略 · Strategy** | 完整交易规则、仓位管理、止盈止损与多因子组合逻辑 |
| **因子 · Factor** | 按状态型与事件型归类的可复用市场特征，携带最早可用时间与统计检验 |
| **实验 · Experiment** | 封存代码、数据版本、区间、参数与交易成本的不可变研究快照，支持多组并排对比 |
| **部署 · Deployment** | 绑定本地模拟账户、券商模拟盘或实盘账户的持续运行安排，独立管理参数与下单门禁 |

平台当前已落地的主要能力包括：

- **从成交回看决策**。在全屏工作台调整三行比例，对照行情、账户回撤与实际持仓。通道突破和双均线记录的指标直接叠在 K 线上，临时参考线单独标注。

- **同源交易主线**：以 **VN.py（VeighNa）** 为主交易框架，使策略在历史回测与持续部署中复用完整交易规则；支持通过标准回测包验账导入 **MT5（MetaTrader 5）** 等外部引擎结果。
- **内置因子库与可选加速**：内置经典因子及 **Alpha158**（158 项）、**FactorMiner**（110 项）公开目录（Alpha101 可让 Agent 参考 [arXiv:1601.00991](https://arxiv.org/abs/1601.00991) 在工作区按需复现；外部 TradingView Pine 指标公式同样可交给 Coding Agent 直接转写为防泄漏的 Python Factor 或策略规则，复用完整统计检验、回测与部署链路），支持可选 Polars、机器学习（LightGBM / scikit-learn）与 PyTorch CUDA GPU 计算后端。
- **防泄漏统一数据池**：支持公开行情、券商源与自有 CSV / Parquet 文件正式入库，Excel 由 Agent 转换后导入；提供历史时点标的池（Point-in-Time Universe）、历史修订拦截与热温冷分层存储。
- **只读观察与独立通知**：模拟与实盘部署网页保持严格只读观察，通过三维状态呈现生命周期、下单门禁与运行健康，收益展示自动剔除外部出入金影响；可选启用独立通知服务推送飞书或 Webhook 告警与收盘摘要。

## 你可以这样提问

向 Agent 提任务可粗可细，完全按你的习惯决定。随口抛出简短想法时，Agent 会按平台默认规矩补齐样本外切分与成本假设；有明确要求时，也可以一次指定时间段、过滤条件和风控参数。

**把网上热门策略或 TradingView 指标拿来验真**

```text
帮我把 TradingView 上常用的 SuperTrend 和 Squeeze Momentum 指标转写成防泄漏的 Python 因子，在美股样本外测试并计入手续费与滑点，看看真实表现和主要回撤出在哪里。
```

**简短试测一个策略想法**

```text
帮我用 SPY 日线测一下双均线策略，看看整体表现和主要回撤出在哪里。
```

**指定区间与条件做严谨对照**

```text
给刚才的双均线策略加上波动率过滤，保留原实验做对照。用 2018 到 2022 年选参数，2023 年以后留作样本外，计入手续费和滑点，对比改进前后的回撤和换手。
```

**检验因子是否有用**

```text
帮我看看“过去 20 天涨幅叠加上涨日放量”在美股里有没有选股效果，做成因子测一下。
```

**导入自己的数据文件**

```text
帮我把本地的 data/futures_daily.xlsx 转换后导入系统，检查日期连续性和缺失情况。
```

**接入模拟盘持续观察**

```text
刚才那个趋势策略回测不错，帮我接到模拟账户先跑着观察，下单开关先保持关闭。
```

**定制图表或生成专题研究网页**

```text
帮我把刚才几组对照回测重新画成带回撤区间标注和月度收益热力图的图表，再给这个专题研究创建一个独立的 HTML 网页给我阅读。
```

**查看收盘摘要与告警回执**

```text
帮我预览一下模拟盘今天的收盘摘要，顺便核对今天的提醒有没有正常送达。
```

## 研究留在独立工作区

你的策略、因子、实验方案与账户配置保存在独立工作区，由工作区自己的本地 Git 管理版本，与平台核心源码清晰隔离。每次实验完整封存当时的代码、数据与参数，数据缺口、口径冲突与运行异常均直接呈现。

## 与常见量化及 AI 交易项目的定位分工

| 项目 | 核心定位 | 与 QRS 的关系与差异 |
| --- | --- | --- |
| **VN.py（VeighNa）** | 程序化交易框架与券商网关基础设施 | QRS 的主交易引擎底座，在回测与持续部署中直接复用其交易规则执行能力 |
| **Qlib** | 面向机器学习量化投资的研发平台 | 偏重模型训练与预测流程；QRS 聚焦“Coding Agent 协作 + 冻结合同 + 交易部署观测”，并内置公开 Alpha158 公式目录 |
| **RD-Agent** | 自动化因子与模型研发 Agent | 自带自动研发循环；QRS 保持客户端与模型中立，服务用户自选的通用 Coding Agent |
| **TradingAgents / Vibe-Trading** | 多 Agent 决策模拟与对话式交易工具 | 侧重自然语言交易编排与入门工具；QRS 侧重确定性防泄漏数据池、账本对平验账与长期实盘观察 |
| **QRS** | **为 Coding Agent 而构建的量化研究工作区** | 提供金融领域专用 Harness（数据池、冻结合同、Skills、只读复盘驾驶舱与安全部署门禁） |

## 常见问题（FAQ）

- **QRS 和 VN.py 是什么关系？** VN.py 是 QRS 默认复用的主回测与实盘交易框架；QRS 在其上层提供统一防泄漏数据池、实验登记冻结、因子统计、多引擎统一验账（含 MT5 标准回测包导入）、只读复盘界面和持续部署安全门禁。
- **QRS 支持哪些 Coding Agent 与大模型？** QRS 完全保持模型与客户端中立。任何可读写本地目录并执行命令的 Coding Agent（如 Claude Code、Codex、DeepSeek Harness、WorkBuddy、Cursor、Windsurf、OpenCode、Antigravity）均可通过内置 `.agents/skills/` 与 `qrs` CLI 直接驱动。
- **如何防止回测和因子研究出现未来数据泄漏？** 所有行情、财务、宏观与成分表统一经 `DataFeed` 与 PIT（Point-in-Time，历史时点可知）读取器进入研究，严格记录并校验每条记录的 `available_at`、交易日历与标签成熟时刻，并冻结精确数据版本与代码摘要。
- **我的策略代码、私有数据和券商凭据安全吗？** 全部策略、因子、自有数据与券商凭据仅保存在本机独立工作区；QRS 纯本地运行，部署网页严格保持只读观察，默认关闭下单权限。

<details>
<summary><strong>开发者与快速 CLI 参考（展开查看安装、运行与命令速查）</strong></summary>

### 环境准备与自带案例

要求 Python 3.13、`uv`、Git，前端 Node.js 与 `pnpm` 版本以 `frontend/package.json` 为准。在仓库根目录执行：

```bash
# 1. 安装后端（含 VN.py 主框架扩展；仅用数据与离线因子可安装 ./backend）
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'
# 2. 跑通自带零密钥合成案例（因子检验 + VN.py 回测 + 本地模拟部署）
.venv/bin/python examples/classic_channel/run.py ./workspace
export QRS_WORKSPACE="$PWD/workspace"
# 3. 构建并启动网页（默认访问 http://127.0.0.1:16888）
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
.venv/bin/qrs api serve        # 终端一（继承同一 QRS_WORKSPACE）
pnpm --dir frontend start      # 终端二（继承同一 QRS_WORKSPACE）
```

### 常用 `qrs` 命令速查

| 命令族 | 代表子命令 | 用途 |
| --- | --- | --- |
| `qrs init` | `--dir` / `--with-examples` / `--with-demo` | 初始化独立工作区及可选案例与合成演示数据 |
| `qrs workspace` | `register` / `retire` | 显式登记或退役工作区策略、因子、数据合同与钩子 |
| `qrs data` / `universe` | `feeds` / `merge` / `import-feeds` / `doctor` | 管理标准数据源、四步校验合并、导入自有文件与诊断 |
| `qrs strategy` / `factor` | `list` / `show` / `validate` / `show-run` | 浏览策略与因子目录、校验纯计算与因果时间 |
| `qrs experiment` / `run` | `register` / `run` / `verify-bundle` / `ingest-bundle` | 冻结并运行实验、验账导入 MT5 等外部标准回测包 |
| `qrs deployment` / `broker` | `create` / `prepare-release` / `set-state` / `view` | 管理模拟与实盘部署、冻结发布版本与账户状态 |
| `qrs storage` | `report` / `prune --tier warm\|cold` / `rehydrate` | 空间报告、热温冷清理与按原合同核验恢复 |
| `qrs notifications` / `ops` | `produce` / `preview` / `serve` / `supervise` | 通知事件生产、离线预览、独立投递与常驻进程托管 |

详细参数以 `qrs --help` 与各子命令帮助为准；完整安装、可选扩展（`ibkr` / `data` / `research` / `ml` / `gpu`）与验收步骤见 [安装与验证指南](docs/GettingStarted.md)。

公开因子输入与数值复用示例：`python examples/factor_research/run.py --workspace /absolute/empty/workspace`，需要已安装 QRS 及研究依赖；全过程使用合成数据并通过正式 CLI 登记、运行和发布。

</details>

双因子到持续模拟示例：`python examples/factor_to_deployment/run.py /absolute/empty/workspace`，使用 CC0 公开美股无公司行动窗口，核对原值发布、同源回测、标准包与重启；`--synthetic` 可改用工程夹具。Binance 数据入口：`qrs data collect-binance binance.spot.1h.raw --symbol BTCUSDT --start 2024-01-01 --end-exclusive 2024-01-04 --archive`，网络下载应在独立直连进程执行。

## 进一步了解

- **面向量化与程序化交易研究员**：[快速上手](https://qrs.sven-li.com/docs/tldr) · [设计理念](https://qrs.sven-li.com/docs/philosophy) · [四个核心概念](https://qrs.sven-li.com/docs/domain-model) · [策略研究](https://qrs.sven-li.com/docs/strategy-research) · [因子研究](https://qrs.sven-li.com/docs/factor-research) · [策略部署](https://qrs.sven-li.com/docs/deployments-and-ops)
- **面向开发者与贡献者**：[系统架构](https://qrs.sven-li.com/docs/system-architecture) · [扩展开发](https://qrs.sven-li.com/docs/extending-qrs) · [贡献指南](CONTRIBUTING.md) · [核心原则](docs/Principle.md) · [总体架构](docs/Architecture.md) · [Agent 研究指引](.agents/skills/qrs-workflow/SKILL.md)

## 致谢与许可

感谢 **[VN.py / VeighNa](https://github.com/vnpy/vnpy)** 的维护者、贡献者及其生态项目，QRS 的主交易路线建立在这些开源成果之上。其他依赖与复用项目见 [第三方致谢](THIRD_PARTY_NOTICES.md)。

QRS 自有代码与文档采用 [AGPL-3.0-only](LICENSE)，其他授权需求见 [商业授权联系](COMMERCIAL.md)。

> **声明**：仅供学术交流使用，不代表任何组织、机构或个人的观点和看法，不构成投资或法律建议。

## 开发验证

```bash
git config core.hooksPath .githooks
bash scripts/check-ci.sh all
```

推送前检查与 GitHub Actions 共用四项作业，按待推送提交创建隔离副本。作业范围、依赖准备与测试目录见 [贡献指南](CONTRIBUTING.md)。

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-zh?name=Sven-LI-sankyuu-qrs-readme-zh&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS README 访问计数" height="36" />
  </a>
</p>
