import { msg, useLocale, useMessages } from '@/lib/i18n'
import { formatBeijingTime } from '@/lib/format'
/** 通过回测共用的策略表现工作台、并行加载仓位和诊断分区展示完整部署结果。 */
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { memo, useContext, useMemo, useState } from 'react'
import { statementStatus, diagnosticLabels, type DiagnosticId } from '@/lib/deployment-labels'
import { BacktestDiagnostics } from '@/components/backtest-diagnostics'
import {
  CollapsibleSection,
  DescriptionTable,
  EmptyState,
  LoadingState,
  QueryError,
} from '@/components/domain'
import { PerformanceControls } from '@/components/performance-controls'
import { LazyAllocationChart } from '@/components/result-section'
import { StrategyPerformance, type HeadlineMetric } from '@/components/strategy-performance'
import { api, deploymentActivity } from '@/lib/api'
import type { ActivitySource } from '@/lib/activity'
import type { MarketReviewSource } from '@/lib/market-review'
import { marketReviewResults } from '@/lib/api'
import { runtimeConfig } from '@/lib/runtime-config'
import { formatNumber, formatPercent, humanLabel } from '@/lib/format'
import type { BenchmarkOverlay } from '@/lib/schemas'
import { DeploymentQueryScope, useDeploymentQuery } from '@/lib/deployment-query'
import {
  benchmarkColors,
  positionAmount,
  positionQuantity,
  strategyColor,
  type BrokerView,
} from '@/lib/deployment-schemas'

const formatAt = (value: string) => formatBeijingTime(value) + ' UTC+8'

function formatRefreshAt(value: string, includeDate = false) {
  const time = formatBeijingTime(value)
  return includeDate ? time.slice(0, 16) : time.slice(11)
}

/** 状态和告警轮询不重绘固定观察下的图表。 */
export const DeploymentResult = memo(function DeploymentResult({ view }: { view: BrokerView }) {
  const msg = useMessages()
  const id = view.deployment_id!
  const revision = view.source_sequence
  const historyVersion = view.history_version ?? revision
  const marketRevision = view.market_revision
  const canReview = runtimeConfig().allow_review && marketRevision != null
  const generation = useContext(DeploymentQueryScope)
  const reviewKey = `deployment:${generation}:${marketRevision}`
  const activity = useMemo<ActivitySource | undefined>(
    () => marketRevision == null ? undefined : ({
      key: reviewKey,
      read: (filters, signal) => deploymentActivity(id, marketRevision, filters, signal),
    }),
    [id, marketRevision, reviewKey],
  )
  const marketReview = useMemo<MarketReviewSource | undefined>(
    () => marketRevision == null ? undefined : ({
      key: `market:${id}:${generation}:${marketRevision}`,
      ...marketReviewResults(`/api/deployments/${encodeURIComponent(id)}`, { revision: String(marketRevision) }),
    }),
    [id, generation, marketRevision],
  )
  const [showHoldings, setShowHoldings] = useState(false)
  const [loadBenchmarks, setLoadBenchmarks] = useState(false)
  const [activeBenchmarks, setActiveBenchmarks] = useState<string[]>([])
  const [positionKey, setPositionKey] = useState('')
  const [selectedDay, setSelectedDay] = useState<string>()
  const statement = view.observation_source === 'statement'
  const syncFields = view.extensions.find((extension) => extension.key === 'account_statement_sync')?.fields
  const syncStatus = syncFields?.find((field) => field.key === 'status')?.status
  const nextUpdate = syncFields?.find((field) => field.key === 'next_attempt_at')?.value
  const observationLabel = statement
    ? msg('terms.officialEndOfDayStatement')
    : msg('terms.realTimeMonitoring')
  const syncLabel = syncStatus ? statementStatus(syncStatus) : msg('deployment.syncStatusMissing')
  const nextUpdateAt = typeof nextUpdate === 'string' && nextUpdate ? nextUpdate : null
  const refreshLabel = statement
    ? `${observationLabel} · ${syncLabel}${nextUpdateAt ? msg('deployment.next', { v0: formatRefreshAt(nextUpdateAt, true) }) : ''}`
    : msg('deployment.updated2', { v0: observationLabel, v1: formatRefreshAt(view.generated_at) })
  const query = useDeploymentQuery(
    ['trading-performance', id, 'actual', activeBenchmarks.join(',')],
    historyVersion,
    (signal) => api.deploymentPerformance(id, signal, historyVersion, 'actual', activeBenchmarks),
  )
  const benchmarks = useQuery({
    queryKey: ['trading-benchmarks', id],
    queryFn: ({ signal }) => api.deploymentBenchmarks(id, signal),
    enabled: loadBenchmarks,
    staleTime: 5 * 60_000,
  })
  const result = query.data
  const allocations = useDeploymentQuery(
    ['trading-allocations', id],
    historyVersion,
    async (signal) => ({
      revision,
      historyVersion,
      asOf: view.generated_at,
      data: await api.deploymentAllocations(id, revision, signal),
    }),
    !runtimeConfig().allow_review,
  )
  const verifiedReturn = result?.chart.return_percentage ?? false
  const allocationView = allocations.data
  const allocationRows = allocationView?.data.rows ?? []
  const day = allocationRows.some((row) => row.date === selectedDay)
    ? selectedDay
    : allocationRows.at(-1)?.date
  const selectedAllocation = allocationView?.data.rows.find((row) => row.date === day)
  const snapshotRevision =
    allocationView?.historyVersion === historyVersion ? revision : allocationView?.revision
  const snapshots = useDeploymentQuery(
    ['trading-snapshots', id, day ?? '', selectedAllocation?.at ?? ''],
    allocationView?.historyVersion ?? historyVersion,
    (signal) => api.deploymentSnapshot(id, day!, selectedAllocation!.at, snapshotRevision!, signal),
    showHoldings && !!selectedAllocation && snapshotRevision != null,
  )
  const snapshot = snapshots.data?.at === selectedAllocation?.at ? snapshots.data : undefined
  const positions = snapshot?.positions ?? []
  const position = positions.find((_, index) => String(index) === positionKey) ?? positions[0]

  const toggleBenchmark = (item: BenchmarkOverlay) => {
    if (item.available)
      setActiveBenchmarks((current) =>
        current.includes(item.benchmark_id)
          ? current.filter((value) => value !== item.benchmark_id)
          : [...current, item.benchmark_id],
      )
  }

  const chartPaths = useMemo(
    () => ({
      returns: [
        {
          id: 'strategy',
          name: msg('deployment.accountActual'),
          color: strategyColor,
          data: result?.chart.account ?? [],
        },
        ...(result?.chart.benchmarks ?? []).map((item) => ({
          id: item.benchmark_id,
          name: item.name,
          color: benchmarkColors[item.benchmark_id] ?? '#71717a',
          data: item.points.map((point) => ({
            date: point.date,
            value: point.cumulative_return_percent,
          })),
        })),
      ],
      drawdowns: [
        {
          id: 'strategy',
          name: msg('deployment.accountActual'),
          color: strategyColor,
          data: result?.chart.account_drawdowns ?? [],
        },
        ...(result?.chart.benchmarks ?? []).map((item) => ({
          id: item.benchmark_id,
          name: item.name,
          color: benchmarkColors[item.benchmark_id] ?? '#71717a',
          data: item.points.map((point) => ({ date: point.date, value: point.drawdown_percent })),
        })),
      ],
    }),
    [msg, result?.chart],
  )

  const hasFutures = result?.allocation_basis === 'notional_exposure'
  const headlineMetrics: HeadlineMetric[] | undefined = result
    ? [
        {
          key: 'total_return',
          label: msg('terms.cumulativeReturn'),
          value:
            result.return_verified || result.return_status === 'partial'
              ? formatPercent(result.change_percent)
              : msg('deployment.pendingVerification'),
          tone:
            (result.change_percent ?? 0) > 0
              ? 'positive'
              : (result.change_percent ?? 0) < 0
                ? 'negative'
                : 'neutral',
        },
        {
          key: 'total_net_pnl',
          label: msg('deployment.cumulativeNetProfit'),
          value: result.pnl == null ? '—' : `${formatNumber(result.pnl)} ${result.currency}`,
          tone: (result.pnl ?? 0) > 0 ? 'positive' : (result.pnl ?? 0) < 0 ? 'negative' : 'neutral',
        },
        {
          key: 'max_ddpercent',
          label: msg('terms.maximumDrawdown'),
          value:
            result.observed_max_drawdown_percent != null
              ? formatPercent(result.observed_max_drawdown_percent)
              : '—',
          tone:
            result.observed_max_drawdown_percent != null && result.observed_max_drawdown_percent < 0
              ? 'negative'
              : 'neutral',
        },
        {
          label: msg('deployment.netDepositsToDate'),
          value:
            result.net_external_flow == null
              ? '—'
              : `${formatNumber(result.net_external_flow)} ${result.currency}`,
        },
        {
          label: msg('deployment.instrumentsHeld'),
          value:
            view.account?.positions_complete === false
              ? msg('deployment.partialCoverage')
              : formatNumber(result.position_count, 0),
        },
        {
          label: msg('terms.accountEquity'),
          value: `${formatNumber(result.equity)} ${result.currency}`,
        },
      ]
    : undefined

  const performanceLoading = query.isPending && !result
  const allocationLoading = allocations.isPending && !allocationView
  const allocationError = (!allocationView ? allocations.error : null) as Error | null

  const actualHoldingsDetails = day ? (
    <div className="space-y-2">
      <label className="flex items-center gap-2 text-xs">
        {msg('deployment.positionDate')}
        <select value={day} onChange={(event) => setSelectedDay(event.target.value)}>
          {allocationRows.map((row) => (
            <option key={row.date} value={row.date}>
              {row.date}
            </option>
          ))}
        </select>
      </label>
      <details className="border-t pt-3" onToggle={(event) => setShowHoldings(event.currentTarget.open)}>
        <summary className="cursor-pointer text-xs font-medium text-muted-foreground hover:text-foreground">
          {msg('deployment.actualPositionsAccountSnapshot', { v0: day })}
        </summary>
        <div className="mt-4 space-y-4">
          <QueryError
            error={
              snapshots.error && snapshot
                ? new Error(
                    msg('deployment.positionUpdateFailedSnapshot', {
                      v0: formatAt(snapshot.at),
                      v1: snapshots.error.message,
                    }),
                  )
                : snapshots.error
            }
          />
          {snapshot ? (
            <>
              <p className="text-xs text-muted-foreground">
                {msg('deployment.snapshotTime', { v0: formatAt(snapshot.at) })}
              </p>
              {position ? (
                <>
                  <label className="flex items-center gap-2 text-sm">
                    {msg('deployment.snapshotInstrument')}
                    <select
                      value={positions.indexOf(position)}
                      onChange={(event) => setPositionKey(event.target.value)}
                    >
                      {positions.map((item, index) => (
                        <option value={index} key={index}>
                          {item.symbol} {item.contract_month}
                        </option>
                      ))}
                    </select>
                  </label>
                  <DescriptionTable
                    rows={[
                      [msg('common.quantity'), positionQuantity(position)],
                      [
                        msg('deployment.valuationPrice'),
                        position.price == null ? msg('deployment.unconfirmed') : formatNumber(position.price),
                      ],
                      [
                        msg('deployment.notionalExposureMarketValueInOriginalCurrency'),
                        positionAmount(position) == null
                          ? msg('deployment.unconfirmed')
                          : formatNumber(positionAmount(position)!),
                      ],
                      [msg('common.currency'), position.currency],
                      [msg('deployment.valuationTime'), position.price_at ?? msg('deployment.unconfirmed')],
                    ]}
                  />
                </>
              ) : (
                <EmptyState>
                  {snapshot.positions_complete
                    ? msg('deployment.noPositionsOnThisDate')
                    : msg('deployment.noPositionRecordsCoveredYet')}
                </EmptyState>
              )}
            </>
          ) : snapshots.isPending ? (
            <LoadingState>{msg('deployment.loadingActualPositions')}</LoadingState>
          ) : (
            <EmptyState>{msg('deployment.noAccountSnapshotSavedForThisDate')}</EmptyState>
          )}
        </div>
      </details>
    </div>
  ) : null

  return (
    <div className="space-y-3">
      <QueryError
        error={
          query.error && result
            ? new Error(
                msg('deployment.accountHistoryUpdateFailedDataThrough', {
                  v0: formatAt(result.as_of),
                  v1: query.error.message,
                }),
              )
            : query.error
        }
      />

      <div className="space-y-3" data-testid="deployment-identity-strip">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
            {view.strategy_id ? (
              <Link
                className="font-medium hover:underline"
                to="/strategies/$strategyId"
                params={{ strategyId: view.strategy_id }}
              >
                {view.status_state?.strategy_name ?? view.strategy_id}
              </Link>
            ) : (
              <span>{msg('common.accountMonitoring')}</span>
            )}
            <span className="text-muted-foreground">·</span>
            <span className="text-xs text-muted-foreground">
              {humanLabel(view.environment)} ·{' '}
              {humanLabel(
                String(
                  (view.instance?.metadata as Record<string, unknown> | undefined)?.broker_kind ??
                    view.observation_source,
                ),
              )}
              {msg('deployment.wholeAccount', { v0: ' ', v1: view.account_digest.slice(0, 8) })}
            </span>
            {view.as_of && (
              <time className="text-xs text-muted-foreground" dateTime={view.as_of}>
                {msg('deployment.accountRecords', { v0: formatAt(view.as_of) })}
              </time>
            )}
            {result && (
              <>
                <span className="text-muted-foreground">·</span>
                <span className="font-mono text-xs text-foreground">
                  {formatNumber(result.equity)} {result.currency}
                </span>
                <span className="text-muted-foreground">·</span>
                <span className="font-mono text-xs text-muted-foreground">
                  {msg('deployment.to', {
                    v0: result.period_start_session ?? view.instance?.started_at.slice(0, 10),
                    v1: ' ',
                    v2: result.session_date ?? result.as_of.slice(0, 10),
                  })}
                </span>
                <span className="text-muted-foreground">·</span>
                <span className="text-xs text-muted-foreground">
                  {view.account?.positions_complete === false
                    ? msg('deployment.partialPositionCoverage')
                    : result.position_count === 0
                      ? msg('deployment.noPositions')
                      : result.position_count + msg('deployment.positions')}
                </span>
              </>
            )}
            <span className="text-muted-foreground">·</span>
            <span
              className="text-xs text-muted-foreground"
              data-testid="deployment-refresh-status"
              title={msg('deployment.beijingTime')}
            >
              {refreshLabel}
            </span>
            {result && (
              <span className="text-xs text-muted-foreground">
                ·{' '}
                {result.return_session_date
                  ? msg('deployment.returnsThrough', { v0: result.return_session_date })
                  : result.return_reason}
              </span>
            )}
          </div>
        </div>
      </div>

      {runtimeConfig().allow_review && marketRevision !== revision && (
        <p role="status" className="text-xs text-muted-foreground">
          {marketRevision == null
            ? msg('deployment.reviewPending')
            : msg('deployment.reviewThrough', { v0: marketRevision, v1: revision })}
        </p>
      )}
      <StrategyPerformance
        identity={[
          view.instance?.name ?? id,
          view.account_digest.slice(0, 8),
          view.health.status,
          ...view.health.issues.map((i) => i.message),
          ...(view.health.blocked_reasons ?? []),
        ].join(' · ')}
        key={id}
        activity={canReview ? activity : undefined}
        marketReview={canReview ? marketReview : undefined}
        rangeContext="deployment"
        rangeMode="live_anchored"
        availableOnlyMetrics
        metricLabelOverrides={{
          max_ddpercent: msg('terms.maximumDrawdown'),
          total_return: msg('terms.cumulativeReturn'),
          total_net_pnl: msg('deployment.cumulativeNetProfit'),
          annual_return: msg('terms.annualizedReturn'),
          sharpe_ratio: msg('terms.sharpeRatio'),
          sortino_ratio: msg('terms.sortinoRatio'),
          calmar_ratio: msg('terms.calmarRatio'),
          benchmark_total_return_percent: msg('deployment.primaryBenchmarkChange'),
          excess_total_return_percent: msg('deployment.excessReturnForPeriod'),
          total_trade_count: msg('deployment.recordedAccountFills'),
          total_transaction_cost: msg('deployment.confirmedBrokerFees'),
          transaction_cost_ratio_percent: msg('deployment.confirmedFeesOpeningEquity'),
        }}
        extraReturnRows={
          result
            ? [
                [msg('deployment.calculationBasis'), msg('terms.timeWeightedReturn')],
                [
                  msg('deployment.completeClosingDays'),
                  msg('deployment.days', {
                    v0: result.statistics_count ?? 0,
                    v1: result.statistics_as_of ?? '—',
                  }),
                ],
                ...(result.statistics_reason
                  ? [[msg('deployment.riskStatistics'), result.statistics_reason] as [string, string]]
                  : []),
                ...(result.benchmark_as_of
                  ? [[msg('common.benchmarkComparisonDate'), result.benchmark_as_of] as [string, string]]
                  : []),
              ]
            : undefined
        }
        headlineMetrics={headlineMetrics}
        metrics={result ? { ...result.metrics, max_ddpercent: result.observed_max_drawdown_percent } : null}
        returns={chartPaths.returns}
        drawdowns={chartPaths.drawdowns}
        returnsLoading={performanceLoading}
        drawdownsLoading={performanceLoading}
        returnsError={(!result ? query.error : null) as Error | null}
        drawdownsError={(!result ? query.error : null) as Error | null}
        returnPercentage={verifiedReturn}
        returnLabel={result?.chart.return_label ?? msg('terms.cumulativeReturn')}
        drawdownLabel={result?.chart.drawdown_label ?? msg('common.underwaterDrawdown')}
        controls={
          result && (
            <PerformanceControls
              strategyLabel={msg('deployment.account')}
              showGross={false}
              toggleGross={() => {}}
              grossUnavailableReason={msg('deployment.incompleteFeeLedgerCannotReconstructReturnsBefore')}
              loaded={loadBenchmarks}
              load={() => setLoadBenchmarks(true)}
              loading={benchmarks.isLoading}
              refreshing={query.isFetching}
              benchmarks={benchmarks.data ?? []}
              active={activeBenchmarks}
              toggle={toggleBenchmark}
            />
          )
        }
        notes={
          result && result.missing_sessions.length > 0 ? (
            <p>
              {msg('deployment.tradingDaysWithoutAccountObservations', {
                v0: result.missing_sessions.join('、'),
              })}
            </p>
          ) : undefined
        }
        allocation={{
          title: msg('common.stackedPositions'),
          dates: allocationRows.map((point) => point.date),
          loading: allocationLoading,
          error: allocationError,
          emptyMessage: msg('deployment.noPositionSnapshotsSavedForThisPeriod'),
          render: allocationRows.length
            ? (sync) => (
                <div className="flex min-h-0 flex-1 flex-col gap-2">
                  {allocationView && allocations.error && (
                    <QueryError
                      error={
                        new Error(
                          msg('deployment.positionUpdateFailedDataThrough', {
                            v0: formatAt(allocationView.asOf),
                            v1: allocations.error.message,
                          }),
                        )
                      }
                    />
                  )}
                  <LazyAllocationChart
                    embedded
                    fillHeight
                    scope={hasFutures ? 'notional' : 'account'}
                    key={id}
                    snapshots={allocationRows}
                    window={sync.window}
                    resolution={sync.resolution}
                    date={day}
                    onDateChange={setSelectedDay}
                    rightPriceScaleWidth={sync.rightPriceScaleWidth}
                    syncLeftPriceScaleWidth={sync.syncLeftPriceScaleWidth}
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
                    footerHost={sync.footerHost}
                    extraDetails={actualHoldingsDetails}
                  />
                </div>
              )
            : undefined,
        }}
      />

      <QueryError error={benchmarks.error} />
    </div>
  )
})

/** 展开账户合同后复用主图已经读取的账户事实。 */
export function DeploymentContract({ view }: { view: BrokerView }) {
  useLocale()
  const id = view.deployment_id!
  const version = view.history_version ?? view.source_sequence
  const query = useDeploymentQuery(['trading-performance', id, 'actual', ''], version, (signal) =>
    api.deploymentPerformance(id, signal, version, 'actual', []),
  )
  const result = query.data
  const observationLabel =
    view.observation_source === 'statement'
      ? msg('terms.officialEndOfDayStatement')
      : msg('deployment.realTimeAccountMonitoring')
  return (
    <>
      <QueryError error={query.error} />
      {result && (
        <DescriptionTable
          columns={2}
          rows={[
            [msg('deployment.observationBasis'), observationLabel],

            [msg('terms.accountEquity'), `${formatNumber(result.equity)} ${result.currency}`],
            [msg('deployment.openingEquity'), `${formatNumber(result.initial_equity)} ${result.currency}`],
            [msg('terms.cumulativeReturn'), formatPercent(result.change_percent)],
            [
              msg('deployment.cumulativeNetProfit'),
              result.pnl == null ? '—' : `${formatNumber(result.pnl)} ${result.currency}`,
            ],
            [
              msg('deployment.pLThrough'),
              result.pnl_as_of ? formatAt(result.pnl_as_of) : msg('deployment.unverified'),
            ],
            [msg('deployment.returnVerification'), result.return_reason],
            [msg('deployment.returnsThrough2'), result.return_session_date ?? msg('deployment.unverified')],
            [msg('deployment.instrumentsHeld'), result.position_count],
            [msg('deployment.openingSnapshot'), result.baseline_at],
            [
              msg('deployment.externalCashFlows'),
              result.cash_flow_verification?.reason ?? msg('deployment.cashFlowsRemainUnverifiedForTheFull'),
            ],
            [
              msg('deployment.officialStatementThrough'),
              result.cash_flow_verification?.official_through ?? msg('deployment.noStatementYet'),
            ],
            [
              msg('deployment.verifiedNoDepositsOrWithdrawalsThrough'),
              result.cash_flow_verification?.verified_through ?? msg('deployment.openingDateNotCovered'),
            ],
            [
              msg('common.annualRiskFreeRate'),
              result.metrics.annual_risk_free_rate == null
                ? msg('deployment.notProvided')
                : formatPercent(result.metrics.annual_risk_free_rate * 100),
            ],
            [
              msg('deployment.fillBasis'),
              msg('deployment.observedAccountFillsDeduplicatedByBrokerExecution'),
            ],
            [msg('common.feeBasis'), msg('deployment.confirmedBrokerFeesSlippageIsNotReported')],
            ...(result.execution_evidence
              ? [
                  [
                    msg('deployment.confirmedFeesRecordedFills'),
                    `${result.execution_evidence.fee_confirmed_count} / ${result.execution_evidence.observed_execution_count}`,
                  ] as [string, string],
                  [
                    msg('deployment.fillsWithoutExactTimesOnTheOfficial'),
                    String(result.execution_evidence.boundary_excluded_count),
                  ] as [string, string],
                ]
              : []),
            [msg('deployment.latestAccountRecords'), result.as_of],
            [msg('deployment.executionVersions'), Object.keys(view.source_watermarks ?? {}).length],
            ...Object.entries(result.cash_by_currency).map(([currency, amount]): [string, string] => [
              msg('deployment.cash', { v0: currency }),
              formatNumber(amount),
            ]),
          ]}
        />
      )}
    </>
  )
}

/** 每个展开项复用同一版本的账户诊断，交易、风险和复盘各自读取。 */
function DiagnosticBody({ view, title }: { view: BrokerView; title: DiagnosticId }) {
  useLocale()
  const id = view.deployment_id!
  const revision = view.source_sequence
  const version = view.history_version ?? revision
  const query = useDeploymentQuery(['trading-account-diagnostics', id], version, async (signal) => ({
    revision,
    version,
    data: await api.deploymentAccountDiagnostics(id, revision, signal),
  }))
  return (
    <>
      <QueryError error={query.error} />
      {query.isLoading && <LoadingState>{msg('deployment.loadingDiagnostics')}</LoadingState>}
      {query.data && (
        <BacktestDiagnostics
          runId={id}
          deploymentId={id}
          revision={query.data.revision}
          historyVersion={query.data.version}
          account={query.data.data}
          currency={view.account?.currency}
          selectedSection={title}
        />
      )}
    </>
  )
}

export function DeploymentDiagnostics({ view }: { view: BrokerView }) {
  const titles: DiagnosticId[] = ['account', 'performance', 'risk', 'trades']
  return titles.map((title) => (
    <CollapsibleSection key={title} title={diagnosticLabels[title]}>
      <DiagnosticBody view={view} title={title} />
    </CollapsibleSection>
  ))
}
