import type { MetricSummary } from '@/lib/schemas'

/** 从说明正文提取首个非空段落，供页头和目录摘要复用。 */
export function descriptionSummary(value: string) {
  return (
    value
      .trim()
      .split(/\r?\n\s*\r?\n/)[0]
      ?.trim() ?? ''
  )
}

export type MetricKey = keyof Pick<
  MetricSummary,
  | 'total_net_pnl'
  | 'total_return'
  | 'annual_return'
  | 'benchmark_total_return_percent'
  | 'excess_total_return_percent'
  | 'sharpe_ratio'
  | 'sortino_ratio'
  | 'calmar_ratio'
  | 'max_ddpercent'
  | 'total_turnover'
  | 'daily_turnover'
  | 'cumulative_turnover_ratio_percent'
  | 'average_daily_turnover_ratio_percent'
  | 'annualized_turnover_ratio_percent'
  | 'total_commission'
  | 'daily_commission'
  | 'total_slippage'
  | 'daily_slippage'
  | 'total_transaction_cost'
  | 'transaction_cost_ratio_percent'
  | 'total_trade_count'
  | 'completed_trade_count'
  | 'daily_trade_count'
>

export const metricDefinitions: Array<{
  key: MetricKey
  label: string
  kind: 'percent' | 'number' | 'money' | 'integer'
  group: 'performance' | 'activity' | 'cost'
}> = [
  { key: 'total_net_pnl', label: '净盈亏', kind: 'money', group: 'performance' },
  { key: 'total_return', label: '累计收益率（Cumulative Return）', kind: 'percent', group: 'performance' },
  { key: 'annual_return', label: '年化收益率（Annualized Return）', kind: 'percent', group: 'performance' },
  {
    key: 'benchmark_total_return_percent',
    label: '基准累计收益率（Benchmark Cumulative Return）',
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'excess_total_return_percent',
    label: '超额累计收益率（Cumulative Excess Return）',
    kind: 'percent',
    group: 'performance',
  },
  { key: 'sharpe_ratio', label: '夏普比率（Sharpe Ratio）', kind: 'number', group: 'performance' },
  { key: 'sortino_ratio', label: '索提诺比率（Sortino Ratio）', kind: 'number', group: 'performance' },
  { key: 'calmar_ratio', label: '卡玛比率（Calmar Ratio）', kind: 'number', group: 'performance' },
  { key: 'max_ddpercent', label: '最大回撤', kind: 'percent', group: 'performance' },
  { key: 'cumulative_turnover_ratio_percent', label: '累计双边换手率', kind: 'percent', group: 'activity' },
  {
    key: 'average_daily_turnover_ratio_percent',
    label: '日均双边换手率',
    kind: 'percent',
    group: 'activity',
  },
  { key: 'annualized_turnover_ratio_percent', label: '年化双边换手率', kind: 'percent', group: 'activity' },
  { key: 'total_turnover', label: '总成交额', kind: 'money', group: 'activity' },
  { key: 'daily_turnover', label: '日均成交额', kind: 'money', group: 'activity' },
  { key: 'total_trade_count', label: '总成交笔数', kind: 'integer', group: 'activity' },
  { key: 'completed_trade_count', label: '闭仓记录数', kind: 'integer', group: 'activity' },
  { key: 'daily_trade_count', label: '日均成交笔数', kind: 'number', group: 'activity' },
  { key: 'total_commission', label: '总手续费', kind: 'money', group: 'cost' },
  { key: 'daily_commission', label: '日均手续费', kind: 'money', group: 'cost' },
  { key: 'total_slippage', label: '总滑点成本', kind: 'money', group: 'cost' },
  { key: 'daily_slippage', label: '日均滑点成本', kind: 'money', group: 'cost' },
  { key: 'total_transaction_cost', label: '总交易成本', kind: 'money', group: 'cost' },
  { key: 'transaction_cost_ratio_percent', label: '交易成本/初始资金', kind: 'percent', group: 'cost' },
]

const labels: Record<string, string> = {
  strength: 'Rank IC 绝对值强度',
  mean_rank_ic: '带符号 Rank IC',
  rank_icir: '排序信息系数比率',
  rank_ic_win_rate: '方向一致率',
  top_minus_bottom_return: '顶底组收益差',
  value_coverage: '有效覆盖率',
  disabled: '已关闭',
  inactive: '未启用',
  initializing: '正在启动',
  healthy: '正常',
  cfd: '差价合约',
  forex: '外汇',
  futures: '期货',
  us_equity: '美股',
  global_crypto: '全球加密资产',
  mt5: 'MT5',
  vnpy: 'VN.py',
  qrs_parity: 'QRS 事件回放',
  independent: '独立决策策略',
  factor_evaluation: '因子评价',
  composite: '组合策略',
  others: '其他',
  broker: '券商',
  state: '状态',
  trend: '趋势',
  reversion: '反转',
  relative_value: '相对价值',
  carry: '持有收益',
  premia: '风险溢价',
  event: '事件',
  volatility: '波动率',
  microstructure: '微观结构',
  benchmark: '基准',
  other: '其他',
  completed: '已完成',
  partial: '部分完成',
  failed: '失败',
  cancelled: '已取消',
  running: '运行中',
  pending: '等待中',
  sending: '发送中',
  sent: '已送达',
  health_alert: '健康告警',
  order: '订单与交易计划',
  periodic_report: '周期报告',
  market_watch: '每日看盘',
  custom: '自定义提醒',
  registered: '已登记',
  passed: '已通过',
  needs_review: '需要复核',
  hot: '热态',
  warm: '温态',
  cold: '结果已释放',
  cooling: '正在释放',
  rehydrating: '正在重算',
  rehydrate_failed: '重算失败',
  research: '因子统计实验',
  raw: '原始值',
  processed: '处理值',
  combined: '组合分数',
  training: '历史训练切片',
  validation: '历史验证切片',
  final_observation: '历史最终观察切片',
  all: '全部观察区间',
  numeric_quality: '数值质量',
  cross_sectional: '横截面预测',
  mean_ic: '平均信息系数（IC）',
  correlation: '相关系数',
  ratio: '比例',
  defined: '有定义',
  undefined: '无定义',
  static_comparison_own: '组合对照：自身样本',
  static_comparison_common: '组合对照：共同样本',
  std_ic: '信息系数样本标准差',
  std_rank_ic: '排序信息系数样本标准差',
  direction_consistency_ic: '信息系数方向一致比例',
  direction_consistency_rank_ic: '排序信息系数方向一致比例',
  decimal_return: '十进制收益',
  current_constituents: '固定当前成分，含幸存者偏差',
  fixed_scope: '固定研究范围',
  valid: '有效',
  warmup: '预热',
  input_missing: '输入缺失',
  not_yet_available: '尚不可用',
  stale: '陈旧',
  confirmed_no_event: '已确认未触发',
  no_defined_periods: '没有有定义的评价期',
  sample_insufficient: '样本不足',
  no_defined_groups: '没有有定义的分组',
  ties_insufficient: '并列值不足以形成声明组数',
  constant_factor: '因子截面为常数',
  constant_label: '目标截面为常数',
  session_close: '按交易日历当日收盘假设，已报告迟到从严',
  reported_at: '按记录的实际可用时间',
  ratio_per_million_currency: '每百万货币单位的价格变动',
  not_applicable: '该样本无定义',
  DISARMED: '禁止下单',
  RECOVERING: '正在恢复',
  READY: '已就绪',
  ARMED: '允许执行',
  DEGRADED: '故障停单',
  CORRUPT: '日志损坏',
  observed: '观察已结束',
  observing: '持续观察',
  executing: '持续执行',
  disconnected: '进程失联',
  roundtrip_complete: '往返已完成',
  reconciled: '对账一致',
  degraded: '存在严重差异',
  warning: '需要核对',
  unknown: '状态未确认',
  backtest: '策略回测实验',
  started_at: '业务起点',
  latest_equity: '账户权益',
  period: '回测区间',
  backtest_start: '回测区间开始时间',
  backtest_end: '回测区间结束时间',
  paper: '模拟交易',
  live: '实盘交易',
  single: '单方案',
  selection_pending: '等待全部方案完成',
  browser_default: '未经评优，仅浏览默认',
  legacy_warning: '旧选择口径，兼容浏览',
  automatic: '历史规则选中',
  manual_required: '需要人工浏览',
  unavailable: '暂无可用结果',
}

export function humanLabel(value: string | null | undefined) {
  return value ? (labels[value] ?? value) : '—'
}
export function formatDate(value: string | null | undefined) {
  return value ? new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium' }).format(new Date(value)) : '—'
}
/** 维护与查询时间用统一的北京时间，保留日内更新和失败的区别。 */
export function formatBeijingTime(value: string | number) {
  return new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'short',
    timeStyle: 'medium',
    timeZone: 'Asia/Shanghai',
  }).format(new Date(value))
}
export function formatNumber(value: number | null | undefined, digits = 2) {
  return value == null || !Number.isFinite(value)
    ? '—'
    : new Intl.NumberFormat('zh-CN', { maximumFractionDigits: digits, minimumFractionDigits: digits }).format(
        value,
      )
}
export function formatPercent(value: number | null | undefined) {
  return value == null || !Number.isFinite(value) ? '—' : `${formatNumber(value)}%`
}
/** 保留小数交易单位，避免将小额成交或手续费显示成零。 */
export function formatTrade(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '—'
  return new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 16 }).format(value)
}
export function formatMoney(value: number | null | undefined, currency: string | null = 'USD') {
  if (currency === 'USDT' && value != null && Number.isFinite(value))
    return `${Math.abs(value) < 0.01 ? formatTrade(value) : formatNumber(value)} USDT`
  return value == null || !Number.isFinite(value)
    ? '—'
    : currency == null
      ? `${formatNumber(value)}（币种未记录）`
      : new Intl.NumberFormat('zh-CN', {
          style: 'currency',
          currency,
          currencyDisplay: 'code',
          maximumFractionDigits: 2,
          minimumFractionDigits: 2,
        }).format(value)
}
export function formatMetric(
  value: number | null | undefined,
  kind: 'percent' | 'number' | 'money' | 'integer',
  currency: string | null = null,
) {
  if (kind === 'percent') return formatPercent(value)
  if (kind === 'money') return formatMoney(value, currency)
  if (kind === 'integer')
    return value == null ? '—' : new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 }).format(value)
  return formatNumber(value)
}
export function formatScalar(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'number') {
    if (Number.isInteger(value)) return formatNumber(value, 0)
    const absolute = Math.abs(value)
    const digits = absolute > 0 && absolute < 0.01 ? 6 : absolute < 1 ? 4 : 2
    return formatNumber(value, digits)
  }
  if (Array.isArray(value)) return value.map(formatScalar).join('、')
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

/** 按字段含义展开比较口径，保留全部配置并明确比例及年化单位。 */
export function formatComparisonTerms(value: unknown, field = ''): string {
  if (value == null) return '—'
  if (typeof value === 'number') {
    if (field === 'commission_rate' || field === 'annual_risk_free_rate')
      return formatPercent(value * 100)
    if (field === 'periods_per_year') return `${formatNumber(value, 0)} 期/年`
    return formatScalar(value)
  }
  if (Array.isArray(value)) return value.map((item) => formatComparisonTerms(item)).join('、')
  if (typeof value === 'object') {
    const names: Record<string, string> = {
      cost: '成本',
      execution: '撮合',
      commission_rate: '佣金率',
      slippage: '滑点',
      contract_size: '合约乘数',
      price_tick: '最小报价变动',
      annual_risk_free_rate: '年化无风险收益率',
      periods_per_year: '年化周期',
      execution_model: '报价模型',
      commission_per_lot: '每手往返佣金',
      slippage_basis: '滑点依据',
      market: '市场',
      currency: '币种',
    }
    return Object.entries(value)
      .map(([key, item]) => `${names[key] ?? humanLabel(key)}：${formatComparisonTerms(item, key)}`)
      .join('；')
  }
  return typeof value === 'boolean' ? formatScalar(value) : humanLabel(String(value))
}
