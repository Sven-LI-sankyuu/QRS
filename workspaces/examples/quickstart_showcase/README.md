# 离线首秀

在源码仓库根目录执行。使用 Python 3.13 和新空目录。安装依赖后可断网运行，运行时间受机器和磁盘负载影响。快速检查安装可先跑十日经典通道案例。

```sh
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/quickstart_showcase/run.py ./workspaces/showcase
export QRS_WORKSPACE="$PWD/workspaces/showcase"
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
```

按 docs/GettingStarted.md 启动网页，前后端均使用上面的绝对路径。已有服务时使用独立端口，保留现有工作区绑定。脚本只在指定目录生成样本，不启动网页、连接真实账户、发送通知或发布结果。网页的概览、刷新和引导均不会启动示例。进入看盘终端会按所选市场请求行情，断网时仍可查看本地研究。

## 核对结果

查看 `workspaces/showcase/result.json` 中各项的 `url`、实验身份和运行身份。脚本用固定种子生成 SYN01 至 SYN14 的合成日线，按纽约交易所收盘时间发布同一数据版本。研究区间为 2024 年的 252 个交易日。前后保留额外行情，窗口预热和远期标签仍受各自的样本边界约束。合成走势只供核对计算流程。

- `base` 与 `half` 在 SYN01 上使用同一 20 日突破、10 日退出规则。初始资金均为 100,000 美元，佣金和滑点为零。目标总敞口分别为 60% 与 30%。在策略回测页输入对照分组 `quickstart-compare`，点击“比较本组”。现行比较合同会显示 `comparable=false`，列出总敞口和策略参数差异。可并排查看两条曲线，点进详情按“上一笔”核对成交与决策。
- `study` 比较动量、低波动和二者的等权合成分数。逐一切换 1、5、20 日预测期，检查五组净值、滚动 20 期排序信息系数、缺失期和扣费变化。按双边换手分别计佣金与滑点各万分之五。`verification.factors` 应有九组结果，记录逐期样本缺口及再平衡网格的缺失日期。
- `portfolio` 按动量、均线距离和低波动综合排名筛选，每十个交易日调仓，按波动率倒数分配，目标总敞口为初始资金的 45%。在组合仓位区分别查看目标与实际持仓，成交、现金最低值与回撤见 `verification.backtests`。
- `paper` 绑定基准版和本批独占的本地模拟账户，只输入前 72 个交易日，覆盖一次完整突破和退出。回放截止时间、实际启动时间和末次账户事实时间分开记录。脚本对照冻结输入与事件日志，逐笔汇总账户流水，核验现金与权益。退出后应为已停单、已暂停、无挂单、无持仓和无待观察任务。有限输入结束后，页面可能显示观察滞后和持仓历史仅部分覆盖。按最后账户事实与当前告警核对。

## 中断和复查

阶段失败会以非零状态退出。保留原目录、错误和日志，查看 `result.json` 的 `failed` 字段和 `cleanup.json` 的分项读回结果。完整重跑需要另选空目录。强制终止可能来不及写入回执，先按上文绑定本批工作区，再检查本批清单和登记。

```sh
.venv/bin/qrs deployment validate-manifest "$QRS_WORKSPACE/deployments/channel_paper/deployment.yaml"
cat "$QRS_STORAGE_ROOT/deployments/classic-channel-paper/deployment.json"
.venv/bin/qrs deployment kill-switch-status classic-channel-paper
.venv/bin/qrs deployment view classic-channel-paper
```

核对清单、登记和账户摘要一致，确认本批环境为 `paper`、券商为 `paper_sim`、数据库位于本批工作区。仅对已核实的本批实例补做缺少的操作，分别读回 `halted` 与 `paused`。

```sh
.venv/bin/qrs deployment halt classic-channel-paper --reason "首秀模拟中断"
.venv/bin/qrs deployment set-state classic-channel-paper paused --reason "首秀模拟中断"
.venv/bin/qrs deployment kill-switch-status classic-channel-paper
.venv/bin/qrs deployment view classic-channel-paper
```

停单、暂停和账户核对各自独立。若仍有持仓、挂单、未知成交、未决停机或告警，保留日志与账户库，逐项人工核查。禁止为消除提醒而恢复下单、自动平仓或撤保护。
