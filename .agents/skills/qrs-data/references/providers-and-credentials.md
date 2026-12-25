# 数据源选型、凭据引导与本地代理排查参考

本参考隶属 `$qrs-data`，供选源与网络连通排查时查阅。先核对已有版本、覆盖、可知时间和研究资格，按需补缺。费用、地区和开户条件见 [接入指南](../../../../docs/manual/data-sources.md) 的官方链接，核对于 2026-12-14。

## 一、按研究目标选源

| 用户目标 | 首选来源 | 门槛与凭据 | Agent 动作 |
| --- | --- | --- | --- |
| 首次跑通流程 / 离线自检 | `qrs demo seed` 或 `workspaces/examples/classic_channel/run.py` | 零网络、零密钥 | 全自动完成，无需向用户索要任何凭据 |
| 美股与 ETF 日线 | Yahoo Finance | 免密钥，OpenBB 路径另需 data 扩展 | 审计交易日和复权口径。Stooq 仅作显式展示备用，东方财富用于 A 股核心看盘 |
| 沪深300、中证500价格指数 | 中证 `csi.cn_index.1d.price` | 免密钥，手动按需 | `qrs data collect-csi --help`。历史发布时间未知时仅供探索，`source_peg` 定义与量额单位待核验，不计算正式估值分位 |
| 当天盘后涨跌家数观察 | 腾讯 `tencent.cn_breadth.snapshot` | 免密钥，完整分页 | `qrs data collect-breadth --help`。上游无历史日期和固定快照令牌，分页、统计必需字段或范围核验失败即拒发。状态查询不联网 |
| 沪深交易所现行证券目录 | 上交所、深交所 | 免密钥，深交所需 data 扩展的 openpyxl | `qrs data collect-listing {sse,szse} --help`。只获取现行观察，完整名录不能倒填历史成员；科创板保留来源产品分类边界 |
| 沪深京按日期整包观察 | 通达信 `tdx.cn_daily_package.snapshot` | 免密钥，按交易日手动取整包 | `qrs data collect-tdx --help`。核对六个文件和目录映射，含非股票及零值记录；量额单位、币种和日线研究资格仍待逐产品验证 |
| 上交所两融单日报告 | `sse.cn_margin.1d.report` | 免密钥，完整分页，业务日由响应证明 | `qrs data collect-margin --help`。融资金额以元计，融券数量单位依证券类型；缺失金额留空，历史公开时刻未知，只供取得后的探索 |
| 深交所两融单日报告 | `szse.cn_margin.1d.report` | 免密钥，手动整批获取，每页须有同一业务日 | `qrs data collect-margin 2026-12-22 --exchange szse`。核对响应 `metadata.subname`、页次和列单位。融资余额按百万元精度折算至元，显示零不能证明精确为零。保留实际收件时间，限探索 |
| 历史A股股票池、公司行动与两融因子 | 尚无通过本项目完整验收的默认来源 | 先查成员生效、披露时刻与历史修订证据 | 通达信与沪深两融明细已支持探索采集。BaoStock 目录须保留原始报文并核对末页，日线和交易所终止上市目录只做交叉核验，未证明全历史完整性。禁止用当前名单替代历史成员，或将交易所明细合计当作汇总总额 |
| 加密现货与 USDT 永续历史 | Binance 归档 | 无需密钥 | 区分成交、标记价与结算费率事件，核对覆盖 |
| 比特币反向期权 | Deribit 当前链 | 无需密钥 | 只做单点核验，禁止充当历史回测输入 |
| 用户自有表格或行情 | CSV / Parquet（Excel 先转格式） | 无需外部密钥 | 对齐合同和 `available_at`，通过 `qrs data merge` 发布 |
| 美股财报与行业分类 | SEC EDGAR | 通用 `SEC_USER_AGENT` | 核对应用与邮箱，官方财务与行业请求还要求 `contact_email` |
| 宏观经济指标（利率/CPI 等） | FRED | 官网免费注册领 `FRED_API_KEY` | 先用 `qrs data doctor --json` 检查状态；缺失时给出申请页并指导写入 `workspaces/local/.env` |
| 美股历史、目录与实时 | Alpaca | 仅模拟账户可用邮箱注册 | 历史需 `ALPACA_API_KEY` 和 `ALPACA_API_SECRET`，资产目录另校验官方 `ALPACA_API_ENDPOINT`。实时流读进程密钥对，分别确认 IEX、SIP 和交易授权 |
| 美股高精度分钟线 / 历史时点证券主档 | Massive（原 Polygon.io） | 官网注册（含免费档与付费档），填 `MASSIVE_API_KEY` | 缺失时给出申请页并说明免费/付费档速率与按月续传策略 |
| 终端测试和逐笔导出 | MT5 | 模拟条件按经纪商决定 | 已有标准包交给 `$qrs-backtest-ingest`，无需登录凭据。仅桥接服务进程配置 `QRS_MT5_BRIDGE_TOKEN` |
| 美股分钟历史与报表 | IBKR | 产品订阅与附加包单独核对 | 本机模拟会话，进程读取 `QRS_IBKR_PAPER_{HOST,PORT,CLIENT_ID,ACCOUNT}`。默认模拟／实盘为 Gateway 4002／4001，TWS 7497／7496，按实际设置核对。档案、Flex 与实盘授权独立 |
| 飞书通知 | 默认关闭 | 只在启用时核对渠道及路由 | 默认必填 `FEISHU_BOT_WEBHOOK`，签名 `FEISHU_BOT_SECRET` 可选。禁止用发送验证配置 |

## 二、安全与隐私红线

1. 让本人只在实际读取位置填写秘密。只读网页只复制空模板，不接收值。进程专用配置由对应服务提供。禁止在聊天、命令行、日志、异常或回复中回显值和账号。
2. 在工作区执行 `git ls-files -- .env configs/network/proxy.yaml` 应无输出，`git check-ignore .env configs/network/proxy.yaml` 应列出两项。旧工作区在本地 `.git/info/exclude` 追加缺失规则。已跟踪时先处理跟踪及泄露风险，保留公开示例，不覆盖现有文件。

## 三、受限局域网环境与本地代理服务管理

1. 先运行 `qrs data doctor --json`。只汇报 `access.checks` 对应用途的缺项、格式和依赖，不把字段齐全解释为授权、已入池或研究可用。
2. 仅需排查网络时运行 `qrs data doctor --online --json`。它检查代理，并对已启用且有传输策略的来源向首个允许域名根路径发送 HEAD。空列表可能表示无覆盖，状态码只代表这次请求。
3. 确保当前运行环境能够稳定访问目标数据源。若处于受限局域网或企业内网环境导致公共行情或接口频繁超时、连接重置，可在获得用户确认后协助配置并管理工作区级本地代理服务：
   - 先完成 Git 忽略核验（`configs/network/proxy.yaml` 必须未被跟踪且已被忽略），仅在实际文件缺失时复制 `configs/network/proxy.yaml.example`。
   - 按用户本地实际情况在 `configs/network/proxy.yaml` 中登记外部本地代理端口（`mode: external`）或受管本地代理服务（`mode: managed`，通过现有受管服务运维状态核对启停与健康）。
   - 在 `configs/data/transport-policy.yaml` 中配置 QRS 工作区级默认代理（支持 `default` 后优先复用）或按 `providers.<id>` 精确绑定 `proxy_profile`，对适合直连的源可显式保留 `mode: direct`。核对优先级更高的 `QRS_TRANSPORT_<PROVIDER>`，始终保持操作系统全局代理环境不变，禁止在网页界面添加代理引导文案，也禁止为验证状态启用交易或通知。

仅在真实任务中反复需要且系统不易发现的操作另建参考页；开通步骤归公开接入指南，协议字段和支持范围归源码及正式合同。退役来源退出新取推荐，获准旧版的读取说明继续保留。
