<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/qrs-banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/qrs-banner-light.svg" />
  <img src="docs/assets/qrs-banner-light.svg" alt="QRS · Quant Research System" width="100%" />
</picture>

<p align="center">
  <a href="#本地部署">本地部署</a> &nbsp;·&nbsp;
  <a href="#日常研究主线">研究主线</a> &nbsp;·&nbsp;
  <a href="#核心对象">核心对象</a> &nbsp;·&nbsp;
  <a href="#文档入口">完整手册</a> &nbsp;·&nbsp;
  <a href="#cli-快速参考">CLI 参考</a>
</p>

---
**QRS**（*Quant Research System*，量化研究系统）是一套以 **VN.py（VeighNa）为主交易框架**的 Agent 原生量化研究平台，用于与你的 coding agent 合作开发、验证和运行量化策略。

使用 QRS 时，人类不需要学习命令语法或后台表单操作。仓库已经为 coding agent 准备了完整的操作手册、数据校验规则和技能约束；日常只需要在对话里告诉 agent 想研究什么，心里对平台的功能边界、数据流向和运行状态有个大致概念，跑完后打开轻量只读网页复盘图表和明细即可。

初次体验策略回测和因子检验不需要券商账号或付费数据源，用公开免费日线行情（如 Yahoo 数据）即可跑通；接入分钟线、完整美股证券主档或模拟盘、实盘时，再按需配置 Alpaca、Massive、IBKR（盈透证券）等账号，或导入 MT5（MetaTrader 5）回测结果。

交易策略研究默认复用 VN.py 的策略模板、回测与实时引擎、事件和订单管理。QRS 在此基础上提供工作区、数据池、实验冻结、部署权限、账户事实和统一网页。MT5 原生语言与测试器等场景允许使用自身运行路线，具体可执行能力以已验收路径为准；纯因子统计独立选择计算后端。用户专属定制放在工作区 `extensions/`，由自己的 Git 管理，默认不推送平台主仓库；历史实现优先原样归档，需要时按现行框架重新适配。长期边界见 [核心原则](docs/Principle.md)。

感谢 **[VN.py / VeighNa](https://github.com/vnpy/vnpy)** 的维护者与贡献者，及其策略、交易接口等生态项目。QRS 的主交易路线建立在这些开源成果之上，并优先复用其原生能力；完整来源、复用范围与许可告知见 [第三方项目致谢](THIRD_PARTY_NOTICES.md)。

## 公开核心发行与离线体验

公开核心仓库为 `https://github.com/Sven-LI-sankyuu/QRS`，Python 源码目录与导入统一为 `backend/src/qrs` 和 `import qrs`，安装分发名为 `qrs-sven`，代码与自有文档采用 [AGPL-3.0-only](LICENSE)，第三方贡献见 [致谢与许可告知](THIRD_PARTY_NOTICES.md)，授权范围与联系入口见 [COMMERCIAL.md](COMMERCIAL.md)。本轮构建安装包并完成本地验证，不向 PyPI、TestPyPI 或镜像仓库上传。中、英、日、韩预留统一入口；当前应用、品牌页和文档支持中文，其他三种语言待支持。

项目材料用于学术交流，不代表任何组织、机构或个人的观点，不构成投资或法律建议；该用途声明与代码许可分别适用。

安装依赖后，从初始化到演示页面可读的目标为三分钟，网络安装与首次前端构建耗时单独计算。以下命令只生成合成样本和工程模拟账户，无需供应商密钥：

```bash
git clone https://github.com/Sven-LI-sankyuu/QRS.git
cd QRS
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy]'
.venv/bin/qrs init --dir workspace --with-demo
export QRS_WORKSPACE="$PWD/workspace"
.venv/bin/python examples/classic_channel/run.py ./classic-workspace
.venv/bin/qrs factor screen --demo --json
.venv/bin/qrs deployment register-manifest workspace/deployments/demo-paper/deployment.yaml --name "合成模拟账户"
.venv/bin/qrs deployment observe-broker workspace/deployments/demo-paper/deployment.yaml --once
```

源码仓库和用户工作区分别使用 Git。仓库根与 `backend/` 下运行 `qrs init` 均初始化仓库根的 `workspace/`。独立安装默认使用用户数据目录下的 `qrs/workspace`，也可用 `--dir` 指定空目录。初始化会建立本地 Git，已有作者身份时生成首次提交，默认远端为空。工作区选定后，CLI、网页和运行器读取同一份配置。

```bash
qrs init --dir ./channel-workspace --with-examples
export QRS_WORKSPACE="$PWD/channel-workspace"
qrs workspace register factor example_momentum
qrs workspace register strategy example_channel
# 跨频策略可先登记其工作区声明的表合同
# qrs workspace register data_contract <合同名>
# qrs workspace retire hook <入口名> <已登记版本摘要>
git -C "$QRS_WORKSPACE" status --short
python "$QRS_WORKSPACE/examples/classic_channel/run.py" "$QRS_WORKSPACE"
```

示例正式源文件归 `examples/`。初始化将选用的示例复制到工作区，因子、策略和模拟部署可独立编辑。重要修改后或批量实验前，用 `git -C "$QRS_WORKSPACE" add -- 路径` 和 `git -C "$QRS_WORKSPACE" commit` 保存版本。平台仓库整体忽略 `/workspace/`。源码开发可用 `git config --local core.hooksPath .githooks` 启用与持续集成相同的暂存检查。

在前端执行 `pnpm install --frozen-lockfile` 与 `pnpm build`；在两个前台进程分别执行 `.venv/bin/qrs api serve` 和 `pnpm --dir frontend start`，两者继承同一 `QRS_WORKSPACE`。打开 `http://127.0.0.1:16888`，研究、部署和数据页面读取同一工作区；“设置 → 关于”提供实际安装版本、来源致谢和许可全文。API 默认只监听回环地址。控制秘密保存在工作区 `.qrs/control-token`，由前端入口转发；公开服务用 `QRS_ACCESS_MODE=public_readonly` 固定只读模式，会话认证与业务权限分别验证。

`deployment.yaml` 默认只观察。工程模拟下单须先在该合成账户的清单中明确启用订单权限，再由 `BrokerDeploymentSession` 核验生命周期和人工授权；`PaperSimBroker` 只使用本地合成报价。`qrs deployment halt DEPLOYMENT --reason "原因"` 停止该账户的新增订单，`qrs deployment resume DEPLOYMENT --confirm` 只解除停单锁，`qrs deployment shadow-diff DEPLOYMENT --json` 在缺少反事实证据时返回 `undeterminable`。

外部插件模板位于 `examples/custom_factor_plugin/` 和 `examples/custom_strategy_plugin/`，安装命令为 `uv pip install --python .venv/bin/python ./examples/custom_factor_plugin ./examples/custom_strategy_plugin`。入口组为 `qrs.factor_plugins` 与 `qrs.strategy_plugins`，可选 `QRS_PLUGIN_PATHS` 指向已安装插件目录。实验冻结插件代码、资源、分发版本及精确依赖，`qrs experiment run` 在独立进程使用对应冻结内容。

在已安装 QRS 的 Python 环境运行 `python examples/classic_channel/run.py ./classic-workspace`。案例从十个交易日的合成价格发布数据，登记两日动量与首次突破研究，再用同一 VN.py 原生组合模板做历史回测和本地模拟，中途重启一次并重放上一条输入。预期买入和卖出各 41 股，期末现金与权益均为 836 美元。案例将实验、执行与部署身份写入工作区 `storage/classic-channel/result.json`。启动 `QRS_WORKSPACE="$PWD/classic-workspace" qrs api serve` 后可在网页打开这些记录。

数据源按需配置；`qrs init` 生成的 `.env.example` 列出环境变量与申请入口，未配置的数据源保持关闭。基础安装支持合成数据、自有 CSV/Parquet、时点数据读取和数值因子计算，可选数据扩展继续使用现有 OpenBB 路径。三套来源库共有 369 项，包含按公开学术资料复现的 Alpha101（101 项）、Qlib Alpha158（158 项）与 FactorMiner（110 项）。Alpha101 用 QRS 算子表达论文的数学规则，作者、版本与数值约定见第三方告知和来源目录。

## 本地部署

Python 分发名为 `qrs-sven`，要求 Python 3.13，初始化工作区还需要 Git，命令为 `qrs`。基础安装支持离线样本、因子筛选、因子消融、数据体检和本地模拟交易，无需 VN.py、QLib 或 Torch。当前可从仓库或已构建的 wheel 安装；本次改动未向 PyPI 发布版本。在仓库根目录执行：

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install ./backend
.venv/bin/qrs --help
QRS_STORAGE_ROOT=temp/demo-storage .venv/bin/qrs demo seed
QRS_STORAGE_ROOT=temp/demo-storage .venv/bin/qrs factor screen --demo --json
```

| 可选扩展 | 能力 | 从仓库安装 |
|---|---|---|
| `qrs-sven[vnpy]` | VN.py 回测与对应数值算子 | `python -m pip install './backend[vnpy]'` |
| `qrs-sven[ibkr]` | VN.py 与盈透网关；官方 IBKR SDK 按运维手册单独安装 | `python -m pip install './backend[ibkr]'` |
| `qrs-sven[ml]` | LightGBM 与 scikit-learn 模型工具 | `python -m pip install './backend[ml]'` |
| `qrs-sven[gpu]` | 369 项来源公式的可选 PyTorch CUDA 双精度计算 | `python -m pip install './backend[gpu]'` |
| `qrs-sven[full]` | 汇总数据接入、研究、盈透网关和模型扩展 | `python -m pip install './backend[full]'` |

表中命令应在已激活的虚拟环境运行。显式调用缺少的扩展会返回安装指引。独立安装默认工作区为 `$XDG_DATA_HOME/qrs/workspace`（未配置时为 `~/.local/share/qrs/workspace`），源码开发默认使用仓库根的 `workspace/`。新工作区将事实写入其 `storage/`；可用 `QRS_STORAGE_ROOT` 显式选择独立存储。wheel 保留运行源码及项目与锁文件，支持正式冻结实验。`bash scripts/verify-minimal-install.sh` 会构建 wheel，在全新基础环境验证完整离线闭环，回执保存在 `temp/minimal-install-pit/`。

直接把部署任务交给你的 coding agent：

```text
帮我把 https://github.com/Sven-LI-sankyuu/QRS 部署到本地，拉起前后端服务，确认浏览器能正常打开。
```

如需手动准备并启动前后端，在仓库根目录执行：

```bash
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend build
# 终端一，继承上文 QRS_WORKSPACE
.venv/bin/qrs api serve
# 终端二，继承同一 QRS_WORKSPACE
pnpm --dir frontend start
```

服务就绪后打开 `http://127.0.0.1:16888` 进入网页界面；点击左上角 `QRS` 标志进入品牌架构导览页（`/about`），点击左下角 `文档` 进入内置网页手册（`/docs`）。

## 日常研究主线

以复现经典的 RSRS（阻力支撑相对强度）择时策略为例，日常研究围绕下面这条主线推进：

```mermaid
flowchart LR
    A["1. 向 agent 提需求<br/>复现 RSRS 研报并回测"] --> B["2. agent 后台落地<br/>拉数据 · 建策略 · 跑冻结实验"]
    B --> C["3. 网页复盘对照<br/>看净值回撤 · 发现震荡期拖累"]
    C --> D["4. 二次迭代对比<br/>加均线过滤 · 勾选两组并排比"]
    D --> E["5. 模拟盘持续观察<br/>建部署 · 轻仓试跑 · 飞书提醒"]
```

三个常见的自然语言对话示例：

```text
帮我复现经典的 RSRS（阻力支撑相对强度）择时策略，用最近几年的指数数据在 QRS 里回测一下，分析它的优势和不足。
```

```text
我想看看“过去 20 天涨幅叠加上涨日放量”这个特征在美股里有没有选股效果，帮我在系统里做成因子跑个检验，分析一下结果靠不靠谱。
```

```text
刚测完的 RSRS 策略效果还不错，帮我先接到券商模拟盘账户观察一段时间，仓位先放轻一点，下单开关先别开。
```

## 核心对象

系统去掉语义混杂的 Alpha 架构层，围绕四个边界清晰的对象组织研究、验证与持续运行，策略居于主轴位置：

| 对象 | 定位 | 网页入口 |
|---|---|---|
| **Strategy（策略）** | 决定标的、仓位与出入场规则的完整交易逻辑 | `/strategies` |
| **Factor（因子）** | 附带最早可用时间的可复用数值特征，分状态型与事件型 | `/factors` |
| **Experiment（实验）** | 冻结代码版本、数据版本、区间、固定参数与成本的研究合同 | `/experiments?mode=backtest` · `/experiments?mode=research` |
| **Deployment（部署）** | 策略绑定到具体模拟盘或实盘账户的持续运行记录，通过冻结 Release 独立演进 | `/deployments?env=paper` · `/deployments?env=live` |

交易策略默认选择 VN.py；已有 MT5 原生程序或明确引擎需求时选择对应路线，各路线按相同标准验账。研究与交易写入由命令行控制面完成，网页端允许按原冻结合同恢复已归档的回测明细，以及在本地工作区保存涨跌配色偏好；公网读者的配色切换只保存在个人浏览器。

## 文档入口

Agent 从 `.agents/skills/` 按任务选择 Skill；仓库提供 `AGENTS.md` 时先遵循其任务分流与架构边界。长期合同集中在原则和专题设计中。平台贡献先核对所用版本的 VN.py 能力，新增机制说明具体缺口。各领域只读取相关文档，当前能力用源码、CLI 和实际输出核验。

| 文档位置 | 面向读者 | 内容 |
|---|---|---|
| 网页端 `/docs`（源文件位于 `docs/manual/`） | 所有人类使用者与开发者 | 10 篇结构化中文手册：快速上手、核心概念、研究实践与系统开发 |
| `docs/Principle.md` 与 `docs/Architecture.md` | 平台开发者 | 长期领域约束、模块数据流与存储契约 |
| `docs/Frontend.md` 与 `docs/design/Branding.md` | 前端开发者 | 界面架构、组件约束与品牌视觉规范 |
| `.agents/skills/` | Coding Agent | 按任务选用研究、数据、部署、回测入库、归因与系统开发技能；领域定义沿用原则与设计文档 |

## CLI 快速参考

命令行和 Python 包均使用 `qrs`。源码环境可在 `backend/` 下运行 `uv run qrs --help`，工作区设置使用 `QRS_*` 环境变量。支持结构化输出的命令提供 `--json` 选项。

| 命令族 | 常用子命令 | 用途 |
|---|---|---|
| `qrs strategy` | `list` | 查看已注册策略目录与参数模型 |
| `qrs factor` | `list` / `show` / `validate` / `show-run` / `screen` / `ablation` / `benchmark` | 查询因子，校验公式；按来源整库筛选、消融，或运行完整 369 项工程性能样本 |
| `qrs demo` | `seed` | 在指定存储生成包含拆股、退市、股数与延迟财报的离线合成研究样本 |
| `qrs deployment shadow-diff ID --json` | `--start` / `--end` | 读取决策与执行证据，重算信号、约束、成交和费用差异；缺证据返回不可判定 |
| `qrs workspace register` | `engine NAME`、`broker NAME` | 登记工作区引擎或券商，按实验的 engine 或部署的 broker.kind 选择并冻结 |
| `qrs experiment` | `register` / `register-batch` / `register-plan` / `run` / `run-batch` / `show` | 冻结注册单次或批量实验、执行回测（支持 `--artifact-profile full\|compact`） |
| `qrs run` | `verify-bundle` / `ingest-bundle` / `attach-observations` | 校验并导入 MT5 及其他回测引擎的标准回测包 |
| `qrs strategy register-mt5` | `REGISTRATION INSTALLATION` | 用指定安装目录内的 MetaEditor 从空目录编译，登记实际源码、工具版本和程序摘要 |
| `qrs deployment reconcile-submission` | `READ_ONLY_MANIFEST CLIENT_ORDER_ID` | 以只读清单核对结果未知的订单，继续保留账户停单锁 |
| `qrs deployment` | `register-manifest MANIFEST --name NAME` / `prepare-release MANIFEST DEST` / `observe-release DEST SHA256 --once` | 用真实账户期初登记暂停部署；冻结发布并核对摘要后读取账户观察 |
| `qrs data` | `feeds` / `merge` / `import-feeds` / `audit` / `publish-factor-values` | 管理标准数据源、四步校验合并、发布派生因子数据集 |
| `qrs deployment` | `create` / `prepare-release` / `bind-run` / `set-state` / `list` / `view` | 管理模拟盘与实盘部署身份和冻结发布 |
| `qrs deployment` | `validate-manifest` / `register-manifest` / `observe-broker` / `halt` / `kill-switch-status` / `resume --confirm` | 校验清单、登记真实期初、发布网页观察与持久停单（见 `docs/design/BrokerDeployment.md`） |
| `qrs network` | `status --json` | 发现可选命名代理及其供应商绑定，输出严格脱敏 |
| `qrs broker` | `statement-status` / `statement-fetch` / `statement-check` / `statement-import` / `statement-audit` | 按账户取回、审核和发布只读活动报表（见 `docs/operations/IBKRStatements.md`） |
| `qrs storage` | `report` / `prune --tier warm\|cold` / `rehydrate` | 盘点磁盘占用、预览或降级重过程表、按原合同哈希复原 |
| `qrs notifications` | `list` / `preview` | 核对飞书通知队列与投递回执、本地预览收盘报告 |
| `qrs market-watch` | 刷新与查询子命令 | 维护 A 股、美股与大宗商品三市场收盘观察数据 |
| `qrs ops` | `supervise` / `status --json` / `up` / `down` / `restart` | 统一托管常驻服务与分级保活，服务清单由 `--config` 显式指定 |

离线因子案例在同一 `QRS_STORAGE_ROOT` 下依次运行 `qrs demo seed`、`qrs factor screen --demo --neutralize-industry --json`、`qrs factor ablation --demo --json`；命令自动冻结实验并保存Run工件，`--all-classic`覆盖20项经典因子，通用时点面板和表达式参数使用`--config`显式冻结，完整口径见`docs/design/FactorResearch.md`。

完整来源目录包含 Alpha101 的 101 项、锁定官方 Qlib 配置的 Alpha158 的 158 项，以及 FactorMiner 论文附录 P 的 110 项，共 369 项；原有 20 项经典因子继续保留。完整离线演示使用新的空存储，依次执行：

```bash
export QRS_STORAGE_ROOT="$PWD/temp/full-factor-demo"
qrs demo seed --full-libraries
qrs factor screen --demo --library qlib_alpha158 --json
qrs factor screen --demo --library worldquant_alpha101 --json
qrs factor screen --demo --library factorminer --backend torch_cuda_f64 --json
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  qrs factor benchmark --profile small_interactive --backend numpy_f64
```

FactorMiner 整库演示自动选择 10 分钟行情，其他两库使用日线；GPU 环境未安装时可显式选 `numpy_f64`。GPU 依赖锁定 PyTorch 2.9.1，本次实测组合为 Python 3.13、Linux、CUDA 12.8、驱动 570.86.10 和 A800 80GB；请求 GPU 时缺设备或显存不足会明确失败。公式是来源论文及锁定配置的实现，原文未规定的数值细节和真实数据限制见 `docs/design/FactorResearch.md`，来源权利和署名随目录资源保存。

前端依赖与统一构建在 `frontend/` 下执行：

```bash
pnpm install --frozen-lockfile
pnpm exec tsc -b
pnpm build
pnpm start
```

---

> 仅供学术交流使用，不代表任何组织、机构或个人的观点和看法，不构成投资或法律建议。
