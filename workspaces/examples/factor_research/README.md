# 独立因子研究与原始值复用

在仓库根目录使用 Python 3.13 环境和空工作区执行以下命令。

```sh
uv pip install --python .venv/bin/python './backend[research]'
.venv/bin/python workspaces/examples/factor_research/run.py --workspace /absolute/empty/workspace
```

示例离线生成上海价格指数与纽约总回报日线，通过正式 CLI 初始化工作区、发布数据、冻结突破事件实验、运行、发布原始数值，再更换标签跨度并引用已发布值。结果保存在新工作区的 `research/public-input-example/receipt.json`；原始值通过正式查询读回并逐项核对。

数据有明确开收盘价差，标签使用下一日开盘入场、后续收盘退出，路径第零期表示入场当日开盘到收盘的价格变化。所有数值均为合成样本，只验证程序合同。

固定范围使用 `fixed_scope`，不声称历史成分已核验。收盘可用是显式假设，原获取时间保留。复用要求区间、标的、频率、时间网格、辅助源、整仓代码及因子来源完全一致；只有标签或分析方法可以改变。修改公共代码后须重新运行示例，不能给旧工件补字段延续身份。
