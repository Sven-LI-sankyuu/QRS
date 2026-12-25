# 第三方项目致谢与许可告知

QRS 的研究、数据处理、交易接入和网页能力建立在下列项目之上。我们感谢这些项目的作者、维护团队和所有贡献者，并主动说明它们为 QRS 提供的能力。核心依赖无论是否要求署名，均纳入公开致谢。

本文同时服务于仓库读者与产品“设置 → 关于”的内容展示。主动致谢与许可证规定的版权、许可文本、NOTICE 和公开页面告知分别保留；第三方作者不因此为 QRS 的研究结论或交易结果背书。

## 核对范围

可选的本机研究插件使用 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) Web 及宿主提供的 `@deepseek-ai/dsh-skill-filesystem` 0.3.0-rc.4（MIT）。QRS 仅提供适配源码，宿主及其依赖由使用者单独安装，不随插件打包。

本版核对日期为 2026-12-09，依据后端依赖声明与 `uv.lock`、前端 `package.json` 与 `pnpm-lock.yaml`、对应安装包元数据、仓库内保留的许可文件及因子来源目录编写。下列版本为核对时的版本，最终交付以该批次锁文件为准。已核对的前端直接依赖安装版本与锁文件一致。

锁文件中的直接、传递、开发及可选依赖详见 [软件物料清单](release/sbom.json)，随附证据逐项记录包版本、来源、原许可文件及摘要；来源处理范围见 [分发来源核验](release/rights-review.json)。可以在 [Python 许可汇编](release/licenses/python.txt) 和 [前端许可汇编](release/licenses/node.txt) 中搜索包名和版本，也可以在“设置 → 关于”检索原文件名。每段正文上方列出所有使用相同原文的来源，版权行不同的文件分别保留。项目自身的代码许可不能覆盖或取消第三方原许可，外部运行时和供应商数据不随本次公开源码及基础 wheel 分发。

部分 npm 包只在其包元数据中声明许可证，未附独立许可文件。对此保留实际版本的原包元数据、已有源码头部声明及对应标准许可全文；原包未提供的版权行不自行编造。这类证据在物料清单中单独标记，与附带上游原始许可文件的包区分。

## 后端核心依赖

感谢下列项目及各自维护团队。它们在基础依赖声明中直接列出，支持平台的共同能力。

| 项目与来源 | 核对版本 | 为 QRS 提供的能力 | 许可依据摘要 |
|---|---|---|---|
| [exchange_calendars](https://github.com/gerrymanoim/exchange_calendars) | 4.13.2 | 交易日历与市场时段 | Apache-2.0 |
| [FastAPI](https://github.com/fastapi/fastapi) | 0.141.1 | 后端 HTTP 接口与接口合同 | MIT |
| [lxml](https://lxml.de/) | 6.1.3 | 结构化网页与 XML 解析 | 包声明 BSD-3-Clause；附带底层库单独核验 |
| [Matplotlib](https://matplotlib.org/) | 3.11.2 | 研究图形与报告绘制 | Matplotlib 自有许可，保留完整条款 |
| [NumPy](https://numpy.org/) | 2.5.3 | 数值数组、向量化计算与 CPU 因子内核 | 包声明 BSD-3-Clause、0BSD、MIT、Zlib、CC0-1.0 组合；各部分按原文适用 |
| [pandas](https://pandas.pydata.org/) | 2.3.3 | 时间序列、表格整理与研究计算 | BSD-3-Clause |
| [packaging](https://github.com/pypa/packaging)，PyPA 与贡献者 | 26.3 | 插件依赖版本与环境条件解析 | Apache-2.0 / BSD-2-Clause，完整文本随证据保留 |
| [Apache Arrow / PyArrow](https://arrow.apache.org/) | 23.0.1 | 列式数据与 Parquet 工件 | Apache-2.0 |
| [Pydantic](https://github.com/pydantic/pydantic) | 2.13.5 | 配置、接口与领域合同校验 | MIT |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | 1.2.4 | 环境配置读取 | BSD-3-Clause |
| [PyYAML](https://pyyaml.org/) | 6.0.3 | YAML 配置与合同读取 | MIT |
| [Requests](https://github.com/psf/requests) | 2.34.2 | HTTP 数据访问 | Apache-2.0；SOCKS 扩展的依赖另列物料清单 |
| [skfolio](https://www.skfolio.org/) | 0.20.2 | 投资组合研究工具 | BSD-3-Clause |
| [Typer](https://github.com/fastapi/typer) | 0.27.2 | 命令行入口 | MIT |
| [Uvicorn](https://uvicorn.dev/) | 0.54.0 | 后端应用服务 | BSD-3-Clause |
| [websockets](https://github.com/python-websockets/websockets) | 16.1.1 | WebSocket 通信 | BSD-3-Clause |

## 前端与交互依赖

感谢以下项目的作者及贡献者。库代码、复制的模板与图标分别保留原许可，构建压缩不能丢失必要声明。

| 项目与作者或团队 | 核对版本 | 为 QRS 提供的能力 | 许可依据摘要 |
|---|---|---|---|
| [i18next](https://github.com/i18next/i18next) 与 [react-i18next](https://github.com/i18next/react-i18next)，i18next 团队 | 27.2.12 / 18.0.3 | 界面消息、复数与语言订阅 | MIT |
| [html-parse-stringify](https://github.com/HenrikJoreteg/html-parse-stringify)，Henrik Joreteg 与 i18next | 4.0.1 | react-i18next 的间接依赖 | MIT |
| [React / React DOM](https://react.dev/)，React 团队与贡献者 | 19.3.0 | 界面组件与渲染 | MIT |
| [Base UI](https://github.com/mui/base-ui)，MUI 团队 | 1.8.0 | 基础交互组件 | MIT |
| [TanStack Query](https://github.com/TanStack/query)、[Router](https://github.com/TanStack/router)、[Table](https://github.com/TanStack/table)，Tanner Linsley 与贡献者 | 5.104.0 / 1.170.40 / 8.21.3 | 查询、路由与数据表格 | MIT |
| [TradingView Lightweight Charts](https://github.com/tradingview/lightweight-charts)，TradingView | 5.2.1 | 金融时间序列图表 | Apache-2.0，并核对公开告知要求 |
| [TradingView stacked area 插件](https://github.com/tradingview/lightweight-charts/tree/master/packages/lwc-plugin-stacked-area-series)，TradingView | 1.0.0 | 堆积面积序列 | Apache-2.0 |
| [Apache ECharts](https://github.com/apache/echarts)，Apache ECharts 贡献者 | 6.1.0 | 研究统计图表 | Apache-2.0 |
| [Mermaid](https://github.com/mermaid-js/mermaid)，Mermaid 团队 | `@mermaid-js/tiny` 12.4.1 | 设计文档中的流程图 | MIT |
| [Radix Icons](https://github.com/radix-ui/icons)，Radix 团队 | 1.3.2 | 图标 | MIT |
| [Tabler Icons](https://github.com/tabler/tabler-icons)，codecalm 与贡献者 | 3.48.0 | 图标 | MIT |
| [Lucide](https://github.com/lucide-icons/lucide)，Eric Fennis 与贡献者 | 0.544.0 | 图标 | 包声明 ISC；继承图标的附带声明随包核验 |
| [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss)，Tailwind Labs 与贡献者 | 4.3.3 | 样式体系 | MIT |
| [tailwind-merge](https://github.com/dcastil/tailwind-merge)，Dany Castillo；[tw-animate-css](https://github.com/Wombosvideo/tw-animate-css)，Luca Bosin | 3.7.0 / 1.4.0 | 样式合并与动画 | MIT |
| [class-variance-authority](https://github.com/joe-bell/cva)，Joe Bell | 0.7.1 | 组件样式变体 | Apache-2.0 |
| [clsx](https://github.com/lukeed/clsx)，Luke Edwards | 2.1.1 | 类名组合 | MIT |
| [cmdk](https://github.com/pacocoursey/cmdk)，Paco 与贡献者 | 1.1.1 | 命令菜单 | MIT |
| [Zod](https://github.com/colinhacks/zod)，Colin McDonnell 与贡献者 | 4.6.5 | 前端数据校验 | MIT |
| [react-markdown](https://github.com/remarkjs/react-markdown)，Espen Hovlandsdal 与贡献者 | 10.1.0 | Markdown 页面渲染 | MIT |
| [remark-gfm](https://github.com/remarkjs/remark-gfm)、[remark-parse](https://github.com/remarkjs/remark)、[unified](https://github.com/unifiedjs/unified)，Titus Wormer 与贡献者 | 4.0.1 / 11.0.0 / 11.0.5 | 文档解析与扩展 | MIT |
| [compression](https://github.com/expressjs/compression)，Express 贡献者 | 1.8.2 | 响应压缩 | MIT |
| [http-proxy-middleware](https://github.com/chimurai/http-proxy-middleware)，Steven Chim 与贡献者 | 4.2.0 | 服务入口代理 | MIT |
| [sirv](https://github.com/lukeed/sirv)，Luke Edwards | 3.0.2 | 静态资源服务 | MIT |

前端直接复用了 Kiranism 的 [next-shadcn-dashboard-starter](https://github.com/Kiranism/next-shadcn-dashboard-starter) 模板与组件。保留的版权行为 `Copyright (c) 2023 Kiranism`，完整 MIT 文本位于 [vendor/LICENSE](frontend/vendor/next-shadcn-dashboard-starter/LICENSE)。该目录作为复制源码单独核对版本、修改范围和内部组件来源，固定上游提交为 `7705dfc0d13889e45c26a55ad5908da6a7a9a605`，公开树仅保留实际复用的基础控件源码；模板许可不能代替其所含各项资源的许可。

TradingView 的版本告知为：**TradingView Lightweight Charts™ — Copyright (с) 2025 TradingView, Inc.**，来源为 [v5.2.1 NOTICE](https://github.com/tradingview/lightweight-charts/blob/v5.2.1/NOTICE)，项目链接为 [TradingView](https://www.tradingview.com/)。其[官方使用说明](https://tradingview.github.io/lightweight-charts/docs)要求在网站或应用的公共页面提供相应告知和链接；“设置 → 关于”已提供同一原文与项目链接，并通过工作区和公开只读入口的浏览器可访问性核验。

## 可选研究、数据与交易能力

感谢以下项目为可选扩展提供能力。列入致谢表示实际依赖或接入关系，基础安装不会因此获得或启用全部扩展。

| 项目与团队 | 核对版本 | 使用范围 | 许可依据摘要 |
|---|---|---|---|
| [PyTorch](https://pytorch.org/)，PyTorch 贡献者 | 2.9.1 | `[gpu]` 因子计算 | 隔离安装包声明 BSD-3-Clause；附带组件保留各自 LICENSE / NOTICE |
| [LightGBM](https://github.com/microsoft/LightGBM)，Microsoft 与贡献者 | 4.7.0 | `[ml]` 预测模型 | 隔离安装包声明 MIT |
| [scikit-learn](https://github.com/scikit-learn/scikit-learn)，项目贡献者 | 1.9.1 | `[ml]` 机器学习工具 | BSD-3-Clause |
| [VN.py](https://www.vnpy.com/)，VN.py 团队与贡献者 | 4.4.0 | 可选回测与交易框架 | MIT |
| [vnpy_portfoliostrategy](https://github.com/vnpy/vnpy_portfoliostrategy)，VN.py 团队与贡献者 | 1.0.5 | 组合回测适配 | MIT |
| [vnpy_ib](https://github.com/vnpy/vnpy_ib)，VN.py 团队与贡献者 | 10.45.1.0 | IBKR 适配 | 包声明 MIT，IB API 单独核对 |
| [Polars](https://www.pola.rs/)，Ritchie Vink 与贡献者 | 1.44.2 | 可选表格计算 | MIT，保留附带声明 |
| [Alphalens Reloaded](https://github.com/stefan-jansen/alphalens-reloaded)，Stefan Jansen、原 Alphalens 作者及贡献者 | 0.4.6 | 可选因子研究工具 | Apache-2.0 |
| [PyMySQL](https://github.com/PyMySQL/PyMySQL)，项目贡献者 | 1.2.3 | 可选数据库数据源 | MIT |
| [openpyxl](https://openpyxl.readthedocs.io/)，openpyxl 贡献者 | 3.1.5 | 读取深交所证券目录工作簿 | MIT |
| [et-xmlfile](https://foss.heptapod.net/openpyxl/et_xmlfile)，openpyxl 贡献者 | 2.0.0 | openpyxl 使用的 XML 处理库 | MIT，随包保留所用 Python 标准库代码的许可说明 |
| [OpenBB](https://github.com/OpenBB-finance/OpenBB)，OpenBB 团队与贡献者 | core 2.0.1；fred / sec 2.0.0 | 可选数据获取与供应商格式转换 | 这三个安装包声明 Apache-2.0，逐包保留证据 |
| [openbb-yfinance](https://github.com/deeleeramone/openbb-danglewood)，包所指向的维护者及上游贡献者 | 2.0.0 | 现有 Yahoo 数据接入，继续保留 | 当前安装包声明 AGPL-3.0-only，独立核验分发来源及完整条款 |
| [yfinance](https://github.com/ranaroussi/yfinance)，Ran Aroussi 与贡献者 | 1.7.0 | 经现有 OpenBB 路径获取 Yahoo 行情 | Apache-2.0；数据使用权按供应商条件另行核对 |

当前 IB API 10.50.2 的安装元数据声明 `GPL-3.0-or-later`，其官方分发来源、随附条款及与安装包的一致性仍需核实；该结论不能从 `vnpy_ib` 的 MIT 许可推导。MT5 终端、Wine、CUDA 运行时、代理程序及其实际分发内容分别盘点。客户端代码许可也不能代替 Yahoo、交易所、券商或其他数据提供方的数据使用和再分发条件。

## 数据接口调研参考

感谢 [simonlin1212 与 a-stock-data 的贡献者](https://github.com/simonlin1212/a-stock-data) 整理 A 股公开数据接口、字段单位和历史覆盖限制。QRS 在接入调研中参考了该项目的 [v3.11.2 资料](https://github.com/simonlin1212/a-stock-data/tree/e48df42f8ca9fdd1096016f12d1e2db3e1caf2c1)。QRS 不随附该项目的 Skill。各项数据的来源与使用条件按实际提供方分别核对。

## 因子定义与论文来源

我们感谢以下研究作者和项目贡献者公开其研究与工具。来源公式与 QRS 的实现、数值约定和验收范围分别记录；引用不意味着原作者认可本实现或收益表现。

| 来源与作者 | 固定版本与使用内容 | 许可与保留要求 |
|---|---|---|
| [101 Formulaic Alphas](https://arxiv.org/pdf/1601.00991v3)，Zura Kakushadze；WorldQuant LLC | `1601.00991v3`，附录 A 的 101 项来源定义 | QRS 按公开学术资料复现 101 个计算规则，发行内容为 QRS 算子表达式。收益率展开、日均成交额、窗口取整、行业去均值与有效值处理见数值合同。附录 B 说明 WorldQuant LLC 保留附录 A 公式和代码的权利；原论文请从作者链接获取 |
| [Qlib](https://github.com/microsoft/qlib)，Microsoft 与贡献者 | 提交 `8a165037314818e6d6b93dc165841e5582063a74`，Alpha158 的 158 项及配置语义 | MIT；原版权声明与完整文本保留于 [QLIB-LICENSE.txt](backend/src/qrs/factor/library/catalogs/QLIB-LICENSE.txt) |
| [FactorMiner](https://arxiv.org/abs/2602.14670v1)，Yanlong Wang、Jian Xu、Hongkang Zhang、Shao-Lun Huang、Danny Dongning Sun、Xiao-Ping Zhang | `2602.14670v1`，附录 P 的 110 项 | 该论文版本标注 CC BY 4.0；保留作者、论文和许可链接，并标示 QRS 的公式转换与自定数值约定；作者软件另按其独立许可核验 |

## 开发与验证工具致谢

我们也感谢 Python、Node.js 及其生态维护者，以及以下直接用于开发、构建和验证的项目。开发工具与运行时依赖分别盘点，工具被使用不代表其全部代码进入发行物。

| 项目与贡献者 | 在 QRS 中的用途 |
|---|---|
| [uv / Ruff](https://github.com/astral-sh)，Astral 与贡献者；[Hatchling](https://github.com/pypa/hatch)，PyPA 与贡献者 | Python 环境、代码规范和安装包构建 |
| [pytest](https://github.com/pytest-dev/pytest)、[pytest-cov](https://github.com/pytest-dev/pytest-cov)、[HTTPX](https://github.com/encode/httpx) | 自动测试、覆盖率与接口验证 |
| [mypy](https://github.com/python/mypy)、[pandas-stubs](https://github.com/pandas-dev/pandas-stubs)、[typeshed](https://github.com/python/typeshed) 的 `types-pyyaml` / `types-requests` | Python 类型检查与第三方类型定义 |
| [PyPortfolioOpt](https://github.com/robertmartin8/PyPortfolioOpt)，Robert Andrew Martin 与贡献者 | 开发环境中的组合研究工具 |
| [pnpm](https://github.com/pnpm/pnpm)、[Vite](https://github.com/vitejs/vite)、`@vitejs/plugin-react`、`@tailwindcss/vite` | 前端依赖管理与构建 |
| [TypeScript](https://github.com/microsoft/TypeScript)，Microsoft 与贡献者；[DefinitelyTyped](https://github.com/DefinitelyTyped/DefinitelyTyped) 的 `@types/node` / `@types/react` / `@types/react-dom` | 前端类型系统与声明 |
| [ESLint](https://github.com/eslint/eslint)、`@eslint/js`、[typescript-eslint](https://github.com/typescript-eslint/typescript-eslint)、[globals](https://github.com/sindresorhus/globals) | 前端代码检查 |
| [eslint-plugin-react-hooks](https://github.com/facebook/react)、[eslint-plugin-react-refresh](https://github.com/ArnaudBarre/eslint-plugin-react-refresh) | React 使用与更新规则检查 |
| [openapi-typescript](https://github.com/openapi-ts/openapi-typescript)，Drew Powers 与贡献者 | 从后端接口合同生成前端类型 |

## 维护和分发规则

新增或升级依赖时，同步核对来源、版本、用途和许可文件；复制源码还需记录原提交与修改范围。完整传递依赖和附带二进制组件通过软件物料清单列出，人工核验特殊条款与待决来源。移除依赖时，历史版本的原声明继续随其原产物保存。

MIT 通常要求分发副本或重要部分时保留版权与许可声明；界面署名由具体项目条款决定。[MIT 原文](https://opensource.org/license/mit)所要求的原声明与本文的主动致谢共同保留。即使项目没有署名义务，我们仍公开说明其贡献。

正式公开前，须使本文件、公开源码树、安装组合、构建产物和“设置 → 关于”一致，并保存所有必要许可文本。凡仍标为待核实的分发事项，须取得明确依据后再纳入对应公开产物。
