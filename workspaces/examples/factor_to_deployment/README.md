# 双因子研究到本地模拟

```sh
uv pip install --python .venv/bin/python './backend[vnpy,research]'
.venv/bin/python workspaces/examples/factor_to_deployment/run.py /absolute/empty/workspace
```

在仓库根目录使用 Python 3.13 环境安装交易和研究扩展。例子不访问网络，不需要账户凭据，直接使用当前解释器执行正式 CLI。`--synthetic` 选择合成工程夹具。每次使用空目录，模拟账户按工作区分配独立身份。

默认样本是 AMZN、GOOGL、NFLX 在 2017-01-03 至 2017-02-16 的 96 根公开日线，保留历史股份单位。原数据声明为 CC0，下载来源、父文件与切片摘要见 `source.json`；拆股与分红核查资料同时留存。这段窗口内研究价与未复权交易价逐值相同，样例不处理跨窗口公司行动。标的是固定研究选择，研究和回测区间重叠，结果用于工程体验。

运行依次完成原值研究、发布两个原值版本和一个合成值版本、工作区策略登记、同源重算回测、发布值回测、标准包验账与两次独立进程的本地模拟。动量和低波动取三日窗口，按方向后的截面平均秩等权打分，选择前两名，使用初始本金的 50%，第 4 个收盘获得完整输入，显式设置 `first_offset=2`，从第 6 个收盘起每三个观测调仓，2 月 15 日发出全部退出目标。信号在收盘后一秒形成，历史订单于下一交易日真实开盘撮合；模拟端用收到事件时的报价独立撮合。两端分别读取同一精确数据版本，持续端按原始行情预热和重算，重启时重复发送上一事件以检查去重。

完成后工作区保存：

| 位置 | 用途 |
| --- | --- |
| `result.json`、`verification.json` | 研究、回测和部署身份，逐时对齐结果及第一笔成交追溯 |
| `comparison.json` | 两个回测的统一比较投影 |
| `experiments/`、`strategies/rank.py` | 可修改并再次正式登记的方案与策略模板 |
| `storage/experiments/*/runs/*/canonical/` | 同一 Run 发布前验收的标准包及原生证据 |
| `storage/release/source-experiment-comparison.json` | Release 与来源回测的共同参数、差异和数据版本 |
| `storage/deployments/factor-rank-paper/journals/rank-v1/` | 输入、实际分数、目标、订单关联与恢复检查点 |

`verify.py` 核对实际决策分数与同次报告、双端逐时结果、每笔成交的目标有效期、完整终期退出和查询投影，并检查目标表的生效与失效时间和诊断一致。历史驱动要求下一开盘执行；持续权重驱动只执行账户当前时钟内有效的目标，输入另一个未来生效时间会在发单前失败。失败沿用持久停单和恢复核对，不创建延迟权重队列。结束后本地模拟保持暂停和停单。整个演示在一个自然日内完成，账户汇总可以核验，缺少跨日账户时序的主图保持缺失；历史回测图表提供完整 32 日路径。网页仍使用现有策略、实验、比较和部署入口。

每个实例通过 `factor_values_refs` 显式选择发布值或同源计算；原值公式、合成权重、源码、参数、行情版本、时点网格、范围或摘要不匹配会失败。扩展到新样本时重新冻结数据并明确重算。修改 `strategies/rank.py` 或方案后重新登记，不修改已经冻结的运行或 Release。

## 退出核查

第一段有持仓，有限输入结束时日志中的 `vnpy_shutdown=detached` 只表示本段释放资源。第二段复用原检查点，发现已停单就中止。两段都不要求常驻观察。整次退出会依次尝试停单和暂停，并将分别读回的状态写入 `cleanup.json`。`unverified` 表示该项未核实。`verification.json` 仅记录验账，只有验账通过且收尾成功才生成 `result.json`。中断后保留原票、持仓和检查点，停单不代表已经平仓或正式停机核对达到 `verified`。

强制终止或断电可能跳过清理。先绑定本次工作区，核对清单、登记和账户停单状态。

```sh
export PATH="$PWD/.venv/bin:$PATH"
export QRS_WORKSPACE=/absolute/empty/workspace
export QRS_STORAGE_ROOT="$QRS_WORKSPACE/storage"
export QRS_RUNTIME_ROOT="$QRS_WORKSPACE/.runtime"
qrs deployment validate-manifest "$QRS_WORKSPACE/deployments/rank/deployment.yaml"
cat "$QRS_STORAGE_ROOT/deployments/factor-rank-paper/deployment.json"
cat "$QRS_STORAGE_ROOT/deployments/factor-rank-paper/control.json"
qrs deployment kill-switch-status factor-rank-paper
```

确认清单与登记均为本例的 `factor-rank-paper`、`paper`、`paper_sim`，且两处 `account_digest` 一致。摘要可在清单文件内查看。只对该实例补做未完成的操作，再重读两项状态，预期为 `halted` 和 `paused`。

```sh
qrs deployment halt factor-rank-paper --reason "一次性模拟中断"
qrs deployment set-state factor-rank-paper paused --reason "一次性模拟中断"
qrs deployment kill-switch-status factor-rank-paper
cat "$QRS_STORAGE_ROOT/deployments/factor-rank-paper/control.json"
```

身份不符时停止操作。保留首次停单原因，逐笔核对遗留风险，不解锁、撤单或清仓。
