import { msg, localeTag } from '@/lib/i18n'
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
  | 'native_sharpe_ratio'
  | 'native_max_ddpercent'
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

/** 仅展示时展开单独的复算值；导出、合同和原始回执保留原值。 */
export function displayMetrics(metrics?: MetricSummary | null) {
  const computed = metrics?.posthoc
  return metrics && computed && metrics.periods_per_year == null ? { ...metrics, ...computed } : metrics
}

export function annualBasis(metrics?: MetricSummary | null) {
  const source = metrics?.posthoc
  if (!source) return ''
  const text = msg('review.posthocBasis', {
    v0: source.periods_per_year,
    v1: formatPercent(source.annual_risk_free_rate * 100),
  })
  if (metrics?.total_days === 1) return text + ' · ' + msg('review.insufficientDays')
  if (metrics?.total_days && metrics.total_days < 30) return text + ' · ' + msg('review.shortProjection')
  return text
}

export const metricDefinitions: Array<{
  key: MetricKey
  short?: string
  label: string
  kind: 'percent' | 'number' | 'money' | 'integer'
  group: 'performance' | 'activity' | 'cost'
}> = [
  {
    key: 'total_net_pnl',
    get label() {
      return msg('terms.netProfitAndLoss')
    },
    kind: 'money',
    group: 'performance',
  },
  {
    key: 'total_return',
    get short() {
      return msg('terms.cumulativeReturn')
    },
    get label() {
      return msg('terms.cumulativeReturn2')
    },
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'annual_return',
    get short() {
      return msg('terms.annualizedReturn')
    },
    get label() {
      return msg('terms.annualizedReturn2')
    },
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'benchmark_total_return_percent',
    get short() {
      return msg('terms.benchmarkCumulativeReturn')
    },
    get label() {
      return msg('terms.benchmarkCumulativeReturn2')
    },
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'excess_total_return_percent',
    get short() {
      return msg('terms.cumulativeExcessReturn')
    },
    get label() {
      return msg('terms.cumulativeExcessReturn2')
    },
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'sharpe_ratio',
    get short() {
      return msg('terms.sharpeRatio')
    },
    get label() {
      return msg('terms.sharpeRatio2')
    },
    kind: 'number',
    group: 'performance',
  },
  {
    key: 'native_sharpe_ratio',
    get label() {
      return msg('review.nativeSharpe')
    },
    kind: 'number',
    group: 'performance',
  },
  {
    key: 'native_max_ddpercent',
    get label() {
      return msg('review.nativeDrawdown')
    },
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'sortino_ratio',
    get short() {
      return msg('terms.sortinoRatio')
    },
    get label() {
      return msg('terms.sortinoRatio2')
    },
    kind: 'number',
    group: 'performance',
  },
  {
    key: 'calmar_ratio',
    get short() {
      return msg('terms.calmarRatio')
    },
    get label() {
      return msg('terms.calmarRatio2')
    },
    kind: 'number',
    group: 'performance',
  },
  {
    key: 'max_ddpercent',
    get label() {
      return msg('terms.maximumDrawdown')
    },
    kind: 'percent',
    group: 'performance',
  },
  {
    key: 'cumulative_turnover_ratio_percent',
    get label() {
      return msg('common.cumulativeTwoWayTurnover')
    },
    kind: 'percent',
    group: 'activity',
  },
  {
    key: 'average_daily_turnover_ratio_percent',
    get label() {
      return msg('common.averageDailyTwoWayTurnover')
    },
    kind: 'percent',
    group: 'activity',
  },
  {
    key: 'annualized_turnover_ratio_percent',
    get label() {
      return msg('common.annualizedTwoWayTurnover')
    },
    kind: 'percent',
    group: 'activity',
  },
  {
    key: 'total_turnover',
    get label() {
      return msg('common.totalTradedValue')
    },
    kind: 'money',
    group: 'activity',
  },
  {
    key: 'daily_turnover',
    get label() {
      return msg('common.averageDailyTradedValue')
    },
    kind: 'money',
    group: 'activity',
  },
  {
    key: 'total_trade_count',
    get label() {
      return msg('common.totalFills')
    },
    kind: 'integer',
    group: 'activity',
  },
  {
    key: 'completed_trade_count',
    get label() {
      return msg('terms.closedTradeCount')
    },
    kind: 'integer',
    group: 'activity',
  },
  {
    key: 'daily_trade_count',
    get label() {
      return msg('common.averageFillsPerDay')
    },
    kind: 'number',
    group: 'activity',
  },
  {
    key: 'total_commission',
    get label() {
      return msg('common.totalFees')
    },
    kind: 'money',
    group: 'cost',
  },
  {
    key: 'daily_commission',
    get label() {
      return msg('common.dailyFees')
    },
    kind: 'money',
    group: 'cost',
  },
  {
    key: 'total_slippage',
    get label() {
      return msg('common.totalSlippageCost')
    },
    kind: 'money',
    group: 'cost',
  },
  {
    key: 'daily_slippage',
    get label() {
      return msg('common.dailySlippageCost')
    },
    kind: 'money',
    group: 'cost',
  },
  {
    key: 'total_transaction_cost',
    get label() {
      return msg('common.totalTransactionCosts')
    },
    kind: 'money',
    group: 'cost',
  },
  {
    key: 'transaction_cost_ratio_percent',
    get label() {
      return msg('common.transactionCostsInitialCapital')
    },
    kind: 'percent',
    group: 'cost',
  },
]

const labelKeys: Record<string, string> = {
  strength: 'common.absoluteRankIc',
  mean_rank_ic: 'common.signedRankIc',
  rank_icir: 'common.rankIcir',
  rank_ic_win_rate: 'common.directionalConsistency',
  top_minus_bottom_return: 'common.topBottomSpread',
  value_coverage: 'terms.validCoverage',
  disabled: 'common.disabled',
  inactive: 'common.inactive',
  initializing: 'common.starting',
  healthy: 'common.healthy',
  cfd: 'common.cfd',
  forex: 'common.fx',
  futures: 'common.futures',
  us_equity: 'common.usEquities',
  global_crypto: 'common.globalCrypto',
  qrs_parity: 'common.qrsEventReplay',
  independent: 'common.independentStrategy',
  factor_evaluation: 'common.factorEvaluation',
  composite: 'common.compositeStrategy',
  others: 'common.other',
  broker: 'terms.broker',
  state: 'common.status',
  trend: 'common.trend',
  reversion: 'common.reversion',
  relative_value: 'common.relativeValue',
  carry: 'common.carry',
  premia: 'common.riskPremium',
  event: 'common.event',
  volatility: 'common.volatility',
  microstructure: 'common.microstructure',
  benchmark: 'common.benchmark',
  other: 'common.other',
  completed: 'common.completed',
  partial: 'common.partiallyCompleted',
  failed: 'common.failed',
  cancelled: 'common.cancelled',
  expired: 'terminal.expired',
  running: 'common.running',
  pending: 'common.pending',
  sending: 'common.sending',
  sent: 'common.delivered',
  health_alert: 'common.healthAlert',
  order: 'common.ordersAndTradingPlans',
  periodic_report: 'common.periodicReport',
  market_watch: 'common.dailyMarketWatch',
  custom: 'common.customAlert',
  registered: 'common.registered',
  passed: 'common.passed',
  needs_review: 'common.needsReview',
  hot: 'common.hot',
  warm: 'common.warm',
  cold: 'common.resultsReleased',
  cooling: 'common.releasing',
  rehydrating: 'common.recalculating',
  rehydrate_failed: 'common.recalculationFailed',
  research: 'terms.factorExperiments',
  raw: 'common.raw',
  processed: 'common.processedValues',
  combined: 'common.compositeScore',
  training: 'common.historicalTrainingPeriod',
  validation: 'common.historicalValidationPeriod',
  final_observation: 'common.historicalFinalObservationPeriod',
  all: 'common.allObservations',
  numeric_quality: 'common.valueQuality',
  cross_sectional: 'terms.crossSectionalPrediction',
  mean_ic: 'common.meanIc',
  correlation: 'common.correlationCoefficient',
  ratio: 'common.ratio',
  defined: 'common.defined',
  undefined: 'common.undefined',
  static_comparison_own: 'common.compositeOwnSample',
  static_comparison_common: 'common.compositeSharedSample',
  std_ic: 'common.sampleStandardDeviationOfIc',
  std_rank_ic: 'common.sampleStandardDeviationOfRankIc',
  direction_consistency_ic: 'common.icDirectionalConsistency',
  direction_consistency_rank_ic: 'common.rankIcDirectionalConsistency',
  decimal_return: 'common.decimalReturn',
  current_constituents: 'common.currentConstituentsSubjectToSurvivorshipBias',
  fixed_scope: 'common.fixedResearchScope',
  valid: 'common.valid',
  warmup: 'common.warmUp',
  input_missing: 'common.missingInput',
  not_yet_available: 'terms.notYetAvailable',
  stale: 'factorValue.staleFactorValue',
  confirmed_no_event: 'terms.confirmedNoEvent',
  no_defined_periods: 'common.noDefinedEvaluationPeriods',
  sample_insufficient: 'terms.insufficientSample',
  no_defined_groups: 'common.noDefinedGroups',
  ties_insufficient: 'common.tiesPreventFormingAllGroups',
  constant_factor: 'common.constantFactorCrossSection',
  constant_label: 'common.constantTargetCrossSection',
  session_close: 'common.assumeSessionCloseRespectingReportedDelays',
  reported_at: 'common.recordedAvailabilityTime',
  ratio_per_million_currency: 'common.priceChangePerMillionCurrencyUnits',
  not_applicable: 'common.undefinedForThisSample',
  DISARMED: 'common.ordersProhibited',
  RECOVERING: 'common.recovering',
  READY: 'common.ready',
  ARMED: 'common.executionAllowed',
  DEGRADED: 'common.ordersHaltedAfterFailure',
  CORRUPT: 'common.corruptLog',
  observed: 'common.monitoringEnded',
  observing: 'common.monitoring',
  executing: 'common.executing',
  disconnected: 'common.processDisconnected',
  roundtrip_complete: 'common.roundTripComplete',
  reconciled: 'common.reconciled',
  degraded: 'common.materialDiscrepancy',
  warning: 'common.reviewRequired',
  unknown: 'common.statusUnconfirmed',
  backtest: 'terms.strategyBacktests',
  started_at: 'common.start',
  latest_equity: 'terms.accountEquity',
  period: 'common.backtestPeriod',
  backtest_start: 'common.backtestStart',
  backtest_end: 'common.backtestEnd',
  paper: 'terms.paperTrading',
  live: 'terms.liveTrading',
  single: 'common.singleConfiguration',
  selection_pending: 'common.waitingForAllConfigurations',
  browser_default: 'common.defaultViewOnlyUnranked',
  legacy_warning: 'common.legacySelectionBrowsingOnly',
  automatic: 'common.selectedByHistoricalRule',
  manual_required: 'common.manualReviewRequired',
  unavailable: 'common.noResultsAvailable',
}

export function factorKind(value: string) {
  if (value === 'state') return msg('terms.stateFactor')
  if (value === 'event') return msg('terms.eventFactor')
  return humanLabel(value)
}

export function humanLabel(value: string | null | undefined) {
  if (!value) return '—'
  if (value === 'mt5') return 'MT5'
  if (value === 'vnpy') return 'VN.py'
  return Object.hasOwn(labelKeys, value) ? msg(labelKeys[value]) : value
}
const numbers = new Map<string, Intl.NumberFormat>()
const clocks = new Map<string, Intl.DateTimeFormat>()

export function numberFormat(options: Intl.NumberFormatOptions) {
  const key = localeTag() + JSON.stringify(options)
  let formatter = numbers.get(key)
  if (!formatter) {
    formatter = new Intl.NumberFormat(localeTag(), options)
    numbers.set(key, formatter)
  }
  return formatter
}

/** 交易日沿用源日历，时刻按业务时区输出，分隔符不随地区变化。 */
export function formatDate(value: string | null | undefined) {
  return value ? value.slice(0, 10) : '—'
}

export function zonedTime(value: string | number, timeZone = 'UTC') {
  let clock = clocks.get(timeZone)
  if (!clock) {
    clock = new Intl.DateTimeFormat('sv-SE', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    })
    clocks.set(timeZone, clock)
  }
  return clock.format(new Date(value))
}

export function formatBeijingTime(value: string | number) {
  return zonedTime(value, 'Asia/Shanghai')
}

export function formatNumber(value: number | null | undefined, digits = 2) {
  return value == null || !Number.isFinite(value)
    ? '—'
    : numberFormat({ maximumFractionDigits: digits, minimumFractionDigits: digits }).format(value)
}
export function formatPercent(value: number | null | undefined) {
  return value == null || !Number.isFinite(value) ? '—' : `${formatNumber(value)}%`
}
/** 保留小数交易单位，避免将小额成交或手续费显示成零。 */
export function formatTrade(value: number | null | undefined) {
  if (value == null || !Number.isFinite(value)) return '—'
  return numberFormat({ minimumFractionDigits: 2, maximumFractionDigits: 16 }).format(value)
}
export function formatMoney(value: number | null | undefined, currency: string | null = 'USD') {
  if (currency === 'USDT' && value != null && Number.isFinite(value))
    return `${Math.abs(value) < 0.01 ? formatTrade(value) : formatNumber(value)} USDT`
  return value == null || !Number.isFinite(value)
    ? '—'
    : currency == null
      ? msg('common.currencyNotRecorded', { v0: formatNumber(value) })
      : numberFormat({
          style: 'currency',
          currency,
          currencyDisplay: 'code',
          maximumFractionDigits: Math.abs(value) < 0.01 ? 16 : 2,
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
    return value == null ? '—' : numberFormat({ maximumFractionDigits: 0 }).format(value)
  return formatNumber(value)
}
export function formatScalar(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'boolean') return value ? msg('common.yes') : msg('common.no')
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
    if (field === 'commission_rate' || field === 'annual_risk_free_rate') return formatPercent(value * 100)
    if (field === 'periods_per_year') return msg('common.periodsYear', { v0: formatNumber(value, 0) })
    return formatScalar(value)
  }
  if (Array.isArray(value)) return value.map((item) => formatComparisonTerms(item)).join('、')
  if (typeof value === 'object') {
    const names: Record<string, string> = {
      cost: msg('common.cost'),
      execution: msg('common.matching'),
      commission_rate: msg('common.commissionRate'),
      slippage: msg('common.slippage'),
      contract_size: msg('common.contractMultiplier'),
      price_tick: msg('common.tickSize'),
      annual_risk_free_rate: msg('common.annualRiskFreeRate'),
      periods_per_year: msg('common.annualizationPeriod'),
      execution_model: msg('common.quoteModel'),
      commission_per_lot: msg('common.roundTripCommissionPerLot'),
      slippage_basis: msg('common.slippageBasis'),
      market: msg('common.market'),
      currency: msg('common.currency'),
    }
    return Object.entries(value)
      .map(([key, item]) => `${names[key] ?? humanLabel(key)}：${formatComparisonTerms(item, key)}`)
      .join('；')
  }
  return typeof value === 'boolean' ? formatScalar(value) : humanLabel(String(value))
}
