import { msg, useLocale } from '@/lib/i18n'
import { predictionOptions } from '@/lib/factor-report'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { Lineage } from '@/components/lineage'
import { experimentBreadcrumbs } from '@/lib/breadcrumbs'
/** 实验详情复用公共绩效工作台，按冻结引擎的账户与仓位事实展示研究结果。 */
import { runtimeConfig } from '@/lib/runtime-config'
import { ViewTabs } from '@/components/view-tabs'
import { lazy, Suspense, useMemo, useState, type ReactNode } from 'react'
import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate, useParams, useSearch } from '@tanstack/react-router'
import { ChevronDown, ChevronUp } from 'lucide-react'
import { LazyAllocationChart as AllocationChart } from '@/components/result-section'
import { PerformanceControls } from '@/components/performance-controls'
import { benchmarkColors, strategyColor } from '@/lib/deployment-schemas'

import { FactorResearchResult } from '@/components/factor-research-result'
import {
  LoadingState,
  CollapsibleSection,
  DescriptionTable,
  DescriptionText,
  EmptyState,
  PageHeader,
  QueryError,
  RecordTable,
  StatusBadge,
} from '@/components/domain'
import { seriesBounds } from '@/lib/chart-window'
import { SYNC_LEFT_PRICE_SCALE_WIDTH } from '@/lib/chart-sync'
import { type HeadlineMetric } from '@/components/strategy-performance'
import { Button } from '@/components/ui/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api, experimentResults, experimentQuery, selectedVariant, factorScope } from '@/lib/api'
import type { ActivitySource } from '@/lib/activity'
import type { MarketReviewSource } from '@/lib/market-review'
import {
  displayMetrics,
  formatDate,
  formatMetric,
  formatNumber,
  formatPercent,
  humanLabel,
} from '@/lib/format'
import type { BenchmarkOverlay, ExecutionSummary, ParameterVariant, ExperimentDetail } from '@/lib/schemas'

const StrategyPerformance = lazy(() =>
  import('@/components/strategy-performance').then((m) => ({ default: m.StrategyPerformance })),
)
const BacktestDiagnostics = lazy(() =>
  import('@/components/backtest-diagnostics').then((m) => ({ default: m.BacktestDiagnostics })),
)

function ResultOverview({
  variant,
  engine,
  experimentId,
}: {
  experimentId: string
  variant: ParameterVariant
  engine: ExperimentDetail['engine']
}) {
  useLocale()
  const results = experimentResults(experimentId, variant.variant_key)
  const runId = variant.result_run_id
  const activity = useMemo<ActivitySource>(
    () => ({
      key: `experiment:${experimentId}:${variant.variant_key}:${runId}`,
      read: (filters, signal) =>
        experimentResults(experimentId, variant.variant_key).activity(filters, signal),
    }),
    [experimentId, variant.variant_key, runId],
  )
  const marketReview = useMemo<MarketReviewSource>(
    () => ({
      key: `market:${experimentId}:${variant.variant_key}:${runId}`,
      ...experimentResults(experimentId, variant.variant_key).marketReview,
    }),
    [experimentId, variant.variant_key, runId],
  )
  const [activeBenchmarks, setActiveBenchmarks] = useState<string[]>([])
  const [loadBenchmarks, setLoadBenchmarks] = useState(false)
  const [showGross, setShowGross] = useState(false)
  const metrics = displayMetrics(variant.metrics)
  const historyVersion = variant.metrics?.periods_per_year ?? 0
  const externalCosts = engine.capabilities.cost_attribution === 'known_only'
  const account = useQuery({
    queryKey: ['run-diagnostics', runId, 'account', historyVersion],
    queryFn: ({ signal }) => results.account(signal),
    enabled: Boolean(runId),
    staleTime: Number.POSITIVE_INFINITY,
  })
  const benchmarks = useQuery({
    queryKey: ['benchmarks', runId, historyVersion],
    queryFn: ({ signal }) => results.benchmarks(signal),
    enabled: Boolean(runId) && loadBenchmarks,
    staleTime: 5 * 60_000,
  })
  // 以目录顺序组织曲线，独立取消和重试。时间轴校验留在查询边界，坏数据不进图表。
  const chosen = (benchmarks.data ?? []).filter(
    (item) => activeBenchmarks.includes(item.benchmark_id) && item.available,
  )
  const seriesQueries = useQueries({
    queries: chosen.map(({ benchmark_id: id, revision }) => ({
      queryKey: ['benchmark-series', runId, historyVersion, id, revision],
      queryFn: async ({ signal }: { signal: AbortSignal }) => {
        const rows = await results.benchmarks(signal, id)
        const item = rows[0]
        if (rows.length !== 1 || item.benchmark_id !== id) throw new Error(msg('review.failedToLoadQuotes'))
        if (item.revision !== revision) throw new Error(msg('review.quoteRevisionChangedRefreshThePage'))
        if (!item.available) throw new Error(item.unavailable_reason ?? msg('review.quotesUnavailable'))
        if (!seriesBounds(item.points.map((point) => point.date)))
          throw new Error(msg('review.quotesUnavailable'))
        return item
      },
      staleTime: 5 * 60_000,
      retry: false,
    })),
  })
  const selectedBenchmarks = seriesQueries.flatMap((query) => (query.data ? [query.data] : []))
  const seriesStatus = new Map(chosen.map((item, index) => [item.benchmark_id, seriesQueries[index]]))
  if (!runId) return <EmptyState>{msg('experiment.noSuccessfulResultsForTheseParameters')}</EmptyState>
  const curves = account.data?.points ?? []
  const realized = account.data?.realized_balance ?? []
  const mt5Fees =
    engine.engine_id === 'mt5' &&
    variant.metrics?.total_commission != null &&
    variant.metrics.total_fees != null
      ? variant.metrics.total_commission + variant.metrics.total_fees
      : null
  const sampledAccount = account.data?.curve_basis === 'daily_equity'
  const realizedOnly = account.data?.curve_basis === 'realized_balance'
  const nativeMetrics: Array<[string, ReactNode]> = engine.extra_metrics
    .filter((item) => (variant.metrics as Record<string, unknown> | null)?.[item.key] != null)
    .map((item) => [
      item.label,
      item.kind === 'percent'
        ? formatPercent(Number((variant.metrics as unknown as Record<string, number>)[item.key]))
        : formatNumber(Number((variant.metrics as unknown as Record<string, number>)[item.key])),
    ])
  const observedPositions = account.data?.observed_allocations ?? []
  const cumulativeReturn = realizedOnly
    ? realized.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.return_pct,
      }))
    : curves.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.net_index - 100,
      }))
  const toggleBenchmark = (item: BenchmarkOverlay) => {
    if (!item.available) return
    setActiveBenchmarks((current) =>
      current.includes(item.benchmark_id)
        ? current.filter((id) => id !== item.benchmark_id)
        : [...current, item.benchmark_id],
    )
  }
  const returnSeries = [
    { id: 'strategy', name: msg('terms.strategy'), color: strategyColor, data: cumulativeReturn },
    ...(showGross
      ? [
          {
            id: 'strategy-gross',
            name: msg('experiment.strategyBeforeCosts'),
            color: '#0f9f75',
            dashed: true,
            data: curves.map((point) => ({
              date: sampledAccount ? point.date.slice(0, 10) : point.date,
              value: point.gross_index == null ? null : point.gross_index - 100,
            })),
          },
        ]
      : []),
    ...selectedBenchmarks.map((item) => ({
      id: item.benchmark_id,
      name: `${item.name}（${item.upstream_symbol}）`,
      color: benchmarkColors[item.benchmark_id] ?? '#71717a',
      data: item.points.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.cumulative_return_percent,
      })),
    })),
  ]
  const drawdownSeries = [
    {
      id: 'strategy',
      name: msg('terms.strategy'),
      color: strategyColor,
      data: realizedOnly
        ? realized.map((point) => ({
            date: sampledAccount ? point.date.slice(0, 10) : point.date,
            value: point.drawdown_pct,
          }))
        : curves.map((point) => ({
            date: sampledAccount ? point.date.slice(0, 10) : point.date,
            value: point.net_drawdown_percent,
          })),
    },
    ...(showGross
      ? [
          {
            id: 'strategy-gross',
            name: msg('experiment.strategyBeforeCosts'),
            color: '#0f9f75',
            dashed: true,
            data: curves.map((point) => ({
              date: sampledAccount ? point.date.slice(0, 10) : point.date,
              value: point.gross_drawdown_percent,
            })),
          },
        ]
      : []),
    ...selectedBenchmarks.map((item) => ({
      id: item.benchmark_id,
      name: `${item.name}（${item.upstream_symbol}）`,
      color: benchmarkColors[item.benchmark_id] ?? '#71717a',
      data: item.points.map((point) => ({
        date: sampledAccount ? point.date.slice(0, 10) : point.date,
        value: point.drawdown_percent,
      })),
    })),
  ]

  const externalHeadlines: HeadlineMetric[] | undefined = externalCosts
    ? [
        {
          key: 'total_return',
          label: msg('terms.cumulativeReturn'),
          value: formatMetric(variant.metrics?.total_return, 'percent', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.total_return != null
              ? variant.metrics.total_return > 0
                ? 'positive'
                : variant.metrics.total_return < 0
                  ? 'negative'
                  : 'neutral'
              : 'neutral',
        },
        {
          key: 'annual_return',
          label: msg('terms.annualizedReturn') + (metrics?.posthoc ? ' · ' + msg('review.posthoc') : ''),
          value: formatPercent(metrics?.annual_return),
          tone:
            metrics?.annual_return != null
              ? metrics.annual_return > 0
                ? 'positive'
                : metrics.annual_return < 0
                  ? 'negative'
                  : 'neutral'
              : 'neutral',
        },
        {
          key: 'total_net_pnl',
          label: msg('terms.netProfitAndLoss'),
          value: formatMetric(variant.metrics?.total_net_pnl, 'money', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.total_net_pnl != null
              ? variant.metrics.total_net_pnl > 0
                ? 'positive'
                : variant.metrics.total_net_pnl < 0
                  ? 'negative'
                  : 'neutral'
              : 'neutral',
        },
        {
          key: 'max_ddpercent',
          label: sampledAccount ? msg('experiment.endOfDayMaxDrawdown') : msg('terms.maximumDrawdown'),
          value: formatMetric(variant.metrics?.max_ddpercent, 'percent', variant.metrics?.currency ?? null),
          tone:
            variant.metrics?.max_ddpercent != null && variant.metrics.max_ddpercent < 0
              ? 'negative'
              : 'neutral',
        },
        {
          key: variant.metrics?.total_trade_count != null ? 'total_trade_count' : 'completed_trade_count',
          label:
            variant.metrics?.total_trade_count != null
              ? msg('common.totalFills')
              : msg('experiment.closedTradeCount'),
          value: formatMetric(
            variant.metrics?.total_trade_count ?? variant.metrics?.completed_trade_count,
            'integer',
            variant.metrics?.currency ?? null,
          ),
        },
        {
          key: 'total_transaction_cost',
          label:
            mt5Fees != null
              ? msg('review.chargedFees')
              : sampledAccount
                ? msg('experiment.knownTransactionCosts')
                : msg('common.totalTransactionCosts'),
          value: formatMetric(
            mt5Fees ?? variant.metrics?.total_transaction_cost,
            'money',
            variant.metrics?.currency ?? null,
          ),
        },
      ]
    : undefined

  const days = metrics?.total_days ?? account.data?.summary.trading_days
  const ending = metrics?.end_balance ?? account.data?.summary.ending_balance
  const shortSample = typeof days === 'number' && days > 0 && days < 30
  const shortHeadlines: HeadlineMetric[] | undefined =
    shortSample && metrics
      ? [
          {
            key: 'total_return',
            label: msg('terms.cumulativeReturn'),
            value: formatPercent(metrics.total_return),
          },
          {
            label: msg('experiment.ending'),
            value: formatMetric(
              typeof ending === 'number' ? ending : null,
              'money',
              metrics.currency ?? null,
            ),
          },
          {
            key: 'max_ddpercent',
            label: sampledAccount ? msg('experiment.endOfDayMaxDrawdown') : msg('terms.maximumDrawdown'),
            value: formatPercent(metrics.max_ddpercent),
          },
          {
            label: msg('experiment.breakEven'),
            value:
              metrics.total_net_pnl == null
                ? '—'
                : metrics.total_net_pnl >= 0
                  ? msg('common.yes')
                  : msg('common.no'),
          },
          {
            key: metrics.total_trade_count != null ? 'total_trade_count' : 'completed_trade_count',
            label:
              metrics.total_trade_count != null
                ? msg('common.totalFills')
                : msg('experiment.closedTradeCount'),
            value: formatNumber(metrics.total_trade_count ?? metrics.completed_trade_count, 0),
          },
          {
            key: 'total_transaction_cost',
            label:
              mt5Fees != null
                ? msg('review.chargedFees')
                : externalCosts
                  ? msg('experiment.knownTransactionCosts')
                  : msg('common.totalTransactionCosts'),
            value: formatMetric(mt5Fees ?? metrics.total_transaction_cost, 'money', metrics.currency ?? null),
          },
        ]
      : undefined
  const curvesLoading = account.isPending && !account.data
  const hasObservedAllocations = account.data?.observed_allocations !== undefined
  return (
    <div className="space-y-6">
      <StrategyPerformance
        identity={experimentId + ' · ' + runId}
        key={runId}
        activity={runtimeConfig().allow_review ? activity : undefined}
        marketReview={runtimeConfig().allow_review ? marketReview : undefined}
        syncLeftPriceScaleWidth={
          hasObservedAllocations && account.data?.position_series.length === 1
            ? SYNC_LEFT_PRICE_SCALE_WIDTH
            : 0
        }
        metrics={metrics}
        headlineMetrics={shortHeadlines ?? externalHeadlines}
        availableOnlyMetrics={externalCosts}
        metricLabelOverrides={{
          ...(sampledAccount && {
            total_transaction_cost: msg('experiment.knownTransactionCosts'),
            max_ddpercent: msg('experiment.endOfDayMaxDrawdown'),
          }),
          ...(shortSample && { annual_return: msg('experiment.shortAnnual') }),
          ...(metrics?.posthoc && {
            annual_return: msg('terms.annualizedReturn') + ' · ' + msg('review.posthoc'),
            sharpe_ratio: msg('terms.sharpeRatio') + ' · ' + msg('review.posthoc'),
            sortino_ratio: msg('terms.sortinoRatio') + ' · ' + msg('review.posthoc'),
            calmar_ratio: msg('terms.calmarRatio') + ' · ' + msg('review.posthoc'),
          }),
        }}
        extraReturnRows={nativeMetrics.length > 0 ? nativeMetrics : undefined}
        returns={returnSeries}
        drawdowns={drawdownSeries}
        returnsLoading={curvesLoading}
        drawdownsLoading={curvesLoading}
        returnsError={account.error as Error | null}
        drawdownsError={account.error as Error | null}
        returnLabel={
          sampledAccount
            ? msg('experiment.cumulativeEndOfDayEquityReturn')
            : realizedOnly
              ? msg('experiment.cumulativeRealizedBalanceReturn')
              : undefined
        }
        drawdownLabel={
          sampledAccount
            ? msg('experiment.endOfDayEquityDrawdown')
            : realizedOnly
              ? msg('experiment.realizedBalanceDrawdown')
              : msg('common.underwaterDrawdown')
        }
        notes={
          account.data?.curve_basis === 'realized_balance' ? (
            <p>{msg('experiment.reconciledClosingEquityAndPositionsAreMissing')}</p>
          ) : undefined
        }
        controls={
          !realizedOnly && (
            <PerformanceControls
              grossUnavailableReason={
                account.data?.cost_breakdown_unavailable_reason ??
                (engine.capabilities.has_daily_cost_breakdown === false
                  ? msg('experiment.dailyFeeBreakdownIsIncomplete')
                  : undefined)
              }
              showGross={showGross}
              toggleGross={() => setShowGross((value) => !value)}
              seriesStatus={seriesStatus}
              catalogError={benchmarks.error}
              retryCatalog={() => void benchmarks.refetch()}
              load={() => setLoadBenchmarks(true)}
              loading={benchmarks.isLoading}
              benchmarks={benchmarks.data ?? []}
              active={activeBenchmarks}
              toggle={toggleBenchmark}
            />
          )
        }
        allocation={{
          title: hasObservedAllocations
            ? msg('experiment.positionsAndContractExposure')
            : msg('common.stackedPositions'),
          dates: hasObservedAllocations
            ? [
                ...observedPositions.map((point) => point.date),
                ...(account.data?.position_series.flatMap((series) =>
                  series.points.map((point) => point.date),
                ) ?? []),
              ]
            : curves.map((point) => point.date.slice(0, 10)),
          loading: curvesLoading,
          error: account.error,

          emptyMessage: msg('experiment.noPositionArtifactForThisHistoricalResult'),
          render: hasObservedAllocations
            ? (sync) => (
                <AllocationChart
                  embedded
                  fillHeight
                  snapshots={observedPositions}
                  positionSeries={account.data!.position_series}
                  window={sync.window}
                  resolution={sync.resolution}
                  scope="notional"
                  rightPriceScaleWidth={sync.rightPriceScaleWidth}
                  syncLeftPriceScaleWidth={sync.syncLeftPriceScaleWidth}
                  onLeftPriceScaleWidthChange={sync.onLeftPriceScaleWidthChange}
                  syncTimeline={sync.syncTimeline}
                  visibleTimeRange={sync.visibleTimeRange}
                  onVisibleTimeRangeChange={sync.onVisibleTimeRangeChange}
                  fitTrigger={sync.fitTrigger}
                  hoveredDate={sync.hoveredDate}
                  onHoverDate={sync.onHoverDate}
                  onPointSelect={sync.onDateSelect}
                  onInstrumentSelect={sync.onInstrumentSelect}
                  toolbarHost={sync.toolbarHost}
                  sidebarHost={sync.sidebarHost}
                />
              )
            : undefined,
        }}
      />
      {account.data && (
        <BacktestDiagnostics
          serverClock={engine.engine_id === 'mt5'}
          runId={runId}
          experimentId={experimentId}
          variant={variant.variant_key}
          account={account.data}
          currency={variant.metrics?.currency}
          historyVersion={historyVersion}
        />
      )}
    </div>
  )
}

export function ExperimentDetailPage() {
  useLocale()
  const { experimentId } = useParams({ from: '/experiments/$experimentId' })
  const [showHypothesis, setShowHypothesis] = useState(false)
  const [showContract, setShowContract] = useState(false)
  const query = useQuery({
    ...experimentQuery(experimentId),
    refetchInterval: (current) =>
      current.state.data?.variants.some((variant) =>
        variant.executions.some((execution) => execution.artifact_state === 'rehydrating'),
      )
        ? 1500
        : 30_000,
  })
  const experiment = query.isError ? undefined : query.data
  const search = useSearch({ from: '/experiments/$experimentId' })
  const navigate = useNavigate({ from: '/experiments/$experimentId' })
  const selected = experiment ? selectedVariant(experiment, search) : undefined
  const researchOutputOptions = selected?.research_output_keys ?? []
  const selectedExecutions = selected?.executions ?? []
  if (experiment && search.run && !selected) {
    const historical = experiment.variants.find((v) => v.executions.some((e) => e.run_id === search.run))
    const execution = historical?.executions.find((e) => e.run_id === search.run)
    if (historical && execution && (!search.variant || search.variant === historical.variant_key)) {
      return (
        <div className="space-y-4">
          <h1>{msg('experiment.historicalRun', { v0: experiment.name })}</h1>
          <Lineage kind="run" identity={execution.run_id} />
          <ExecutionAudit
            execution={execution}
            experimentId={experimentId}
            variant={historical.variant_key}
          />
        </div>
      )
    }
  }
  if (experiment && search.run && (!selected || (search.variant && search.variant !== selected.variant_key)))
    return <QueryError error={new Error(msg('experiment.selectedRunDoesNotMatchThisExperiment'))} />
  if (experiment && search.variant && !selected)
    return <QueryError error={new Error(msg('experiment.invalidParameterSet', { v0: search.variant }))} />
  if (
    experiment &&
    search.output &&
    researchOutputOptions.length > 0 &&
    !researchOutputOptions.includes(search.output)
  )
    return <QueryError error={new Error(msg('experiment.invalidOutput', { v0: search.output }))} />

  const isBacktest = experiment?.mode === 'backtest'
  const predictionLabels =
    experiment && !isBacktest
      ? predictionOptions(experiment.research_targets)
          .map((o) => o.label)
          .join(' / ')
      : ''
  const factorLinks = experiment?.factors.map((factor) => (
    <Link
      key={factor.factor_id}
      className="font-medium hover:underline"
      to="/factors/$factorId"
      params={{ factorId: factor.factor_id }}
    >
      {factor.name}
    </Link>
  ))
  const params = selected?.parameters
  const basis = experiment?.portfolio?.sizing_basis
  const rule =
    experiment?.strategy_id === 'dual_moving_average' && params
      ? [
          params.rebalance_mode === 'signal_change'
            ? msg('experiment.signalChange')
            : msg('experiment.interval', { n: String(params.rebalance_interval ?? '—') }),
          msg('experiment.limitRule', {
            basis:
              basis === 'initial_capital'
                ? msg('experiment.initial')
                : basis === 'current_equity'
                  ? msg('experiment.current')
                  : '—',
            offset: String(params.price_add ?? '—'),
          }),
        ].join(' · ')
      : null
  const contractRows: Array<[string, ReactNode]> = experiment
    ? [
        ...(experiment.description
          ? [
              [
                msg('experiment.researchRationale'),
                <DescriptionText
                  key={`${experiment.experiment_id}:${experiment.description}`}
                  text={experiment.description}
                />,
              ] as [string, ReactNode],
            ]
          : []),
        [
          msg('experiment.researchScope'),
          msg('experiment.toEndExclusiveInstruments', {
            v0: experiment.start,
            v1: experiment.end_exclusive,
            v2: experiment.symbol_count,
          }),
        ],
        [
          msg('terms.dataRevision'),
          <span>
            {experiment.source_id} / {experiment.dataset_id} /{' '}
            <code>{experiment.dataset_revision ?? msg('experiment.missing')}</code>
          </span>,
        ],
        [
          msg('common.universeVersion'),
          experiment.universe_revision ? <code>{experiment.universe_revision}</code> : '—',
        ],
        [
          msg('experiment.parameterSet'),
          [
            msg('experiment.completed', {
              v0: experiment.completed_variant_count,
              v1: experiment.variant_count,
            }),
            experiment.variant_count > 1 ? msg('experiment.historicalResultsForBrowsingOnly') : '',
          ].join(''),
        ],
        ...(experiment.plugin_snapshot
          ? ([
              [msg('experiment.frozenPluginVersion'), <code>{experiment.plugin_snapshot.slice(0, 12)}</code>],
            ] as [string, React.ReactNode][])
          : []),
        [msg('experiment.codeVersion'), <code>{experiment.code_revision}</code>],
        [msg('experiment.runMode'), humanLabel(experiment.mode)],
        ...(experiment.strategy_id === 'binance_spot_rank' && selected
          ? [
              [
                msg('experiment.decisionInterval'),
                selected.parameters.frequency === '4h'
                  ? msg('common.4hFrom1HBars')
                  : String(selected.parameters.frequency),
              ] as [string, string],
            ]
          : []),
        ...experiment.engine.configuration.map(
          (item) => [item.label, String(item.value)] as [string, string],
        ),
        ...(isBacktest
          ? ([
              [
                msg('common.annualRiskFreeRate'),
                experiment.performance
                  ? formatPercent(experiment.performance.annual_risk_free_rate * 100)
                  : '—',
              ],
              [
                msg('common.annualizationPeriod'),
                experiment.performance
                  ? msg('experiment.observationsPerYear', { v0: experiment.performance.periods_per_year })
                  : '—',
              ],
            ] as Array<[string, string]>)
          : ([
              [
                msg('experiment.declaredObjective'),
                predictionLabels || msg('experiment.noLabelOrLegacyEvaluationContract'),
              ],
              [
                msg('experiment.sampleSplitEndExclusive'),
                experiment.evaluation
                  ? [
                      msg('experiment.trainingTo', {
                        v0: experiment.start,
                        v1: String(experiment.evaluation.training_end_exclusive),
                      }),
                      msg('experiment.validation') +
                        [
                          experiment.evaluation.training_end_exclusive,
                          experiment.evaluation.validation_end_exclusive,
                        ].join(msg('common.to')),
                      msg('experiment.finalReviewTo', {
                        v0: String(experiment.evaluation.validation_end_exclusive),
                        v1: experiment.end_exclusive,
                      }),
                    ].join('；')
                  : msg('experiment.fullResearchPeriod'),
              ],
              ...(experiment.variant_count > 1
                ? [
                    [
                      msg('experiment.historicalSelectionRule'),
                      experiment.selection
                        ? [
                            humanLabel(String(experiment.selection.metric)),
                            String(experiment.selection.stage ?? msg('experiment.legacyPath')),
                            String(experiment.selection.label_key ?? msg('experiment.legacyLabel')),
                            msg('experiment.historicalDateRange'),
                            msg('experiment.atLeastValidPeriods', {
                              v0: String(experiment.selection.min_samples),
                            }),
                          ].join(' / ')
                        : msg('common.defaultViewOnlyUnranked'),
                    ],
                  ]
                : []),
            ] as Array<[string, string]>)),
      ]
    : []

  const audit = selected && (
    <CollapsibleSection title={msg('experiment.runAudit')}>
      {selectedExecutions.length ? (
        selectedExecutions.map((execution) => (
          <ExecutionAudit
            key={execution.run_id}
            execution={execution}
            experimentId={experimentId}
            variant={selected.variant_key}
          />
        ))
      ) : (
        <EmptyState>{msg('experiment.noRunsForThisConfiguration')}</EmptyState>
      )}
    </CollapsibleSection>
  )
  return (
    <>
      <PageHeader
        title={experiment?.name ?? msg('experiment.experimentResultDetails')}
        breadcrumbs={
          experiment
            ? experimentBreadcrumbs(experiment)
            : [
                { label: msg('terms.strategyBacktests'), href: '/experiments?mode=backtest' },
                { label: query.isError ? msg('experiment.experimentDetails') : msg('experiment.loading') },
              ]
        }
        actions={experiment && <StatusBadge status={experiment.status} />}
      />
      {experiment && (
        <>
          {
            <div className="space-y-2" data-testid="experiment-identity-strip">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-sm">
                  {experiment.strategy_id && experiment.strategy_detail_available ? (
                    <Link
                      className="font-medium hover:underline"
                      to="/strategies/$strategyId"
                      params={{ strategyId: experiment.strategy_id }}
                    >
                      {experiment.strategy_name}
                    </Link>
                  ) : experiment.strategy_id ? (
                    <Link className="font-medium hover:underline" to="/strategies">
                      {msg('terms.strategyLibrary')}
                    </Link>
                  ) : experiment.factors.length ? (
                    experiment.factors.length > 3 ? (
                      <Popover>
                        <PopoverTrigger
                          className="font-medium hover:underline"
                          title={experiment.factors.map((factor) => factor.name).join('、')}
                        >
                          {msg('experiment.factors', { v0: experiment.factors.length })}
                        </PopoverTrigger>
                        <PopoverContent align="start" className="grid max-h-80 gap-2 overflow-auto text-sm">
                          {factorLinks}
                        </PopoverContent>
                      </Popover>
                    ) : (
                      factorLinks
                    )
                  ) : (
                    <Link className="font-medium hover:underline" to="/factors">
                      {msg('terms.factorLibrary')}
                    </Link>
                  )}
                  <span className="text-muted-foreground">·</span>
                  <span className="font-mono text-xs text-muted-foreground">
                    {msg('experiment.toEndExclusive', { v0: experiment.start, v1: experiment.end_exclusive })}
                  </span>
                  <span className="text-muted-foreground">·</span>
                  <span className="text-xs text-muted-foreground">
                    {msg('common.instruments2', { count: experiment.symbol_count })}
                  </span>
                  <span className="text-muted-foreground">·</span>
                  <span className="text-xs text-muted-foreground">
                    {isBacktest ? experiment.engine.name : predictionLabels}
                    {experiment.strategy_id === 'binance_spot_rank' &&
                      selected?.parameters.frequency === '4h' &&
                      msg('experiment.4hFrom1HBars')}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {rule && <span className="text-xs text-muted-foreground">{rule}</span>}
                  {selected?.result_run_id && <Lineage kind="run" identity={selected.result_run_id} />}
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    aria-expanded={showContract}
                    className="h-7 gap-1 px-2.5 text-xs"
                    onClick={() => setShowContract((open) => !open)}
                  >
                    {showContract ? <ChevronUp className="size-3.5" /> : <ChevronDown className="size-3.5" />}
                    {isBacktest
                      ? showContract
                        ? msg('experiment.hideContractAndRationale')
                        : msg('experiment.contractAndRationale')
                      : showContract
                        ? msg('experiment.hideExperimentSettingsAndSamplePeriod')
                        : msg('experiment.experimentSettingsAndSamplePeriod')}
                  </Button>
                </div>
              </div>
              {isBacktest && showContract && experiment.hypothesis && (
                <button
                  type="button"
                  className={
                    'text-left text-sm leading-5 text-muted-foreground ' +
                    (showHypothesis ? 'block' : 'line-clamp-2')
                  }
                  aria-expanded={showHypothesis}
                  onClick={() => setShowHypothesis((value) => !value)}
                >
                  {experiment.hypothesis}
                </button>
              )}
              {!isBacktest && showContract && (
                <div
                  className="flex flex-wrap gap-x-5 gap-y-1 font-mono text-xs text-muted-foreground"
                  data-testid="research-splits"
                >
                  {experiment.evaluation ? (
                    <>
                      <span>
                        {msg('experiment.training', {
                          v0: experiment.start,
                          v1: String(experiment.evaluation.training_end_exclusive),
                        })}
                      </span>
                      <span>
                        {msg('experiment.validation2', {
                          v0: String(experiment.evaluation.training_end_exclusive),
                          v1: String(experiment.evaluation.validation_end_exclusive),
                        })}
                      </span>
                      <span>
                        {msg('experiment.finalReview', {
                          v0: String(experiment.evaluation.validation_end_exclusive),
                          v1: experiment.end_exclusive,
                        })}
                      </span>
                    </>
                  ) : (
                    <span>
                      {msg('experiment.fullPeriod', { v0: experiment.start, v1: experiment.end_exclusive })}
                    </span>
                  )}
                </div>
              )}
              {showContract && <DescriptionTable columns={2} rows={contractRows} />}
            </div>
          }
          {experiment.compatibility_warnings.map((warning) => (
            <p className="text-sm text-amber-700 dark:text-amber-400" key={warning}>
              {warning}
            </p>
          ))}
          {experiment.variant_count > 1 && selected?.selection_reason && (
            <p className="text-sm text-muted-foreground">
              {msg('experiment.historicalBrowsingNote', { v0: selected.selection_reason })}
            </p>
          )}
          {isBacktest ? (
            <div className="space-y-4">
              {experiment.variants.length > 1 && (
                <ViewTabs
                  value={selected?.variant_key ?? ''}
                  onChange={(variant) => {
                    void navigate({ search: { variant } })
                  }}
                  options={experiment.variants.map((variant) => ({
                    value: variant.variant_key,
                    label: variant.variant_key,
                  }))}
                />
              )}
              {selected ? (
                <Suspense fallback={<LoadingState>{msg('review.loading')}</LoadingState>}>
                  <ResultOverview
                    key={selected.result_run_id}
                    variant={selected}
                    engine={experiment.engine}
                    experimentId={experimentId}
                  />
                </Suspense>
              ) : (
                <EmptyState>{msg('experiment.noSuccessfulResults2')}</EmptyState>
              )}
            </div>
          ) : (
            <>
              {selected ? (
                selected.result_run_id ? (
                  <FactorResearchResult
                    scope={factorScope(experimentId, selected)}
                    audit={audit}
                    runId={selected.result_run_id}
                    experimentId={experimentId}
                    variant={selected.variant_key}
                    variants={experiment.variants.map((item) => item.variant_key)}
                    outputKey={search.output}
                    selectedStage={search.stage}
                    selectedLabel={search.label}
                    selectedSegment={search.segment}
                    selectedDate={search.date}
                    selectedAsset={search.asset}
                    onDateChange={(date) => {
                      void navigate({ search: { ...search, date } })
                    }}
                    onAssetChange={(asset) => {
                      void navigate({ search: { ...search, asset } })
                    }}
                    onVariantChange={(variant) => {
                      void navigate({ search: { variant } })
                    }}
                    onSelectionChange={(selection) => {
                      void navigate({
                        resetScroll: false,
                        search: {
                          ...search,
                          output: selection.output_key,
                          stage: selection.stage as 'raw' | 'processed' | 'combined',
                          label: selection.label_key ?? undefined,
                          segment: selection.segment as
                            | 'all'
                            | 'training'
                            | 'validation'
                            | 'final_observation',
                          view: undefined,
                          date: undefined,
                          asset: undefined,
                        },
                      })
                    }}
                  />
                ) : (
                  <EmptyState>{msg('experiment.noSuccessfulStatisticsForThisConfigurationCheck')}</EmptyState>
                )
              ) : (
                <EmptyState>{msg('experiment.noSuccessfulResults2')}</EmptyState>
              )}
            </>
          )}
          {selected && isBacktest && (
            <CollapsibleSection
              title={msg('experiment.frozenStrategyParameters', {
                v0: Object.keys(selected.parameters).length,
              })}
            >
              {rule && <p className="mb-2 text-sm">{rule}</p>}
              <RecordTable value={selected.parameters} />
            </CollapsibleSection>
          )}
          {(isBacktest || !selected?.result_run_id) && audit}
        </>
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}

function RunRestoreButton({
  state,
  experimentId,
  variant,
}: {
  runId: string
  state: string
  experimentId: string
  variant: string
}) {
  useLocale()
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: () => experimentResults(experimentId, variant).rehydrate(),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ['experiment', experimentId] })
    },
  })
  const running = state === 'rehydrating' || mutation.isPending
  if (runtimeConfig().access_mode === 'public_readonly') return null
  return (
    <div>
      <Button type="button" size="sm" variant="outline" disabled={running} onClick={() => mutation.mutate()}>
        {running ? msg('experiment.recalculating') : msg('experiment.recalculate')}
      </Button>
      {mutation.error && (
        <div className="mt-1 max-w-72 text-xs text-destructive">{mutation.error.message}</div>
      )}
    </div>
  )
}

/** 按需载入当前执行的日志、完整配置、工件与冷态恢复入口。 */
function ExecutionAudit({
  execution,
  experimentId,
  variant,
}: {
  execution: ExecutionSummary
  experimentId: string
  variant: string
}) {
  useLocale()
  const [open, setOpen] = useState(false)
  const runId = execution.run_id
  const run = useQuery({
    queryKey: ['run', runId],
    queryFn: ({ signal }) => api.run(runId, signal),
    enabled: open && runtimeConfig().allow_writes,
    staleTime: 30_000,
  })
  const logs = useQuery({
    queryKey: ['logs', runId],
    queryFn: ({ signal }) => api.logs(runId, signal),
    enabled: open && runtimeConfig().allow_writes,
    staleTime: Number.POSITIVE_INFINITY,
  })
  if (!runtimeConfig().allow_writes) return null
  return (
    <details className="border-b py-3" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="cursor-pointer text-sm">
        {msg('experiment.logsConfigurationAndArtifacts', {
          v0: humanLabel(execution.status),
          v1: ' ',
          v2: formatDate(execution.finished_at ?? execution.created_at),
        })}
      </summary>
      {open && (
        <div className="space-y-6 pt-4">
          <DescriptionTable
            rows={[
              [msg('experiment.runId'), <code>{runId}</code>],
              [msg('experiment.error'), execution.rehydrate_error ?? execution.error ?? '—'],
              [msg('experiment.retryOf'), execution.retry_of ?? '—'],
            ]}
          />
          {execution.artifact_state && (
            <div className="flex items-center gap-3 text-sm">
              <span>{humanLabel(execution.artifact_state)}</span>
              <RunRestoreButton
                runId={runId}
                state={execution.artifact_state}
                experimentId={experimentId}
                variant={variant}
              />
            </div>
          )}
          <div>
            <h3 className="mb-2 text-sm font-medium">{msg('experiment.runLog')}</h3>
            {logs.data ? (
              <>
                <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">
                  {logs.data.text}
                </pre>
                {logs.data.truncated && (
                  <p className="text-xs text-muted-foreground">
                    {msg('experiment.first100000CharactersShown')}
                  </p>
                )}
              </>
            ) : (
              <LoadingState>{msg('experiment.loadingLog')}</LoadingState>
            )}
          </div>
          {run.data && (
            <>
              <div>
                <h3 className="mb-2 text-sm font-medium">{msg('experiment.resolvedConfiguration')}</h3>
                <RecordTable value={run.data.resolved_config} />
              </div>
              <div>
                <h3 className="mb-2 text-sm font-medium">{msg('experiment.resultArtifacts')}</h3>
                {run.data.manifest?.files.length ? (
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>{msg('experiment.file')}</TableHead>
                          <TableHead>{msg('experiment.rows')}</TableHead>
                          <TableHead>{msg('experiment.size')}</TableHead>
                          <TableHead>{msg('experiment.contentDigest')}</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {run.data.manifest.files.map((file) => (
                          <TableRow key={file.path}>
                            <TableCell>{file.path}</TableCell>
                            <TableCell>{file.rows ?? '—'}</TableCell>
                            <TableCell>{formatNumber(file.bytes, 0)} B</TableCell>
                            <TableCell>
                              <code className="text-xs">{file.sha256}</code>
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                ) : (
                  <EmptyState>{msg('experiment.noArtifactManifestForThisRun')}</EmptyState>
                )}
              </div>
            </>
          )}
          <QueryError error={(run.error ?? logs.error) as Error | null} />
        </div>
      )}
    </details>
  )
}
