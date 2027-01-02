import { msg, useLocale } from '@/lib/i18n'
/** 统一实验列表与关联实验的绩效列、统计预览及浏览条件，复用冻结结果查询。 */
import {
  annualBasis,
  displayMetrics,
  formatMetric,
  formatNumber,
  humanLabel,
  metricDefinitions,
  type MetricKey,
} from '@/lib/format'
import { researchMetricSchema, type ExperimentSummary } from '@/lib/schemas'
import { marketMetricClass } from '@/lib/market-colors'

/** 关联因子中的回测采用与实验列表一致的方案、指标字典和单位。 */
export function BacktestMetric({
  experiment,
  metricKey,
}: {
  experiment: ExperimentSummary
  metricKey: MetricKey
}) {
  const metric = metricDefinitions.find((item) => item.key === metricKey)!
  const variant = experiment.representative_variant ?? experiment.browser_variant
  const metrics = displayMetrics(variant?.metrics)
  const value = metrics?.[metricKey]
  const basis = metricKey === 'annual_return' ? annualBasis(metrics) : ''
  return (
    <span
      className={`block text-right font-mono tabular-nums ${marketMetricClass(metricKey, value)}`}
      title={basis || metric.label}
    >
      {metricKey === 'native_sharpe_ratio'
        ? formatNumber(value, 4)
        : formatMetric(value, metric.kind, metrics?.currency ?? null)}
      {basis && (
        <small className="block whitespace-nowrap font-sans text-muted-foreground">
          {msg('review.posthoc')}
          {metrics?.total_days && metrics.total_days < 30
            ? ' · ' +
              (metrics.total_days === 1 ? msg('review.insufficientDays') : msg('review.shortProjection'))
            : ''}
        </small>
      )}
    </span>
  )
}

/** 中性展示历史选择状态与浏览默认，附带冻结合同的兼容警告。 */
export function ExperimentSelection({ experiment }: { experiment: ExperimentSummary }) {
  useLocale()
  const variant = experiment.representative_variant ?? experiment.browser_variant
  if (experiment.variant_count === 1)
    return <span className="text-xs text-muted-foreground">{msg('common.singleConfiguration')}</span>
  return (
    <div className="min-w-36 max-w-60 whitespace-normal text-xs">
      <div>{humanLabel(experiment.selection_status)}</div>
      {variant && (
        <div className="mt-1 text-muted-foreground">
          {variant.variant_key}
          {!experiment.representative_variant && msg('experiment.defaultView')}
        </div>
      )}
      {experiment.compatibility_warnings.map((warning) => (
        <div className="mt-1 text-amber-700 dark:text-amber-400" key={warning}>
          {warning}
        </div>
      ))}
    </div>
  )
}

/** 直接显示后端冻结统计投影，表格不发起逐行查询。 */
export function ResearchStatistics({
  experiment,
  outputKeys,
  view = 'metrics',
}: {
  experiment: ExperimentSummary
  outputKeys?: string[]
  view?: 'metrics' | 'context'
}) {
  useLocale()
  const variant = experiment.representative_variant ?? experiment.browser_variant
  const runId = variant?.result_run_id
  if (!runId) return <span className="text-muted-foreground">{msg('experiment.noSuccessfulResults')}</span>
  if (experiment.research_preview_error)
    return (
      <span role="alert" className="text-destructive">
        {experiment.research_preview_error}
      </span>
    )
  const parsed = researchMetricSchema.array().safeParse(experiment.research_preview)
  if (!parsed.success)
    return (
      <span role="alert" className="text-destructive">
        {msg('experiment.invalidStatisticsFormat')}
      </span>
    )
  const metrics = outputKeys
    ? parsed.data.filter((item) => outputKeys.includes(item.output_key))
    : parsed.data
  if (!metrics.length)
    return (
      <span className="text-muted-foreground">{msg('experiment.seeExperimentDetailsForStatistics')}</span>
    )
  const first = metrics[0]
  if (view === 'context')
    return (
      <div className="min-w-40 max-w-56 whitespace-normal text-xs text-muted-foreground">
        <div>
          {first.output_key} · {humanLabel(first.stage)}
        </div>
        <div>
          {first.label_key ?? msg('experiment.noPredictionLabel')} · {humanLabel(first.segment)}
        </div>
        <div>
          {humanLabel(first.method)}
          {experiment.variant_count > 1 && ` · ${variant?.variant_key}`}
        </div>
        {experiment.variant_count > 1 && !experiment.representative_variant && (
          <div>{msg('experiment.defaultViewUnranked')}</div>
        )}
        {outputKeys &&
          experiment.selection &&
          !outputKeys.includes(String(experiment.selection.output_key)) && (
            <div>{msg('experiment.currentFactorFilters')}</div>
          )}
      </div>
    )
  const preferred = [
    'mean_ic',
    'mean_rank_ic',
    'value_coverage',
    'top_minus_bottom_return',
    String(experiment.selection?.metric ?? ''),
  ]
  const displayed = metrics.filter((item) => preferred.includes(item.metric))
  return (
    <div className="min-w-48 max-w-64 space-y-1 whitespace-normal text-xs">
      {(displayed.length ? displayed : metrics.slice(0, 3)).map((item) => (
        <div key={item.metric}>
          <div>
            {humanLabel(item.metric)}：
            <span
              className={`font-mono tabular-nums ${marketMetricClass(item.metric, item.status === 'defined' ? item.value : null)}`}
            >
              {item.status === 'defined'
                ? item.unit === 'ratio' || item.unit === 'decimal_return'
                  ? formatMetric(item.value == null ? null : item.value * 100, 'percent')
                  : formatNumber(item.value, 4)
                : msg('common.undefined')}
            </span>
          </div>
          <div className="text-muted-foreground">
            {formatNumber(item.sample_count, 0)}/{formatNumber(item.sample_total, 0)}{' '}
            {item.sample_unit === 'periods'
              ? msg('common.validPeriods')
              : msg('common.validInstrumentObservations')}
            {item.reason && ` · ${humanLabel(item.reason)}`}
          </div>
        </div>
      ))}
    </div>
  )
}
