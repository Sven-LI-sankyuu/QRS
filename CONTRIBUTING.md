# 贡献指南

欢迎向 **QRS**（Quant Research System）提交问题反馈、文档改进与平台能力贡献。提交改动前，请先阅读 [核心原则](docs/Principle.md) 与 [系统架构](docs/Architecture.md) 以对齐长期设计边界。

## 一、平台贡献与工作区边界

QRS 将公共平台能力与个人研究工作区清晰隔离：

- **留在工作区的内容**：个人交易策略、私有因子、实验方案、真实账户配置与机构专属适配，保存在独立的本地工作区 `workspaces/local/`（本地定制扩展位于 `workspaces/local/extensions/`），由工作区自己的 Git 管理。
- **适合提交到平台仓库的内容**：脱离具体策略、账户和机器仍可独立说明合同与验证方法的通用能力、公开数据源或券商协议修复、文档与手册改进、以及可公开运行的最小示例。

## 二、开发环境与提交前检查

后端要求 Python 3.13 与 `uv`，前端 Node.js 与 `pnpm` 版本见 `frontend/package.json`。

### 2.1 启用推送检查

```bash
git config core.hooksPath .githooks
```

每个克隆只需配置一次。开发时按改动运行测试并检查实际输出，推送时直接用 `git push`。钩子只需要 Git、Python 和 Shell。无需为推送安装前端、交易或研究依赖。

- 提交时，`pre-commit` 核对平台索引、工作区边界和构建清单。新增需要分发的文件时，更新 `release/public-manifest.yaml`，运行 `python3 backend/hatch_build.py --dockerignore` 并检查生成的差异。
- 推送时，`pre-push` 读取 Git 提供的目标提交，核对目录、链接、缓存和凭据文件名。已知基点时扫描新增和修改的内容，包括中途删除的常见密钥。新分支或本机缺少基点时检查目标整棵文件树。对目标中的变更检查 Python、Shell 和 JSON 语法。多条引用指向同一提交时合并检查，删除引用免检。
- 推送检查不运行 TypeScript、ESLint、研究实验或集成测试。界面改动应在开发时核对类型、交互及实际渲染，后端改动应验证对应正常与失败路径。涉及依赖或入口时另查最小安装。凭据规则只覆盖部分常见格式，仍须人工检查公开内容和授权。
- 需要排查时用 `python3 scripts/ci/pre_push.py --preview` 查看范围，或用 `--quick` 单独复测。默认比较 `origin` 同名分支和当前提交。指定其他目标可用 `python3 scripts/ci/pre_push.py upstream --quick --branch main --target HEAD`，用 `--base 提交` 固定本地比较基点。结果在 `temp/pre-push-*/targets.json`，预览不代表通过。

### 公开仓库的自动验证

官方仓库对拉取请求和 `main` 推送各执行一套[完整验证](.github/workflows/ci.yml)，包括下列四项并行作业。其他分支的普通推送不触发该工作流。个人副本按自身设置运行。推送成功仅表示远端已收到提交。

官网相关改动还会触发[官网工作流](.github/workflows/pages.yml)。部署和正式发版核对同一公开提交的最新推送验证、重跑批次及分支位置。拉取请求的检查不能替代合入后的验证。作业缺失、跳过、失败或仍在运行时暂停放行。失败时集中修复并重新验证，已公开的提交不会自动回滚。

### 2.2 共用作业

```bash
bash scripts/ci/check-ci.sh python-style
bash scripts/ci/check-ci.sh core-tests
bash scripts/ci/check-ci.sh minimal-wheel
bash scripts/ci/check-ci.sh frontend
bash scripts/ci/check-ci.sh all
```

脚本与 `.github/workflows/ci.yml` 共用同一命令。Python 使用锁定依赖与独立环境 `temp/ci-environments/`；核心测试安装 `ibkr`、`ml`、`research` 扩展和摘要固定的官方 `ibapi==10.50.2`，缺失依赖直接失败。收集时工作区尚未初始化，执行时每个测试有独立存储和主机状态。完整测试在执行前记录带参数的用例标识，优先检查可选依赖边界。默认并行运行原生示例、端到端测试和其余测试。端到端目录同时包含多个测试模块时，因子筛选与消融案例独立运行，滚动研究与组合案例仍共用同一份样本。各组使用独立的工作区与存储，全部结束后汇总结果。用 `QRS_CI_TEST_MODE=serial bash scripts/ci/check-ci.sh core-tests` 可在内存受限时串行执行相同检查。作业在 `report/` 交付阶段摘要、收集清单、实际结果、含耗时和跳过原因的 JUnit 测试报告及必要的 wheel 包。远端摘要标识提交、事件、运行及重跑批次。筛选、消融、共享研究样本和原生示例按实际执行情况单独计时。原始堆栈、测试存储与虚拟环境留在本地。

每次作业创建新的 `temp/ci-*/`；可用绝对路径 `QRS_CI_OUTPUT` 指定证据目录，目录须为本次新建。`QRS_CI_ENV_ROOT` 可指定依赖环境根目录。依赖下载可用 `QRS_DOWNLOAD_LAUNCHER` 或本仓 Git 配置 `qrs.downloadLauncher` 指定下载启动器；未配置时使用运行器网络。本机 Docker 构建默认关闭网络，需要预备基础镜像和依赖层缓存。需要安装锁定依赖时，可显式设置 `QRS_CI_DOCKER_NETWORK=host` 或 `default`，并按本机下载约定启动 Docker／BuildKit 的下载进程；该值不会改变宿主机代理。`DOCKER_HOST`、`DOCKER_CONFIG` 与 `BUILDX_BUILDER` 沿用 Docker 的正式配置，可选择已有或临时的构建器。缺 Docker、依赖安装失败或任一检查错误均返回非零退出码。

前端作业按锁文件安装，核对 Node.js 与 pnpm 版本，运行类型、lint、生产构建、Pages 构建和 Docker 前端目标。发布和部署由各自工作流管理。

### 2.3 按目录快速迭代

```bash
uv sync --project backend --locked --extra ibkr --extra ml --extra research
# 官方 IB API 安装复用 scripts/install/ibapi.sh，完整依赖准备由 core-tests 自动完成。
uv run --no-sync --project backend pytest backend/tests/unit --basetemp temp/unit-check
uv run --no-sync --project backend pytest backend/tests/integration/data --basetemp temp/data-check
uv run --no-sync --project backend pytest backend/tests/e2e --basetemp temp/e2e-check
```

`unit/` 核对小型输入的规则与数值，`integration/` 核对数据库、文件、引擎和接口边界，`e2e/` 从正式入口完成用户任务。第二层按业务领域分组。`support/` 只存跨模块复用的样本和回放工具，夹具由最近一级 `conftest.py` 提供。公开资格由 `release/public-manifest.yaml` 逐文件决定。缺少个人真实历史切片时明确跳过，CI 已安装扩展对应的用例必须实际执行。

只读核验个人真实切片时，可用 `QRS_TEST_REAL_STORAGE_ROOT=/绝对路径/storage` 指定来源，再单独运行 `backend/tests/integration/data/test_pit_real_slice_integration.py`。该路径只供测试读取，派生表写入案例临时目录；共用 CI 作业不继承此设置。

## 三、开发与文档约定

1. **以 VN.py 为主交易框架**：涉及策略回测与持续部署改动时，优先复用 VN.py 现有能力并遵守 [策略双端一致合同](docs/design/StrategyCoreParity.md) 与 [部署设计](docs/design/BrokerDeployment.md)。
2. **正确地失败**：缺失输入、不支持的参数或口径冲突直接返回清晰错误，保持真实账户事实与公开样本可复现。
3. **验证实际输出**：所有临时测试脚本与产物放入 `temp/`，核对生成的实际数据文件或浏览器渲染结果后再提交。
4. **公开洁净与许可**：提交内容严禁包含真实账户编号、API 密钥、本机绝对路径或未确认再分发依据的第三方材料。自有代码与文档默认按 [AGPL-3.0-only](LICENSE) 许可发布；涉及商业授权相关问题见 [COMMERCIAL.md](COMMERCIAL.md)。

## 四、提交 Pull Request

1. 保持单次 Pull Request 聚焦单一明确主题，在描述中说明解决的问题、改动范围及对应的测试验证结果。
2. 涉及命令、数据结构或用户可见流程变动时，同步更新 `README.md`、`docs/manual/` 或相关设计文档。
