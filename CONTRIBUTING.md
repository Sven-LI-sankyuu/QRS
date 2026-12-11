# 贡献指南

欢迎向 **QRS**（Quant Research System）提交问题反馈、文档改进与平台能力贡献。提交改动前，请先阅读 [核心原则](docs/Principle.md) 与 [系统架构](docs/Architecture.md) 以对齐长期设计边界。

## 一、平台贡献与工作区边界

QRS 将公共平台能力与个人研究工作区清晰隔离：

- **留在工作区的内容**：个人交易策略、私有因子、实验方案、真实账户配置与机构专属适配，保存在独立的本地工作区 `workspace/`（本地定制扩展位于 `workspace/extensions/`），由工作区自己的 Git 管理。
- **适合提交到平台仓库的内容**：脱离具体策略、账户和机器仍可独立说明合同与验证方法的通用能力、公开数据源或券商协议修复、文档与手册改进、以及可公开运行的最小示例。

## 二、开发环境与提交前检查

后端要求 Python 3.13 与 `uv`，前端 Node.js 与 `pnpm` 版本见 `frontend/package.json`。

### 2.1 后端验证

```bash
uv sync --project backend --locked --extra vnpy
uv run --no-sync --project backend ruff check backend/src backend/tests
uv run --no-sync --project backend ruff format --check backend/src backend/tests
uv run --no-sync --project backend pytest backend/tests --basetemp temp/pr-pytest
backend/.venv/bin/python examples/classic_channel/run.py temp/pr-check
```

### 2.2 前端与静态文档站验证

```bash
pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend exec tsc -b
pnpm --dir frontend lint
pnpm --dir frontend build
pnpm --dir frontend build:pages
```

## 三、开发与文档约定

1. **以 VN.py 为主交易框架**：涉及策略回测与持续部署改动时，优先复用 VN.py 现有能力并遵守 [策略双端一致合同](docs/design/StrategyCoreParity.md) 与 [部署设计](docs/design/BrokerDeployment.md)。
2. **正确地失败**：缺失输入、不支持的参数或口径冲突直接返回清晰错误，保持真实账户事实与公开样本可复现。
3. **验证实际输出**：所有临时测试脚本与产物放入 `temp/`，核对生成的实际数据文件或浏览器渲染结果后再提交。
4. **公开洁净与许可**：提交内容严禁包含真实账户编号、API 密钥、本机绝对路径或未确认再分发依据的第三方材料。自有代码与文档默认按 [AGPL-3.0-only](LICENSE) 许可发布；涉及商业授权相关问题见 [COMMERCIAL.md](COMMERCIAL.md)。

## 四、提交 Pull Request

1. 保持单次 Pull Request 聚焦单一明确主题，在描述中说明解决的问题、改动范围及对应的测试验证结果。
2. 涉及命令、数据结构或用户可见流程变动时，同步更新 `README.md`、`docs/manual/` 或相关设计文档。
