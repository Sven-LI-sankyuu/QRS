# 使用指南

本文供负责安装和首次验证的 Agent 或开发者查阅。产品介绍与可复制的任务描述见 [README](../README.md)，长期职责见 [核心原则](Principle.md)。仓库提供 `AGENTS.md` 时先遵循其约束，再按任务读取 `.agents/skills/` 中的相关指引。

## 准备环境

从 [QRS 源码仓库](https://github.com/Sven-LI-sankyuu/QRS) 安装。后端要求 Python 3.13，使用 `uv` 管理环境；工作区初始化需要 Git。前端使用 Node.js 与 pnpm，支持版本分别以 `frontend/package.json` 的 `engines` 和 `packageManager` 为准。已有开发环境先核对实际路径，避免重复建立环境或覆盖工作区。

Linux 上可选[一起启动前后端](#在-linux-一起启动前后端)。需要单独安装 Python 包、手动管理两个终端或使用 `qrs web open` 时，走[分开安装](#分开安装)流程。

### 在 Linux 一起启动前后端

在仓库根目录执行。需要 Bash、Python 3、Git、uv、Node.js、pnpm、curl 和常用 Linux 工具（含 flock、setsid、sha256sum）。已有工作区先将 `QRS_WORKSPACE` 设为它的绝对路径。

```bash
scripts/web/start-web-stack.sh prepare
# 首次需要查看合成实验结果时执行一次。已有结果可直接启动。
backend/.venv/bin/python workspaces/examples/classic_channel/run.py "${QRS_WORKSPACE:-$PWD/workspaces/local}"
scripts/web/start-web-stack.sh start
```

`prepare` 按锁文件准备 `backend/.venv` 和前端，首次在空目录初始化独立 Git 并复制示例，默认目录为 `workspaces/local`。已有工作区沿用原登记。自有工作区缺少示例时，另选空目录试跑。只需要网页可省略中间的案例命令。该入口不启动券商、交易或公网隧道。

看到同源代理已就绪后访问 `http://127.0.0.1:16888`。端口占用可在启动前指定 `QRS_FRONTEND_PORT` 和 `QRS_BACKEND_PORT`。按 Ctrl+C 关闭本次启动的前后端。拉取更新后若准备指纹失效，重新执行 `prepare`。启动过程不安装依赖。使用自定义下载工具时用 `QRS_DOWNLOAD_LAUNCHER` 指定可执行文件。

### 分开安装

以下命令在仓库根目录执行，为基础通道案例安装依赖：

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'
```

仅使用数据治理、离线因子计算或工程模拟账户时，可安装基础包 `./backend`。其他扩展按实际需要安装：

| 扩展 | 用途 |
| --- | --- |
| `vnpy` | VN.py 原生回测与持续部署所需框架 |
| `research` | 独立因子研究，包括 Alphalens 统计分析和 Polars 计算 |
| `vnpy,research` | 双因子示例的原值研究、发布、策略回测与本地模拟 |
| `ibkr` | VN.py 与 IBKR（盈透证券）网关。另装[盈透官方客户端](#盈透官方客户端) |
| `data` | 通过现有 OpenBB 路径接入可选数据源 |
| `ml` | LightGBM 与 scikit-learn 模型工具 |
| `gpu` | 基于 PyTorch CUDA 的可选因子计算，要求可用设备与相应运行环境 |

安装分发名为 `qrs-sven`，命令与 Python 导入名为 `qrs`。当前按仓库或本地构建包安装；不假定包已经发布到 PyPI。缺少可选能力时按错误指引补充所选依赖，不自动改用其他引擎或计算后端。

### 盈透官方客户端

盈透交易接口使用官方 `ibapi`。按[盈透的 Python 安装说明](https://www.interactivebrokers.com/docs/tws-api/doc/unique-configurations/updating-the-python-interpreter)获取交易工作站（Trader Workstation，TWS）的接口开发包并解压。把下例最后一个目录换成实际的 `source/pythonclient`，两次安装和后续运行使用同一个解释器。

```bash
uv pip install --python .venv/bin/python './backend[ibkr]'
uv pip install --python .venv/bin/python /absolute/path/IBJts/source/pythonclient
uv pip check --python .venv/bin/python
.venv/bin/python -c 'from importlib.metadata import version; from qrs.execution import ibkr; print(version("ibapi"), version("protobuf"))'
```

`full` 也需单独安装官方客户端。最后一行离线检查协议导入和版本。重建环境后，再核对实际加载版本与冻结发布。连接、账户和权限按[交易手册](manual/deployments-and-ops.md)分别核实。

## 工作区的创建与接续

平台 Git 跟踪 `workspaces/examples/` 里的官方原件。用户工作区拥有独立的本地 Git。源码运行默认用仓库根下的 `workspaces/local/`，独立安装默认用用户数据目录。前后端和 Agent 使用同一份 `QRS_WORKSPACE` 绝对路径。上面的 `uv pip install` 安装的是 Python 包，首次使用仓库内的默认位置时先执行 `export QRS_WORKSPACE="$PWD/workspaces/local"`。

| 当前需求 | 从仓库根运行 |
| --- | --- |
| 从零开始研究 | `.venv/bin/qrs init` |
| 复制可编辑的策略、因子和本地模拟配置 | `.venv/bin/qrs init --with-examples` |
| 新建另一个工作区 | `.venv/bin/qrs init --dir ./workspaces/lab`，随后设置 `export QRS_WORKSPACE="$PWD/workspaces/lab"` |
| 已有研究或正在运行的账户 | 直接设置 `QRS_WORKSPACE` 指向原目录并执行 `.venv/bin/qrs workspace resolve` |
| 首次跑通合成案例 | 直接运行[通道案例](#跑通公开合成案例)，脚本在空目录调用同一个生成器 |
| DeepSeek Harness 插件 | 按[绑定指南](../integrations/deepseek-harness/README.md)在版本安装目录之外创建或选择工作区 |

每个新目录只初始化一次。生成器创建 `qrs-workspace.json`、依赖清单与锁文件、配置示例、`.gitignore` 和业务目录。策略放在 `strategies/`，因子放在 `factors/`，实验方案放在 `experiments/`，部署放在 `deployments/`，专属适配放在 `extensions/`。初始空目录的 `.gitkeep` 仅进入用户仓库。凭据、`storage/`、`.runtime/` 和本机路径映射不进入提交。

完成后用 `.venv/bin/qrs workspace resolve` 核对工作区、存储和运行目录。将返回的工作区绝对路径记为 `WS`，用 `git -C "$WS" status -sb` 检查用户仓。默认无远端。有 Git 身份时生成首个提交，缺少身份时回执中 `git.commit` 为空，骨架已暂存。按用户自己的身份配置后再提交，不代填身份。重要更新或大规模实验前按需提交，冻结仍记录实际参与运行的文件。

已有工作区原地接续。例如在仓库根执行 `export QRS_WORKSPACE="$(realpath ./workspace)"` 继续使用原目录。前后端和研究命令沿用相同配置，避免移动在用账户目录或重新初始化。

## 进阶研究案例

两个进阶示例使用不同的空工作区。在仓库根目录按任务选择一组命令，安装和运行使用同一解释器。

```bash
uv pip install --python .venv/bin/python './backend[research]'
.venv/bin/python workspaces/examples/factor_research/run.py --workspace ./workspaces/research-demo

uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/factor_to_deployment/run.py ./workspaces/rank-demo
```

缺少依赖时按提示补装。已登记的失败运行保留在原工作区，按运行编号、失败阶段和日志路径查因，重跑完整示例另选空目录。模拟退出核查见[双因子示例](../workspaces/examples/factor_to_deployment/README.md)。

## 跑通公开合成案例

首次验证选择新的空工作区，在仓库根目录执行：

```bash
.venv/bin/python workspaces/examples/classic_channel/run.py ./workspaces/local
export QRS_WORKSPACE="$PWD/workspaces/local"
```

案例会初始化独立工作区，复制并登记公开策略与因子，使用十个交易日的合成价格完成因子检验、VN.py 回测和本地模拟部署，并核对中途重启及重复输入。它不连接真实券商，不需要供应商密钥。已有同名工作区或案例结果时选择其他空目录，并相应修改 `QRS_WORKSPACE`。

检查 `workspaces/local/storage/classic-channel/result.json` 中的实验、运行和部署身份。核对买入和卖出各 41 股、期末现金与权益均为 836 美元。回放结束后，`paper.switch` 应为 `halted`，`paper.lifecycle` 应为 `paused`，模拟账户无挂单和持仓。网页应能打开策略和因子实验，概览不应要求这个已暂停的案例持续发布观察。

更新源码会保留旧工作区的原状态。旧案例仍显示启用时，先按[模拟退出核查](../workspaces/examples/quickstart_showcase/README.md#中断和复查)确认是该案例的合成账户，再对该实例停单、暂停并读回状态。整套重跑另选空目录。

只做因子和回测时，另选空目录执行 `.venv/bin/python workspaces/examples/classic_channel/run.py ./workspaces/channel-research --research-only`，再设 `export QRS_WORKSPACE="$(realpath ./workspaces/channel-research)"`。此模式跳过模拟部署、展示发布和通知。中断后先用 `.venv/bin/qrs experiment list` 核对已有登记，再检查对应的运行记录。已有工作区不会被此命令重新初始化。

经典案例是默认安装检查。想在同一个工作区浏览全年两档仓位对照、动量与低波动研究、14 标的组合和已暂停的模拟账户时，另选空目录运行[离线首秀](../workspaces/examples/quickstart_showcase/README.md)。安装后可断网执行，完整计算需要数分钟或更长时间。核对 `workspaces/showcase/result.json` 中的实验、运行、部署与路径，再检查 `workspaces/showcase/cleanup.json`。启动网页时，两个终端都保留下方三个绝对路径，将下节示例的工作区改为 `workspaces/showcase`。

```bash
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/quickstart_showcase/run.py ./workspaces/showcase
export QRS_WORKSPACE="$PWD/workspaces/showcase"
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
```

## 打开网页

本节适用于分开安装。使用上方脚本的用户直接运行 `scripts/web/start-web-stack.sh start`，无需再构建或启动第二套服务。

进入 `frontend/` 目录准备前端（在子目录中执行可确保 Corepack 准确匹配 `frontend/package.json` 指定的 pnpm 版本）：

```bash
cd frontend
pnpm install --frozen-lockfile
pnpm build
```

同机复盘已有运行时，Linux 用户可以在构建后回到仓库根目录，保留当前工作区的绝对路径并执行以下命令。将 `RUN_ID` 换成案例结果或执行记录中的运行编号。若 Python 环境不在仓库根目录的 `.venv`，请显式指定 `QRS_PROJECT_ROOT` 为同版源码根目录。

```bash
cd ..
.venv/bin/qrs workspace resolve
.venv/bin/qrs web open --run RUN_ID --json
```

核对首条命令返回的工作区、存储和运行目录。第二条命令复用已核实归属的本机服务，或在空闲回环端口启动查询服务和前端。手工启动的服务保持原状。浏览器须在同一台机器上打开返回的 `url`。`kind=experiment` 指向该方案的当前结果，`kind=run` 指向执行记录并附原因。网页失败时保留运行编号，修复后只重试打开。

需要自行管理固定端口时，在两个终端中分别启动后端与前端，并显式指向同一工作区。启动前确认默认端口（前端 `16888`、后端 `18999`）未被其他旧实例占用：

```bash
# 终端一（仓库根目录）
export QRS_WORKSPACE="$PWD/workspaces/local"
.venv/bin/qrs api serve
```

```bash
# 终端二（frontend 目录）
export QRS_WORKSPACE="$(cd .. && pwd)/workspaces/local"
pnpm start
```

默认访问 `http://127.0.0.1:16888`。根据案例返回的实验与运行身份核对策略、因子、实验与部署页面，确认当前网页连接的是本轮工作区且图表和明细可读，随后向用户提供直接可达的实验页或对比页地址。API 默认监听回环地址，公开访问与账户控制另按 [部署设计](design/BrokerDeployment.md) 配置。

## 静态官网与在线手册

官网与手册共用 `frontend/` 展示组件和 `docs/manual/` 正文，静态入口不依赖后端。在 `frontend/` 目录中构建和本地预览：

```bash
QRS_PAGES_BASE=/QRS/ pnpm build:pages
QRS_PAGES_BASE=/QRS/ pnpm preview:pages
```

预览地址以命令实际输出为准，默认路径为 `/QRS/`。自定义域名根路径在构建与预览时均设 `QRS_PAGES_BASE=/`。产物位于 `frontend/dist-pages/`，含首页、英文入口 `/en/`、手册各章入口与 `404.html`。主应用仍使用 `pnpm build`，本地工作区与公网只读模式继续共用同一应用产物。

贡献代码时按[贡献指南](../CONTRIBUTING.md)启用本地钩子，开发时按改动运行测试。推送只执行边界、常见凭据和基础语法检查。官方开源仓对拉取请求和 `main` 推送运行完整验证。个人副本的工作流取决于仓库设置。远端已接收提交、自动验证通过和官网上线分别核对。

公开仓库的 `.github/workflows/pages.yml` 在 `main` 分支的前端、手册、指定预览素材、许可资源或官网工作流变化时自动触发，也支持手动触发。构建和完整验证可同时进行。部署前会再次确认该提交仍是主分支最新提交，且同一批次的四项完整推送作业都已通过。推送成功后可在 Actions 查看进度，官网上线后再核对页面和静态资源。

仓库 Pages 来源须设为 GitHub Actions，仓库变量 `QRS_PAGES_BASE` 可以覆盖默认 `/QRS/`。公开导出保留原始手册与加载器，不在构建时改写章节内容。

## 开始自己的研究

工作区登记与版本管理见[工作区的创建与接续](#工作区的创建与接续)。实验与部署以实际冻结内容为准，日常切换源码不自动改变正在运行的发布。

普通基准更新使用工作区的数据源网络配置。仅在启用了 Yahoo 限额代理下载时，才需要通过 `QRS_DATA_PROXY_ENV` 指定本机认证代理配置文件的绝对路径。缺少授权所需的配置会停止该次请求。

接入盈透时，请先在自己的机器上启动官方 TWS（交易工作站）或 IB Gateway（盈透网关）并配置接口。开源仓不分发维护者的图形会话、登录脚本和账户配置。若自动登录返回 `gateway_launcher_unavailable`，请手动启动已授权的网关并核对连接。网页和合成案例均不需要这些服务。

真实数据按需配置，初始化生成的 `.env.example` 提供凭据引用与申请入口。沿 [数据接入设计](design/DataFeed.md) 使用统一数据池，自有 CSV／Parquet 也通过正式数据入口导入。因子来源库、计算后端和评价口径见 [因子研究设计](design/FactorResearch.md)。

通知默认关闭，在工作区的 `configs/notifications/settings.yaml` 启用并配置渠道；新部署自动继承默认订阅，通过 `metadata.notifications` 覆盖推送开关。`qrs notifications produce` 只生产，`status` / `list` 核对进度和回执，受管 `serve` 负责发送，`preview --event-file EVENT.json --output OUTPUT` 离线预览。配置及排错见 [通知设计](design/Notifications.md)。

Agent 根据任务读取 [研究工作流](../.agents/skills/qrs-workflow/SKILL.md)、[数据接入](../.agents/skills/qrs-data/SKILL.md) 或 [部署运维](../.agents/skills/qrs-deployment/SKILL.md)。命令参数以当前 `qrs --help` 和相应子命令帮助为准。策略进入账户前，按 [回测与部署共享规则](design/StrategyCoreParity.md) 核对运行能力；模拟账户与实盘下单分别沿用其明确授权。

前端版本、第三方来源和许可可在“设置 → 关于”查看；仓库中的 [第三方致谢](../THIRD_PARTY_NOTICES.md) 与 [授权说明](../COMMERCIAL.md) 提供完整记录。
