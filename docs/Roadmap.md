# QRS 长期演进路线图

本文档记录 **QRS（Quant Research System）** 的长期产品演进方向、生态分工与里程碑依赖，作为持续维护的长期指南使用，不绑定刚性周次排期。具体落地按单次开发计划拆解并验收；核心原则与边界继续以 [Principle](Principle.md)、Branding 与 [Architecture](Architecture.md) 为准。

## 一、核心产品定位

- **中文定位**：**为 Coding Agent 而构建的量化研究工作区。**
- **English Positioning**：**The Quant Research Workspace for Coding Agents.**
- **价值说明**：让研究员借助 Claude Code、Codex、DeepSeek Harness 或任何 Coding Agent，将市场假设转化为可复现的因子研究、策略回测与持续运行的交易策略。

QRS 作为金融领域的专用 Agent 运行支撑环境（Domain-specific Agent Harness），保持模型与客户端完全中立。文档与社区传播坚持中文在首位、英文通过显眼顶部入口一键直达的多语言布局，对外保持“早期预览版（Early Preview），欢迎体验与共创”的开放形态。

## 二、长期演进主线

```mermaid
flowchart LR
    Core[产品底座：因子到部署闭环 + 多市场接入] --> Eco[生态外延：qrs-dsh 插件 + 独立 Quant Skills]
    Eco --> Discover[可发现性：传统 SEO + AI SEO / llms.txt + 外部目录]
    Discover --> Lab[内容飞轮：Quant Lab 公开案例 + 真实演示]
    Lab --> Community[真实用户反馈与共创 Issue / PR]
    Community --> Core
```

### 2.1 产品体验、品牌透明度与低门槛上手

- 保持中文 README 首位与醒目置顶英文入口，让海内外访客在首屏快速识别定位与使用方式。
- 官网交互动画与示例收益曲线明确标注合成演示口径，维护学术级真实性；逐步补齐英文核心导览与快速上手文档。
- 持续优化本地首次体验链路（Agent 一句话部署 + Docker / `uv` 快速启动），并制作 60 至 90 秒真实端到端操作录屏与轻量 GIF。

### 2.2 传统 SEO 与 AI SEO（GEO）长期资产

- **传统 SEO（搜索引擎优化）**：在 GitHub Pages 构建流中长期自动维护语义化 Meta、Open Graph 社交分享卡片、结构化数据（JSON-LD）、静态可索引页面摘要、`sitemap.xml` 与 `robots.txt`，补齐并持续维护 GitHub 仓库 Topics 与高质量外部清单（`awesome-quant`、`awesome-quant-skills`、`awesome-chatgpt-trading`、`skills.sh`）收录。
- **AI SEO / GEO（生成式引擎优化）**：随每次文档更新自动同步官网 `/llms.txt` 与 `/llms-full.txt`，在 README 与手册中维护客观诚实的技术路线对比表与结构化 FAQ，并把通过 QRS 验收的公开研究导出为官网专题页（Quant Lab），形成对人类搜索与大模型检索双重友好的高密度信源。

### 2.3 因子研究到策略部署的全链路闭环与 Binance 整合

当前因子底层数据、PIT（Point-in-Time，历史时点可知）面板、3.0 显式标签与事件路径已具备基础框架，下一阶段重点联合量化专家评审并补齐“单因子深度诊断与可视化改版 → 多因子合成与组合构建 → 形成冻结 Strategy 与回测验账 → 挂接持续 Deployment（含 Binance 现货与永续合约）”的全链路闭环。详细需求、专家评审清单与实测建议框架见 [因子研究到策略部署全链路闭环需求文档](design/FactorToDeploymentRequirements.md)。

### 2.4 独立生态仓库：`qrs-dsh` 与可脱离平台的 Quant Skills

- **独立 `qrs-dsh` 仓库（DeepSeek Harness 插件）**：面向 DeepSeek Harness（`dsh`）的插件优先生态，规划建立独立公开仓库 `qrs-dsh`，打上 `dsh-plugin` 主题并发布至 npm。插件以薄适配壳桥接本机 `qrs` CLI（检测环境、引导初始化、注册标准工具、自动注入研究 Skills），后续按需通过 DSH Web UI 扩展点嵌入 QRS 只读实验摘要侧栏；QRS 后端核心继续保持完全 Agent 无关，不引入 DSH 反向依赖。
- **独立 Quant Skills 集合**：逐步提炼可脱离 QRS 平台独立运行的金融科学研究方法 Skills（在现有 `research-factor`、`research-futures-attribution` 基础上，拓展过拟合检验、论文复现、交易归因、组合风控等），让外部用户先通过 Skill 受益，再自然进入 QRS 完整研究环境。
- **分层许可策略**：QRS 平台核心继续沿用 AGPL-3.0 许可；独立仓库 `qrs-dsh` 适配插件与独立分发的 `research-*` 方法类 Skills 允许采用 MIT 许可（文档与案例按需搭配 CC BY 4.0），降低社区接入与二次分发门槛。

### 2.5 远期学术方向：金融 Agent 评测基准（Quant Bench）

在产品闭环、公开研究案例集（Quant Lab）与生态插件稳定之后，依托 QRS 的确定性回放与防泄漏数据环境，探索构建面向 Coding Agent 金融研究能力的公开评测基准（覆盖因子实现正确性、未来函数纠错、论文复现、样本外改进与交易归因），坚持独立评测任务与可核验 Ground Truth，避免以平台合规程度替代真实金融能力。

## 三、里程碑顺序（按依赖推进）

| 里程碑 | 核心目标 | 完成标志 |
| --- | --- | --- |
| M1：品牌定调与双轨 SEO 基建 | 确立新产品定位，升级中英文 README、官网 Meta/OG/预渲染、`/llms.txt`、`sitemap.xml` 与 GitHub Topics | 公开仓库与官网通过静态抓取、社交卡片与 6 门禁审计验证 |
| M2：真实演示与首批外部触达 | 完成 3 分钟快速体验脚本、60 至 90 秒真实操作录屏与首批 Quant Lab 公开专题，提交首批 Awesome 目录 | 干净环境可复现一键启动，社区渠道获得首批真实外部反馈 |
| M3：因子全链路闭环与 Binance 接入 | 引入量化专家评审需求并落地深度诊断可视化、多因子合成组合、策略回测与 Binance 持续部署闭环 | 美股与 Binance 公开样本完成从单因子到模拟/观察部署的端到端实测 |
| M4：`qrs-dsh` 与独立 Quant Skills 发布 | 上线独立 MIT 许可的 `qrs-dsh` 插件仓库与独立研究 Skills 目录，对接 DSH 生态流量 | 通过 `dsh plugin add` 实测跑通研究闭环，QRS 核心零反向耦合 |
| M5：持续内容飞轮与 Quant Bench 立项 | 常态化产出公开研究案例并汇总社区 Issue，启动独立金融 Agent Benchmark 设计 | 形成可持续的开源贡献与学术评测基础设施 |
