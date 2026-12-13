/** 通过回测共用的策略表现工作台、并行加载仓位和诊断分区展示完整部署结果。 */
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { useMemo, useState } from 'react'
import { BacktestDiagnostics, type DiagnosticTitle } from '@/components/backtest-diagnostics'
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
import { useDeploymentQuery } from '@/lib/deployment-query'
import {
  benchmarkColors,
  positionAmount,
  positionQuantity,
  strategyColor,
  type BrokerView,
} from '@/lib/deployment-schemas'

const formatAt = (value: string) =>
  new Intl.DateTimeFormat('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
    timeZone: 'Asia/Shanghai',
    timeZoneName: 'short',
  }).format(new Date(value))

/** 身份条统一使用北京时间，日期只在下次更新时展示。 */
function formatRefreshAt(value: string, includeDate = false) {
  return new Intl.DateTimeFormat('zh-CN', {
    month: includeDate ? '2-digit' : undefined,
    day: includeDate ? '2-digit' : undefined,
    second: includeDate ? undefined : '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
    timeZone: 'Asia/Shanghai',
  })
    .format(new Date(value))
    .replaceAll('/', '-')
}

export function DeploymentResult({ view }: { view: BrokerView }) {
  const id = view.deployment_id!
  const revision = view.source_sequence
  const historyVersion = view.history_version ?? revision
  const activity = useMemo<ActivitySource>(
    () => ({
      key: `deployment:${id}:${revision}:${historyVersion}`,
      read: (filters, signal) => deploymentActivity(id, revision, filters, signal),
    }),
    [id, revision, historyVersion],
  )
  const marketReview = useMemo<MarketReviewSource>(
    () => ({
      key: `market:deployment:${id}:${revision}:${historyVersion}`,
      ...marketReviewResults(`/api/deployments/${encodeURIComponent(id)}`, { revision: String(revision) }),
    }),
    [id, revision, historyVersion],
  )
  const [showHoldings, setShowHoldings] = useState(false)
  const [loadBenchmarks, setLoadBenchmarks] = useState(false)
  const [activeBenchmarks, setActiveBenchmarks] = useState<string[]>([])
  const [positionKey, setPositionKey] = useState('')
  const [selectedDay, setSelectedDay] = useState<string>()
  const statement = view.observation_source === 'statement'
  const syncFields = view.extensions.find((extension) => extension.key === 'account_statement_sync')?.fields
  const syncStatus = syncFields?.find((field) => field.label === '更新状态')?.value
  const nextUpdate = syncFields?.find((field) => field.label === '下次更新')?.value
  const observationLabel = statement ? '官方日终报表' : '实时观察'
  const syncLabel = typeof syncStatus === 'string' ? syncStatus : '同步状态缺失'
  const nextUpdateAt = typeof nextUpdate === 'string' && nextUpdate ? nextUpdate : null
  const refreshLabel = statement
    ? `${observationLabel} · ${syncLabel}${nextUpdateAt ? `（下次 ${formatRefreshAt(nextUpdateAt, true)}）` : ''}`
    : `${observationLabel} · 更新于 ${formatRefreshAt(view.generated_at)}`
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
    runtimeConfig().access_mode !== 'workspace',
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
          name: '账户（实际）',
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
          name: '账户（实际）',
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
    [result?.chart],
  )

  const hasFutures = result?.allocation_basis === 'notional_exposure'
  const headlineMetrics: HeadlineMetric[] | undefined = result
    ? [
        {
          key: 'total_return',
          label: '累计收益率',
          value:
            result.return_verified || result.return_status === 'partial'
              ? formatPercent(result.change_percent)
              : '待核验',
          tone:
            (result.change_percent ?? 0) > 0
              ? 'positive'
              : (result.change_percent ?? 0) < 0
                ? 'negative'
                : 'neutral',
        },
        {
          key: 'total_net_pnl',
          label: '累计净利润',
          value: result.pnl == null ? '—' : `${formatNumber(result.pnl)} ${result.currency}`,
          tone: (result.pnl ?? 0) > 0 ? 'positive' : (result.pnl ?? 0) < 0 ? 'negative' : 'neutral',
        },
        {
          key: 'max_ddpercent',
          label: '最大回撤',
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
          label: '累计净入金',
          value:
            result.net_external_flow == null
              ? '—'
              : `${formatNumber(result.net_external_flow)} ${result.currency}`,
        },
        {
          label: '持仓标的数',
          value:
            view.account?.positions_complete === false ? '部分覆盖' : formatNumber(result.position_count, 0),
        },
        {
          label: '账户权益',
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
        持仓日期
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
          实际持仓明细（账户快照） · {day}
        </summary>
        <div className="mt-4 space-y-4">
          <QueryError
            error={
              snapshots.error && snapshot
                ? new Error(`持仓明细更新失败 · 快照 ${formatAt(snapshot.at)}；${snapshots.error.message}`)
                : snapshots.error
            }
          />
          {snapshot ? (
            <>
              <p className="text-xs text-muted-foreground">快照时间：{formatAt(snapshot.at)}</p>
              {position ? (
                <>
                  <label className="flex items-center gap-2 text-sm">
                    快照标的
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
                      ['数量', positionQuantity(position)],
                      ['估值价格', position.price == null ? '待确认' : formatNumber(position.price)],
                      [
                        '原币名义敞口／市值',
                        positionAmount(position) == null ? '待确认' : formatNumber(positionAmount(position)!),
                      ],
                      ['币种', position.currency],
                      ['估值时间', position.price_at ?? '待确认'],
                    ]}
                  />
                </>
              ) : (
                <EmptyState>
                  {snapshot.positions_complete ? '该日账户空仓。' : '尚无已覆盖的持仓记录。'}
                </EmptyState>
              )}
            </>
          ) : snapshots.isPending ? (
            <LoadingState>正在读取实际持仓…</LoadingState>
          ) : (
            <EmptyState>该日没有已保存的账户快照。</EmptyState>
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
            ? new Error(`账户历史更新失败 · 数据截至 ${formatAt(result.as_of)}；${query.error.message}`)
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
              <span>账户观察</span>
            )}
            <span className="text-muted-foreground">·</span>
            <span className="text-xs text-muted-foreground">
              {humanLabel(view.environment)} ·{' '}
              {humanLabel(
                String(
                  (view.instance?.metadata as Record<string, unknown> | undefined)?.broker_kind ??
                    view.observation_source,
                ),
              )}{' '}
              · 整账户 {view.account_digest.slice(0, 8)}
            </span>
            {view.as_of && (
              <time className="text-xs text-muted-foreground" dateTime={view.as_of}>
                账户事实 {formatAt(view.as_of)}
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
                  {result.period_start_session ?? view.instance?.started_at.slice(0, 10)} 至{' '}
                  {result.session_date ?? result.as_of.slice(0, 10)}
                </span>
                <span className="text-muted-foreground">·</span>
                <span className="text-xs text-muted-foreground">
                  {view.account?.positions_complete === false
                    ? '持仓仅部分覆盖'
                    : result.position_count === 0
                      ? '账户空仓'
                      : result.position_count + ' 项持仓'}
                </span>
              </>
            )}
            <span className="text-muted-foreground">·</span>
            <span
              className="text-xs text-muted-foreground"
              data-testid="deployment-refresh-status"
              title="北京时间"
            >
              {refreshLabel}
            </span>
            {result && (
              <span className="text-xs text-muted-foreground">
                ·{' '}
                {result.return_session_date ? `收益截至 ${result.return_session_date}` : result.return_reason}
              </span>
            )}
          </div>
        </div>
      </div>

      <StrategyPerformance
        identity={[
          view.instance?.name ?? id,
          view.account_digest.slice(0, 8),
          view.health.status,
          ...view.health.issues.map((i) => i.message),
          ...(view.health.blocked_reasons ?? []),
        ].join(' · ')}
        key={id}
        activity={
          runtimeConfig().access_mode === 'workspace' && !query.isPlaceholderData ? activity : undefined
        }
        marketReview={
          runtimeConfig().access_mode === 'workspace' && !query.isPlaceholderData ? marketReview : undefined
        }
        rangeContext="deployment"
        rangeMode="live_anchored"
        availableOnlyMetrics
        metricLabelOverrides={{
          max_ddpercent: '最大回撤',
          total_return: '累计收益率',
          total_net_pnl: '累计净利润',
          annual_return: '年化收益率',
          sharpe_ratio: '夏普比率',
          sortino_ratio: '索提诺比率',
          calmar_ratio: '卡玛比率',
          benchmark_total_return_percent: '主基准同期涨跌',
          excess_total_return_percent: '同期超额收益',
          total_trade_count: '已记录账户成交笔数',
          total_transaction_cost: '已确认券商费用',
          transaction_cost_ratio_percent: '已确认费用 / 期初权益',
        }}
        extraReturnRows={
          result
            ? [
                ['统计口径', '时间加权收益率'],
                ['完整收盘日', `${result.statistics_count ?? 0} 日 · ${result.statistics_as_of ?? '—'}`],
                ...(result.statistics_reason
                  ? [['风险统计', result.statistics_reason] as [string, string]]
                  : []),
                ...(result.benchmark_as_of
                  ? [['主基准对照日', result.benchmark_as_of] as [string, string]]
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
        returnLabel={result?.chart.return_label ?? '累计收益率'}
        drawdownLabel={result?.chart.drawdown_label ?? '水下回撤'}
        controls={
          result && (
            <PerformanceControls
              strategyLabel="账户"
              showGross={false}
              toggleGross={() => {}}
              grossUnavailableReason={'缺少完整费用账本，无法重建扣费前路径。'}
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
            <p>缺少账户观测的交易日：{result.missing_sessions.join('、')}。</p>
          ) : undefined
        }
        allocation={{
          title: '仓位堆积图',
          dates: allocationRows.map((point) => point.date),
          loading: allocationLoading,
          error: allocationError,
          emptyMessage: '本期间尚无已保存持仓快照。',
          render: allocationRows.length
            ? (sync) => (
                <div className="flex min-h-0 flex-1 flex-col gap-2">
                  {allocationView && allocations.error && (
                    <QueryError
                      error={
                        new Error(
                          `仓位更新失败 · 数据截至 ${formatAt(allocationView.asOf)}；${allocations.error.message}`,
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
}

/** 展开账户合同后复用主图已经读取的账户事实。 */
export function DeploymentContract({ view }: { view: BrokerView }) {
  const id = view.deployment_id!
  const version = view.history_version ?? view.source_sequence
  const query = useDeploymentQuery(['trading-performance', id, 'actual', ''], version, (signal) =>
    api.deploymentPerformance(id, signal, version, 'actual', []),
  )
  const result = query.data
  const observationLabel = view.observation_source === 'statement' ? '官方日终报表' : '实时账户观察'
  return (
    <>
      <QueryError error={query.error} />
      {result && (
        <DescriptionTable
          columns={2}
          rows={[
            ['观察口径', observationLabel],

            ['账户权益', `${formatNumber(result.equity)} ${result.currency}`],
            ['期初权益', `${formatNumber(result.initial_equity)} ${result.currency}`],
            ['累计收益率', formatPercent(result.change_percent)],
            ['累计净利润', result.pnl == null ? '—' : `${formatNumber(result.pnl)} ${result.currency}`],
            ['损益金额截至', result.pnl_as_of ? formatAt(result.pnl_as_of) : '尚未核验'],
            ['收益率核验', result.return_reason],
            ['收益率截至', result.return_session_date ?? '尚未核验'],
            ['持仓标的数', result.position_count],
            ['期初快照时间', result.baseline_at],
            ['外部资金记录', result.cash_flow_verification?.reason ?? '全期间资金流尚未核实'],
            ['官方报表截至', result.cash_flow_verification?.official_through ?? '尚无报表'],
            ['连续无入出金证明截至', result.cash_flow_verification?.verified_through ?? '尚未覆盖期初'],
            [
              '年化无风险收益率',
              result.metrics.annual_risk_free_rate == null
                ? '未提供'
                : formatPercent(result.metrics.annual_risk_free_rate * 100),
            ],
            ['成交口径', '按券商执行身份去重的已观测账户成交'],
            ['费用口径', '已确认券商手续费；滑点未独立拆分'],
            ...(result.execution_evidence
              ? [
                  [
                    '已确认费用 / 已记录成交',
                    `${result.execution_evidence.fee_confirmed_count} / ${result.execution_evidence.observed_execution_count}`,
                  ] as [string, string],
                  ['官方边界日未定时刻成交', String(result.execution_evidence.boundary_excluded_count)] as [
                    string,
                    string,
                  ],
                ]
              : []),
            ['最新账户事实', result.as_of],
            ['执行版本数', Object.keys(view.source_watermarks ?? {}).length],
            ...Object.entries(result.cash_by_currency).map(([currency, amount]): [string, string] => [
              `${currency} 现金`,
              formatNumber(amount),
            ]),
          ]}
        />
      )}
    </>
  )
}

/** 每个展开项复用同一版本的账户诊断，交易、风险和复盘各自读取。 */
function DiagnosticBody({ view, title }: { view: BrokerView; title: DiagnosticTitle }) {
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
      {query.isLoading && <LoadingState>正在读取诊断…</LoadingState>}
      {query.data && (
        <BacktestDiagnostics
          runId={id}
          deploymentId={id}
          revision={query.data.revision}
          historyVersion={query.data.version}
          account={query.data.data}
          selectedSection={title}
        />
      )}
    </>
  )
}

export function DeploymentDiagnostics({ view }: { view: BrokerView }) {
  const titles: DiagnosticTitle[] = ['收益路径明细', '交易表现与归因', '风险与执行', '逐笔交易复盘']
  return titles.map((title) => (
    <CollapsibleSection key={title} title={title}>
      <DiagnosticBody view={view} title={title} />
    </CollapsibleSection>
  ))
}
