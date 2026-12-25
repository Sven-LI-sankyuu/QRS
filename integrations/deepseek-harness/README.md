# QRS 本机研究插件

由 QRS 维护的第三方集成。当前为候选版本。验证范围为 Linux、DeepSeek Harness（DSH）Web 0.3.0-rc.4、Node.js 26.14.0、Python 3.13 与 VN.py。使用同一台机器上的浏览器、宿主和工作区。远端执行主机、桌面版、交易控制不在本版范围内。普通 QRS 的命令和网页可独立使用。

## 安装前

在 DSH Web 自己的模型设置中完成登录。请使用支持插件管理的普通会话，先核实执行主机、配置档名和权限。下文的 `web` 代表经核实的 Web 配置档。插件对这个档的所有会话生效，可以在工作区沙箱外运行。保留宿主的授权对话，拒绝、没有权限或缺少插件管理器时停止，不绕过授权。不要索取、输出或粘贴密钥。

查找已有的可信 [QRS 公开源码](https://github.com/Sven-LI-sankyuu/QRS)。缺少时按[首次运行](../../docs/GettingStarted.md)在独立版本目录准备后端和前端。需要 Git、uv、pnpm、`.venv` 中的 `backend[vnpy]` 和 `frontend/dist`。不要先运行完整模拟案例。以可信公开提交的完整哈希检出干净副本，单独保留每版。回执用于核对内容，不能单独证明来源。仅有 Python 包、无回执或缺少命令时可以继续普通命令行工作，插件需先补齐合适的公开安装。

以下 Bash 示例中的变量由执行安装的 Agent 用实际绝对路径和完整提交号填写。每次调用都带齐本次变量，不依赖前一个终端。不要把插件链接到临时目录、日常开发分支或可写研究工作区。

```bash
set -euo pipefail
test "$(git -C "$INSTALL" rev-parse HEAD)" = "$COMMIT"
git -C "$INSTALL" diff --exit-code "$COMMIT" -- .
HASH=$(git -C "$INSTALL" show "$COMMIT:release/export-receipt.json" | sha256sum | cut -d' ' -f1)
test "$(sha256sum "$INSTALL/release/export-receipt.json" | cut -d' ' -f1)" = "$HASH"
PLUGIN="$INSTALL/integrations/deepseek-harness"
node "$PLUGIN/catalog.mjs" "$INSTALL"
dsh --version
dsh --profile web --dump-config
```

## 启用与绑定

核实当前档包含 `@deepseek-ai/dsh-web-app`。用原生 `plugin_manager` 列举已有包，同版已启用就复用。缺少时通过该工具或设置页安装上述本地目录。以下为经授权的终端等价操作。包不含安装脚本，文件系统技能解析器由宿主提供。

```bash
dsh plugin --profile web add "$PLUGIN"
dsh --profile web --dump-config
```

配置中应有 `dsh-qrs` 和 `qrs-research`。在插件管理器查看该项是否已加载。若提示需要重启，记下配置档、安装提交、工作区和已完成的实验编号，等在途任务完成后重开原档，再查状态。仅看到依赖或补丁不代表当前会话已加载。

### 选择研究工作区

`INSTALL` 是固定版本的 QRS 安装，`PLUGIN` 位于其中。`WS` 是跨版本保留的独立研究目录，两者的真实路径互不包含。普通源码模式的默认目录 `$INSTALL/workspaces/local` 在安装树内，插件场景另选位置，例如 `WS="$HOME/QRS/research"`。已有工作区可直接使用，选择与它分开的安装目录即可。用户代码、计划和配置按[工作区流程](../../docs/GettingStarted.md#工作区的创建与接续)管理，官方案例原件和 Skills 留在安装目录。

首次只选一种方式。已有研究直接跳到核对与绑定，保留原 Git、数据、实验和映射。空白研究由同一个生成器初始化，需要可编辑案例时给 `init` 加 `--with-examples`。

```bash
env -i HOME="$HOME" PATH="$PATH" "$INSTALL/.venv/bin/python" -I \
  -m qrs.cli.app init --dir "$WS"
```

首次体验直接用下面的研究示例和新空目录。脚本自动初始化、发布合成价格、登记并运行因子与回测，结果在 `$WS/storage/classic-channel/result.json`。保留 `--research-only`，跳过模拟运行与通知。

```bash
env -i HOME="$HOME" PATH="$PATH" "$INSTALL/.venv/bin/python" -I \
  "$INSTALL/workspaces/examples/classic_channel/run.py" "$WS" --research-only
```

### 核对与绑定

用 `git -C "$WS" rev-parse --show-toplevel` 核对真实工作区根，用 `git -C "$WS" status -sb` 查看研究变更。新仓默认没有远端。首次提交缺少 Git 身份时保留暂存状态，按用户已有配置处理。研究改动只在工作区按需提交，插件不代管 Git。

DSH 默认的 Workspace Write 权限限制写入目录。新建项目、写入用户目录下的绑定、网页启动记录和 VN.py 的 `~/.vntrader/log/` 日志、监听本机端口时可能需要单次授权。说明本次具体目录、命令和用途，仅在宿主提示后按原命令请求最小必要权限。拒绝后停止。保持宿主用户的 HOME，切换用户目录会分离日志和网页启动记录，导致同一工作区重复启动服务。若初始化已完成而绑定失败，只补办绑定。若网页被拦，只重试打开。保留已有实验编号。

在与宿主相同的本机用户和 DSH_HOME 下执行绑定。核对输出中的三个路径和选定安装。逐次调用保留独立环境。仅在用户已核对本地存储和运行目录后使用该映射。

```bash
env -i HOME="$HOME" PATH="$PATH" QRS_WORKSPACE="$WS" QRS_PROJECT_ROOT="$INSTALL" \
  "$INSTALL/.venv/bin/python" -I -m qrs.cli.app workspace resolve |
  node "$PLUGIN/bind.mjs" "$INSTALL" "$WS" "$HASH"
```

回到 Web，选工作区根或策略子目录，开新会话。请调用 `skill` 读取 `qrs-workflow`，核实实际资源目录来自选定安装，命令前缀命中当前工作区。已绑定与实际生效分开核对。遇到同名项目或个人技能保留原件，说明冲突后停止。目录已移动、映射变化、来源缺失时重新核对并绑定。切换项目须新开会话。技能可见范围不限制终端权限。

## 研究与续办

用指引提供的完整前缀执行 `qrs`。先查 `data status --symbol TEST --json`、`experiment list` 和 `experiment show`，按明确的实验与运行编号用 `run show` 核实结果。断开或失败后先查已有事实，仅续办未完成步骤。尚未执行的登记可用 `experiment run` 继续。无法唯一确定基线时列出候选请用户选择。

每个方案逐项核查，使用 `web open --run RUN_ID --json` 取得本机链接。只有 `kind=experiment` 可以交付精确复盘，其余说明原因和执行记录。网页失败保留编号，单独重试打开。要将仓位减半时，在工作区另存原方案，更新说明和 `portfolio.gross_exposure`，复用同一策略、数据版本并重新登记。逐笔核对两次成交和期末现金，分别返回原实验和新实验的链接。

## 更新与移除

普通 QRS 升级时用新版本目录复验命令、回执、构建和案例，再用已装插件的绑定程序指向新安装。核验失败保留原选择。新建会话检查更新，旧会话在原宿主进程中保留原安装。恢复时对旧安装再绑定。不要清理仍有任务或历史链接使用的版本。

只有适配代码或宿主合同变化才需要升级插件。先在隔离 Web 档验证候选，再按原生管理器提示在目标档切换。保留原目录和安装记录，失败时重新选择原目录并检查加载结果。移除前对各工作区执行 `node "$PLUGIN/bind.mjs" --remove "$WS"`，再用管理器移除 `dsh-qrs` 或经授权运行 `dsh plugin --profile web remove dsh-qrs`。按提示重启并核对配置。保留历史会话、工作区、QRS 环境和已运行的网页。
