<p align="center">
  🌐 <strong>🇨🇳 中文</strong> · <a href="docs/readme/README.en.md"><strong>🇺🇸 English</strong></a> · <a href="docs/readme/README.ja.md"><strong>🇯🇵 日本語</strong></a> · <a href="docs/readme/README.ko.md"><strong>🇰🇷 한국어</strong></a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/qrs-banner-light.svg" />
  <img src="docs/assets/qrs-banner-light.svg" alt="QRS · 和你自己的 Agent 一起做量化研究" width="100%" />
</picture>

<h1 align="center">QRS：和你自己的 Agent 一起做量化研究</h1>

<p align="center">
  为 <strong>Coding Agent</strong> 而构建的开源本地量化研究与交易工作区 · 早期预览版（支持中 / 英 / 日 / 韩四语界面）
</p>

<p align="center">
  🌐 <a href="https://qrs.sven-li.com/"><strong>官网</strong></a> ·
  📖 <a href="https://qrs.sven-li.com/docs/tldr"><strong>在线手册</strong></a> ·
  📦 <a href="https://qrs.sven-li.com/docs/data-sources/"><strong>数据源指南</strong></a> ·
  <a href="https://raw.githubusercontent.com/Sven-LI-sankyuu/QRS/main/docs/assets/qrs-teaser-20s.webp"><strong>20 秒演示</strong></a> ·
  🤝 <a href="CONTRIBUTING.md"><strong>贡献指南</strong></a>
</p>

<p align="center">
  <img src="docs/assets/qrs-teaser-20s.webp" alt="QRS 20 秒产品精华演示：数据接入、热门指标实测、K 线成交复盘与盘中回撤对比（公开示例）" width="100%" />
</p>

---

## 从一句话开始

把下面这段话直接发给你日常在用的 Coding Agent（**Claude Code**、**Codex**、**DeepSeek Harness**、**WorkBuddy**、**Cursor**、**Windsurf**、**OpenCode** 或 **Antigravity**）：

```text
帮我把 https://github.com/Sven-LI-sankyuu/QRS 部署到本地，
跑通自带的案例并启动网页，确认我能打开页面查看实验结果。
```

自带的离线合成案例零密钥即可走通因子检验、VN.py 回测与本地模拟运行；你的策略代码、自有数据和券商凭据全部留在本地独立工作区。

> **有疑问直接让 AI 帮你读项目**：把官网 `https://qrs.sven-li.com` 或仓库地址 `https://github.com/Sven-LI-sankyuu/QRS` 发给 ChatGPT、Claude、DeepSeek 或 WorkBuddy，用大白话直接提问即可。

使用 [DeepSeek Harness 研究插件](integrations/deepseek-harness/README.md) 时，将独立工作区放在版本安装目录之外，升级后沿用原工作区。

---

## 你能用它做什么

- **多图看盘**。用一张、两张或四张图对照不同标的和周期，保存自选与布局。看到值得验证的走势，点“交给 Agent 研究”就能复制当前区间和指标参数。
- **刷到策略或网红指标，交给你的 Agent 立刻验真**：把 TradingView 公开指标或交易思路转成防未来数据的 Python 代码，几分钟跑出样本外与扣掉手续费、滑点后的真实表现。
- **TradingView 同源 K 线复盘体验**：基于 TradingView Lightweight Charts，支持全屏专注、自由拖动三行比例、盘中与日终回撤对照；K 线上直接叠画下单时冻结的真实通道值，点击任意成交即刻查看买卖理由。
- **一站式指标与因子研究**：内置 369 项公开公式（按[论文](https://arxiv.org/abs/1601.00991)复现的 **Alpha101**、**Alpha158**、**FactorMiner**）与经典因子，同屏对照分层累计净值、双边换手与滚动 Rank IC；可选 Polars、LightGBM / scikit-learn 与 PyTorch CUDA 加速。
- **整理完备的免费与低成本多市场数据体系**：帮你省去量化里最耗时的找数据、清口径和防泄漏工作。离线演示、Yahoo 公开日线、Binance 历史归档与自有 CSV / Parquet 无需密钥即可起步，按需接入 SEC 财报、FRED 宏观、Alpaca / Massive 美股分钟线与证券主档、MT5 回测包及 IBKR 通道；全部数据经四道校验冻结入池并支持按源独立代理，详见 [数据源与接入指南](https://qrs.sven-li.com/docs/data-sources/)。
- **回测直通模拟实盘，全留自己电脑里**：默认复用成熟的 **VN.py** 交易框架，也支持验账导入 **MT5** 外部回测包；支持飞书 / Webhook 通知，部署网页严格只读且默认关闭下单门禁。

---

## 界面一览

<p align="center">
  <img src="docs/assets/preview-backtest.png" alt="QRS 单资产 K 线复盘驾驶舱（公开示例）" width="100%" />
  <br />
  <sub>单资产 K 线复盘：策略冻结通道上下轨、买卖标记、成交理由与收益回撤双子图（公开示例）</sub>
</p>

<table>
  <tr>
    <td width="50%" align="center" valign="top">
      <img src="docs/assets/preview-portfolio.png" alt="QRS 多资产 4h 组合复盘（公开示例）" width="100%" />
      <sub>多资产 4h 轮动：走势对比、一键下钻 K 线与盘中真实回撤</sub>
    </td>
    <td width="50%" align="center" valign="top">
      <img src="docs/assets/preview-factor.png" alt="QRS 两行紧凑因子研究驾驶舱（公开示例）" width="100%" />
      <sub>因子研究驾驶舱：候选排行、分层累计净值、换手扣费与滚动 Rank IC</sub>
    </td>
  </tr>
</table>

<p align="right"><sub>另可查看：<a href="docs/assets/preview-docs.png">在线手册阅读器预览</a></sub></p>

---

## 试试这样问你的 Agent

提任务可粗可细，简短想法由 Agent 自动补齐样本外切分与交易成本，详细要求则严格按你的参数锁定：

```text
# 验真 TradingView 热门指标
帮我把 TradingView 上常用的 SuperTrend 和 Squeeze Momentum 转写成防泄漏 Python 因子，
在美股样本外测试并计入手续费与滑点，看看真实表现和主要回撤出在哪里。
```

```text
# 给策略加过滤并做严谨样本外对照
给双均线策略加上波动率过滤，保留原实验做对照。用 2018 到 2022 年选参数，
2023 年以后留作样本外，计入手续费和滑点，对比改进前后的回撤和换手。
```

```text
# 接入模拟盘持续观察
刚才那个趋势策略回测不错，帮我接到模拟账户先跑着观察，下单开关先保持关闭。
```

<details>
<summary>查看更多提问示例（单股试测 / 因子检验 / 导入 Excel / 生成专题 HTML 报告 / 收盘摘要）</summary>

- **简短试测**：`帮我用 SPY 日线测一下双均线策略，看看整体表现和主要回撤出在哪里。`
- **检验因子**：`帮我看看“过去 20 天涨幅叠加上涨日放量”在美股里有没有选股效果，做成因子测一下。`
- **导入自有数据**：`帮我把本地的 data/futures_daily.xlsx 转换后导入系统，检查日期连续性和缺失情况。`
- **定制图表与网页报告**：`帮我把刚才几组对照回测重新画成带回撤区间标注和月度收益热力图的图表，再给这个专题研究创建一个独立的 HTML 网页给我阅读。`
- **查看收盘摘要**：`帮我预览一下模拟盘今天的收盘摘要，顺便核对今天的提醒有没有正常送达。`

</details>

---

## 四个核心对象与定位分工

QRS 停用语义混杂的 “Alpha” 层，用四个正交对象串联完整研究与交易：

| 核心对象 | 在 QRS 中承载的内容 |
| --- | --- |
| **策略 · Strategy** | 完整交易规则、仓位管理、止盈止损与多因子组合逻辑 |
| **因子 · Factor** | 带 `available_at` 可知时间与统计检验的可复用市场特征（状态型 / 事件型） |
| **实验 · Experiment** | 封存代码、数据版本、区间、参数与成本的不可变研究快照 |
| **部署 · Deployment** | 绑定模拟或实盘账户的持续运行安排，独立管理发布版本与下单门禁 |

<details>
<summary><strong>与 VN.py / Qlib / RD-Agent / TradingAgents 的定位分工</strong></summary>

| 项目 | 核心定位 | 与 QRS 的关系与差异 |
| --- | --- | --- |
| **VN.py（VeighNa）** | 程序化交易框架与券商网关 | QRS 默认复用的主回测与实盘交易底座 |
| **Qlib** | 面向机器学习量化投资的研发平台 | 偏重模型训练流程；QRS 聚焦 Coding Agent 协作、冻结合同与部署观测（内置公开 Alpha158 目录） |
| **RD-Agent** | 自动化因子与模型研发 Agent | 自带自动研发循环；QRS 保持模型与客户端中立，服务用户自选的通用 Coding Agent |
| **TradingAgents / Vibe-Trading** | 多 Agent 决策模拟与对话式工具 | 侧重自然语言交易编排；QRS 侧重防泄漏时点数据池、账本验账与只读实盘观察 |
| **QRS** | **为 Coding Agent 而构建的量化研究工作区** | 金融领域专用 Harness（时点数据池、冻结合同、Skills、TradingView 复盘驾驶舱与安全门禁） |

</details>

<details>
<summary><strong>常见问题（FAQ）</strong></summary>

- **QRS 和 VN.py 是什么关系？** VN.py 是 QRS 默认复用的主回测与实盘框架；QRS 在其上层提供防泄漏数据池、实验冻结、因子统计、多引擎验账（含 MT5 标准回测包）、只读复盘界面和部署门禁。
- **支持哪些 Coding Agent 与大模型？** 完全模型与客户端中立，Claude Code、Codex、DeepSeek Harness、WorkBuddy、Cursor、Windsurf、OpenCode、Antigravity 等均可通过内置 `.agents/skills/` 与 `qrs` CLI 直接驱动。
- **如何防止未来数据泄漏？** 所有数据经 `DataFeed` 与 PIT（Point-in-Time）读取器进入研究，严格校验每条记录的 `available_at`、交易日历与标签成熟时刻。
- **策略源码、私有数据和券商凭据安全吗？** 策略和非秘密配置可纳入工作区本地 Git。凭据、原始数据和运行存储留在版本库外。部署页只读，浏览器可调整显示偏好。

</details>

<details>
<summary><strong>开发者安装、CLI 速查与本地 CI 验证</strong></summary>

Linux 用户可在仓库根目录执行 [`scripts/web/start-web-stack.sh prepare`](docs/GettingStarted.md#在-linux-一起启动前后端)，再执行 `scripts/web/start-web-stack.sh start`。首次准备会在空工作区复制示例。下方是分别安装和运行案例的方式，两种方式任选一种。

要求 Python 3.13、`uv`、Git，前端 Node.js 与 `pnpm` 版本以 `frontend/package.json` 为准：

```bash
git clone https://github.com/Sven-LI-sankyuu/QRS.git
cd QRS

# 1. 安装后端（含 VN.py 主框架扩展；仅用数据与离线因子可安装 ./backend）
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'
# 2. 跑通自带零密钥合成案例（因子检验 + VN.py 回测 + 本地模拟部署）
.venv/bin/python workspaces/examples/classic_channel/run.py ./workspaces/local
export QRS_WORKSPACE="$PWD/workspaces/local"
# 3. 构建并启动网页（默认访问 http://127.0.0.1:16888）
(cd frontend && pnpm install --frozen-lockfile && pnpm build)
.venv/bin/qrs api serve        # 终端一（继承同一 QRS_WORKSPACE）

# 终端二（继承同一 QRS_WORKSPACE）
export QRS_WORKSPACE="$PWD/workspaces/local"
cd frontend
pnpm start
```

默认先跑上面的十日经典回归。需要全年策略对照、双因子研究、14 标的轮动和已暂停的本地模拟时，另选空目录运行[离线首秀](workspaces/examples/quickstart_showcase/README.md)。它需要数分钟或更长时间。前后端都绑定下方工作区，按 `workspaces/showcase/result.json` 中的链接核验结果。

```bash
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/quickstart_showcase/run.py ./workspaces/showcase
export QRS_WORKSPACE="$PWD/workspaces/showcase"
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
```

| 命令族 | 代表子命令 | 用途 |
| --- | --- | --- |
| `qrs init` / `workspace` | `--dir` / `--with-demo` / `register` | 初始化独立工作区并显式登记策略、因子与数据合同 |
| `qrs data` / `universe` | `status` / `feeds` / `merge` / `import-feeds` / `doctor` | 管理标准数据源、四步校验合并、导入自有文件与诊断 |
| `qrs strategy` / `factor` | `list` / `show` / `validate` / `show-run` | 浏览策略与因子目录、校验纯计算与因果时间 |
| `qrs experiment` / `run` | `register` / `run` / `verify-bundle` / `ingest-bundle` | 冻结并运行实验、验账导入 MT5 等外部标准回测包 |
| `qrs deployment` / `broker` | `create` / `prepare-release` / `set-state` / `view` | 管理模拟与实盘部署、冻结发布版本与账户状态 |
| `qrs execution` | `inspect` / `register` / `freeze` / `history` / `status` / `audit` / `replay` | 独立账户执行，适用于本地撮合与单独授权的外部模拟账户。首次接管、原版恢复与换版分别核验 |
| `qrs storage` / `ops` | `report` / `prune` / `supervise` / `recover` | 存储管理、常驻托管及[服务中断后恢复](docs/design/RuntimeOps.md#服务中断后恢复) |
| `qrs notifications` | `alerts` / `misses` / `preview-routes` / `preview` / `status` / `sources` / `serve` | 查询告警与漏投、核对收件范围、预览卡片、检查进度、巡检来源与发送 |

进阶公开示例与数据入口：
- 拉数前先用 `qrs data status --json` 查看本地版本与异常，用 `qrs data status --symbol AAPL --json` 精确反查标的覆盖，结束日不含当天。
- 独立账户演练使用 Linux 和 `./backend[vnpy]`。在仓库根目录运行 `.venv/bin/python workspaces/examples/protected_equity/run.py temp/protected-equity`，输出路径须尚未创建。示例只接本地模拟，逐次核对历史撮合与实时策略回调，覆盖分笔保护、估值失配、强杀恢复、留仓换策略和人工减仓。查看输出目录的 `verified.json` 和各场次的 `receipts.jsonl`。

- 独立模拟账户用 `qrs execution status` 查当前限制，用 `qrs execution control` 提交停单。一般停单保留已授权的原仓保护，全部禁写连撤单和保护改单也禁止。原部署用 `qrs deployment` 控制。先核实[实际发送者与权限](docs/design/BrokerDeployment.md)，再按[账户恢复依据](docs/design/RuntimeOps.md#工作区与部署身份)核对原单。网页只读。
- 公开因子输入复用，先运行 `uv pip install --python .venv/bin/python './backend[research]'`，再运行 `.venv/bin/python workspaces/examples/factor_research/run.py --workspace /absolute/empty/workspace`
- 两只匿名资产定时轮换，安装 `./backend[vnpy]` 后运行 `.venv/bin/python workspaces/examples/timed_rotation/run.py /absolute/empty/rotation`，核对分次成交、保护改单、重启恢复、反向退出和到期未成交。使用本地模拟与合成数据。

- 双因子到本地模拟，先运行 `uv pip install --python .venv/bin/python './backend[vnpy,research]'`，再运行 `.venv/bin/python workspaces/examples/factor_to_deployment/run.py /absolute/empty/workspace`（`--synthetic` 切换工程夹具）
- Binance 公开数据：`qrs data collect-binance binance.spot.1h.raw --symbol BTCUSDT --start 2024-01-01 --end-exclusive 2024-01-04 --archive`
- 中证价格指数按需准备：`qrs data collect-csi --symbol 000300.SSE --symbol 000905.SSE --start 2026-12-01 --end-exclusive 2026-12-23`；当前保留探索资格，估值定义与历史发布时间仍待核验。
- 独立目录看盘：`qrs market-watch view --session 2026-12-23 --dataset DATASET --source csi`；目录须先登记中证价格指数，可读版本直接复用，不改变默认看盘源。
- 本地模拟按交易日接续使用 `qrs deployment publish-inputs` 和 `qrs deployment authorize-paper-session`，冻结持续入口后用 `qrs deployment run-release DIRECTORY SHA256 --continuous --confirm`。适用范围见[部署手册](docs/manual/deployments-and-ops.md)。
- 部署复盘重建：`qrs deployment build-review-index DEPLOYMENT_ID --revision N`；只生成本地只读工件，不连接券商或改变交易发布。
- 盘后宽度观察：`qrs data collect-breadth YYYY-MM-DD`；只在完整分页和统计必需字段一致后发布。来源维护用 `qrs data source-decision --help`，外部池无归属旧版的精确授权用 `qrs data grant-legacy --help`。
- 交易所现行名录：`qrs data collect-listing sse YYYY-MM-DD` 或 `szse`；日期整包：`qrs data collect-tdx YYYY-MM-DD`；上交所两融明细：`qrs data collect-margin YYYY-MM-DD`。均默认手动，保持探索用途。
- 贡献代码时，每个克隆配置一次 `git config core.hooksPath .githooks`，推送时只做轻量本地检查。官方开源仓对拉取请求和 `main` 推送运行完整验证。以下命令供按需预览、复测或运行全部作业。
  ```bash
  python3 scripts/ci/pre_push.py --preview
  python3 scripts/ci/pre_push.py --quick
  bash scripts/ci/check-ci.sh all
  ```

详细安装与可选扩展（`ibkr` / `data` / `research` / `ml` / `gpu`）见 [安装与验证指南](docs/GettingStarted.md) 与 [贡献指南](CONTRIBUTING.md)。

</details>

---

## 延伸阅读与许可

- **研究员手册**：[快速上手](https://qrs.sven-li.com/docs/tldr) · [数据源与接入](https://qrs.sven-li.com/docs/data-sources) · [设计理念](https://qrs.sven-li.com/docs/philosophy) · [策略研究](https://qrs.sven-li.com/docs/strategy-research) · [因子研究](https://qrs.sven-li.com/docs/factor-research) · [策略部署](https://qrs.sven-li.com/docs/deployments-and-ops)
- **开发者文档**：[系统架构](https://qrs.sven-li.com/docs/system-architecture) · [核心原则](docs/Principle.md) · [总体架构](docs/Architecture.md) · [Agent 指引](.agents/skills/qrs-workflow/SKILL.md) · [问题反馈](https://github.com/Sven-LI-sankyuu/QRS/issues)

感谢 **[VN.py / VeighNa](https://github.com/vnpy/vnpy)** 及其生态项目（详见 [第三方致谢](THIRD_PARTY_NOTICES.md)）。QRS 自有代码与文档采用 [AGPL-3.0-only](LICENSE)，其他授权需求见 [商业授权联系](COMMERCIAL.md)。

> **声明**：仅供学术交流使用，不代表任何组织、机构或个人的观点和看法，不构成投资或法律建议。

<p align="center">
  <a href="https://count.getloli.com/">
    <img src="https://count.getloli.com/@Sven-LI-sankyuu-qrs-readme-zh?name=Sven-LI-sankyuu-qrs-readme-zh&theme=moebooru&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto" alt="QRS README 访问计数" height="36" />
  </a>
</p>
