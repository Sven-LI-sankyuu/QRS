/** 通过回测共用的策略表现工作台、并行加载仓位和诊断分区展示完整部署结果。 */
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ChevronDown, ChevronUp } from 'lucide-react'
import { useMemo, useState } from 'react'
import type { ColumnDef } from '@tanstack/react-table'
import { BacktestDiagnostics } from '@/components/backtest-diagnostics'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, EmptyState, LoadingState, QueryError } from '@/components/domain'
import { PerformanceControls } from '@/components/performance-controls'
import { LazyAllocationChart } from '@/components/result-section'
import { StrategyPerformance, type HeadlineMetric } from '@/components/strategy-performance'
import { Button } from '@/components/ui/button'
import { api } from '@/lib/api'
import { formatNumber, formatPercent, humanLabel } from '@/lib/format'
import type { BenchmarkOverlay } from '@/lib/schemas'
import { useDeploymentQuery } from '@/lib/deployment-query'
import {
  benchmarkColors,
  positionAmount,
  positionQuantity,
  strategyColor,
  type BrokerPosition,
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
  const [showAccountContract, setShowAccountContract] = useState(false)
  const [showHoldings, setShowHoldings] = useState(false)
  const [loadBenchmarks, setLoadBenchmarks] = useState(false)
  const [activeBenchmarks, setActiveBenchmarks] = useState<string[]>([])
  const [selectedDay, setSelectedDay] = useState<string>()
  const statement = view.observation_source === 'statement'
  const syncFields = view.extensions.find(
    (extension) => extension.key === 'account_statement_sync',
  )?.fields
  const syncStatus = syncFields?.find((field) => field.label === '更新状态')?.value
  const nextUpdate = syncFields?.find((field) => field.label === '下次更新')?.value
  const observationLabel = statement ? '官方日终报表' : '实时观察'
  const syncLabel = typeof syncStatus === 'string' ? syncStatus : '同步状态缺失'
  const nextUpdateAt = typeof nextUpdate === 'string' && nextUpdate ? nextUpdate : null
  const refreshLabel = statement
    ? `${observationLabel} · ${syncLabel}${nextUpdateAt ? `（下次 ${formatRefreshAt(nextUpdateAt, true)}）` : ''}`
    : `${observationLabel} · 更新于 ${formatRefreshAt(view.generated_at)}`
  const refreshRows: [string, string][] = statement
    ? [
        ['更新状态', syncLabel],
        ['下次更新（北京时间）', nextUpdateAt ? formatRefreshAt(nextUpdateAt, true) : '未提供'],
      ]
    : [['观察更新', formatAt(view.generated_at)]]

  const query = useDeploymentQuery(
    ['trading-performance', id, 'actual', activeBenchmarks.join(',')],
    historyVersion,
    (signal) => api.deploymentPerformance(id, signal, historyVersion, 'actual', activeBenchmarks),
  )
  const account = useDeploymentQuery(
    ['trading-account-diagnostics', id],
    historyVersion,
    async (signal) => ({
      revision,
      historyVersion,
      asOf: view.generated_at,
      data: await api.deploymentAccountDiagnostics(id, revision, signal),
    }),
    showAccountContract || showHoldings,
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
  )
  const verifiedReturn = result?.chart.return_percentage ?? false
  const allocationView = allocations.data
  const accountView = account.data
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
  const snapshot = snapshots.data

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
  const columns = useMemo<ColumnDef<BrokerPosition>[]>(
    () => [
      { accessorKey: 'symbol', header: hasFutures ? '合约／标的' : '标的' },
      ...(hasFutures
        ? [
            {
              accessorKey: 'contract_month',
              header: '合约月',
              cell: ({ row }: { row: { original: BrokerPosition } }) =>
                row.original.contract_month ?? '—',
            },
          ]
        : []),
      {
        accessorKey: 'quantity',
        header: hasFutures ? '实际手数／股数' : '实际股数',
        cell: ({ row }) => positionQuantity(row.original),
      },
      {
        accessorKey: 'price',
        header: '估值价格',
        cell: ({ row }) =>
          row.original.price == null ? '待确认' : formatNumber(row.original.price),
      },
      {
        id: 'value',
        header: hasFutures ? '原币名义敞口／市值' : '原币市值',
        cell: ({ row }) =>
          positionAmount(row.original) == null
            ? '待确认'
            : formatNumber(positionAmount(row.original)!),
      },
      { accessorKey: 'currency', header: '币种' },
      {
        id: 'weight',
        header: hasFutures ? '敞口／账户权益' : '账户占比',
        cell: ({ row }) => {
          const value =
            row.original.sec_type === 'FUT'
              ? row.original.notional_weight_percent
              : row.original.weight_percent
          return value == null ? '待确认' : `${formatNumber(value)}%`
        },
      },
    ],
    [hasFutures],
  )

  const headlineMetrics: HeadlineMetric[] | undefined =
    result && !result.return_verified
      ? [
          {
            label: '账户净值（期初=1）',
            value: formatNumber(result.normalized_equity, 4),
          },
          {
            key: 'total_return',
            label: '净资产变化率',
            value: `${formatNumber(result.change_percent)}%`,
            tone:
              result.change_percent > 0
                ? 'positive'
                : result.change_percent < 0
                  ? 'negative'
                  : 'neutral',
          },
          {
            key: 'total_net_pnl',
            label: '净资产增减',
            value: `${formatNumber(result.pnl)} ${result.currency}`,
            tone: result.pnl > 0 ? 'positive' : result.pnl < 0 ? 'negative' : 'neutral',
          },
          {
            key: 'max_ddpercent',
            label: '已观测最大回撤',
            value:
              result.observed_max_drawdown_percent != null
                ? formatPercent(result.observed_max_drawdown_percent)
                : '—',
            tone:
              result.observed_max_drawdown_percent != null &&
              result.observed_max_drawdown_percent < 0
                ? 'negative'
                : 'neutral',
          },
          {
            label: '持仓标的数',
            value: formatNumber(result.position_count, 0),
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
    <details
      className="border-t pt-3"
      onToggle={(event) => setShowHoldings(event.currentTarget.open)}
    >
      <summary className="cursor-pointer text-xs font-medium text-muted-foreground hover:text-foreground">
        实际持仓明细（账户快照） · {day}
      </summary>
      <div className="mt-4 space-y-4">
        <QueryError
          error={
            snapshots.error && snapshot
              ? new Error(
                  `持仓明细更新失败 · 快照 ${formatAt(snapshot.at)}；${snapshots.error.message}`,
                )
              : snapshots.error
          }
        />
        {snapshot ? (
          <>
            <p className="text-xs text-muted-foreground">快照时间：{formatAt(snapshot.at)}</p>
            <DataTable columns={columns} data={snapshot.positions} />
          </>
        ) : snapshots.isPending ? (
          <LoadingState>正在读取实际持仓…</LoadingState>
        ) : (
          <EmptyState>该日没有已保存的账户快照。</EmptyState>
        )}
      </div>
    </details>
  ) : null

  return (
    <div className="space-y-6">
      <QueryError
        error={
          query.error && result
            ? new Error(
                `账户历史更新失败 · 数据截至 ${formatAt(result.as_of)}；${query.error.message}`,
              )
            : query.error
        }
      />

      <div className="space-y-3" data-testid="deployment-identity-strip">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
            {view.strategy_id ? <Link
              className="font-medium hover:underline"
              to="/strategies/$strategyId"
              params={{ strategyId: view.strategy_id }}
            >
              {view.status_state?.strategy_name ?? view.strategy_id}
            </Link> : <span>账户观察</span>}
            <span className="text-muted-foreground">·</span>
            <span className="text-xs text-muted-foreground">{humanLabel(view.environment)}</span>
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
                  {result.position_count} 项持仓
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
          </div>
          {result && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-expanded={showAccountContract}
              className="h-7 gap-1 px-2.5 text-xs"
              onClick={() => setShowAccountContract((open) => !open)}
            >
              {showAccountContract ? (
                <ChevronUp className="size-3.5" />
              ) : (
                <ChevronDown className="size-3.5" />
              )}
              {showAccountContract ? '收起账户快照与合同' : '账户快照与合同'}
            </Button>
          )}
        </div>
        {result && showAccountContract && (
          <DescriptionTable
            columns={2}
            rows={[
              ['观察口径', observationLabel],
              ...refreshRows,
              ['账户权益', `${formatNumber(result.equity)} ${result.currency}`],
              ['期初权益', `${formatNumber(result.initial_equity)} ${result.currency}`],
              ['账户净值（期初=1）', formatNumber(result.normalized_equity, 4)],
              [
                result.return_verified ? '累计收益率' : '净资产变化率',
                `${formatNumber(result.change_percent)}%`,
              ],
              [
                result.return_verified ? '累计损益' : '净资产增减',
                `${formatNumber(result.pnl)} ${result.currency}`,
              ],
              ['持仓标的数', result.position_count],
              ['期初快照时间', result.baseline_at],
              [
                '资金流核验',
                result.cash_flow_verification?.reason ??
                  (result.return_verified ? '已核实期间无外部资金进出' : '全期间资金流尚未核实'),
              ],
              ['官方报表截至', result.cash_flow_verification?.official_through ?? '尚无报表'],
              [
                '连续资金流核验截至',
                result.cash_flow_verification?.verified_through ?? '尚未覆盖期初',
              ],
              [
                '年化无风险收益率',
                formatPercent((result.metrics.annual_risk_free_rate ?? 0) * 100),
              ],
              ['成交口径', '按券商执行身份去重的已观测账户成交'],
              ['费用口径', '已确认券商手续费；滑点未独立拆分'],
              ...(result.execution_evidence
                ? [
                    [
                      '已确认费用 / 已记录成交',
                      `${result.execution_evidence.fee_confirmed_count} / ${result.execution_evidence.observed_execution_count}`,
                    ] as [string, string],
                    [
                      '官方边界日未定时刻成交',
                      String(result.execution_evidence.boundary_excluded_count),
                    ] as [string, string],
                  ]
                : []),
              ['最新账户事实', result.as_of],
              ['执行版本数', Object.keys(view.source_watermarks ?? {}).length],
              ...Object.entries(result.cash_by_currency).map(
                ([currency, amount]): [string, string] => [
                  `${currency} 现金`,
                  formatNumber(amount),
                ],
              ),
            ]}
          />
        )}
      </div>

      <StrategyPerformance
        rangeContext="deployment"
        rangeMode="live_anchored"
        availableOnlyMetrics
        metricLabelOverrides={{
          max_ddpercent: '已观测最大回撤',
          total_return: result?.return_verified ? '累计收益率' : '累计净值变化率',
          total_net_pnl: result?.return_verified ? '累计净损益' : '净资产增减',
          annual_return: result?.return_verified ? '年化收益率' : '已观测净值年化变化率',
          sharpe_ratio: result?.return_verified ? '夏普比率' : '净值路径夏普比率',
          sortino_ratio: result?.return_verified ? '索提诺比率' : '净值路径索提诺比率',
          calmar_ratio: result?.return_verified ? '卡玛比率' : '净值路径卡玛比率',
          benchmark_total_return_percent: '主基准同期涨跌',
          excess_total_return_percent: result?.return_verified ? '同期超额收益' : '同期净值变化差',
          total_trade_count: '已记录账户成交笔数',
          total_transaction_cost: '已确认券商费用',
          transaction_cost_ratio_percent: '已确认费用 / 期初权益',
        }}
        extraReturnRows={
          result
            ? [
                ['统计口径', result.return_verified ? '已核实账户收益' : '已观测净值'],
                [
                  '完整收盘日',
                  `${result.statistics_count ?? 0} 日 · ${result.statistics_as_of ?? '—'}`,
                ],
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
        metrics={
          result ? { ...result.metrics, max_ddpercent: result.observed_max_drawdown_percent } : null
        }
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
              grossUnavailableReason={
                accountView?.data.capabilities.gross_path?.reason ??
                '缺少完整费用账本，无法重建扣费前路径。'
              }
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
          loading: allocationLoading,
          error: allocationError,
          emptyMessage: '本期间尚无已保存持仓快照。',
          render: allocationRows.length
            ? (sync) => (
                <div className="flex flex-1 flex-col gap-2">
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
                    visibleTimeRange={sync.visibleTimeRange}
                    onVisibleTimeRangeChange={sync.onVisibleTimeRangeChange}
                    fitTrigger={sync.fitTrigger}
                    hoveredDate={sync.hoveredDate}
                    onHoverDate={sync.onHoverDate}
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

      {accountView && (
        <BacktestDiagnostics
          key={id}
          runId={id}
          deploymentId={id}
          revision={accountView.historyVersion === historyVersion ? revision : accountView.revision}
          historyVersion={accountView.historyVersion}
          account={accountView.data}
        />
      )}
      <QueryError
        error={
          account.error && accountView
            ? new Error(
                `账户诊断更新失败 · 数据截至 ${formatAt(accountView.asOf)}；${account.error.message}`,
              )
            : account.error
        }
      />
    </div>
  )
}
