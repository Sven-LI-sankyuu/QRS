import { msg, useLocale } from '@/lib/i18n'
/** 因子工作台将完整样本曲线、时点事实与分组明细按行对齐。 */
import { lazy, Suspense, useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { TimeRangeBar, ScaleModeControl, type ChartScaleMode } from '@/components/time-range-bar'
import {
  inferResolution,
  inChartWindow,
  resolveChartWindow,
  seriesBounds,
  sliceAndRebaseSeries,
  toEpochSec,
  type ChartWindow,
} from '@/lib/chart-window'
import type { ChartTimeRange } from '@/lib/chart-sync'
import { api, ApiError } from '@/lib/api'
import { DescriptionTable, EmptyState, LoadingState, MetricStrip, QueryError } from '@/components/domain'
import { TradingChart } from '@/components/trading-chart'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { marketChangeClass } from '@/lib/market-colors'
import { Checkbox } from '@/components/ui/checkbox'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import {
  predictionQuery,
  factorOptions,
  segmentLabels,
  type FactorContext,
  type FactorScore,
} from '@/lib/factor-report'
import { formatNumber, formatPercent } from '@/lib/format'
import type { FactorRunView } from '@/lib/schemas'

const FactorEChart = lazy(() => import('@/components/factor-echart'))
type Plot = NonNullable<FactorRunView['plots']>
type EventSummary = NonNullable<FactorRunView['event_summary']>

/** 正负方向只用于有方向的相关系数和收益。 */
function tone(value: number | null | undefined): 'positive' | 'negative' | undefined {
  return value == null || value === 0 ? undefined : value > 0 ? 'positive' : 'negative'
}

/** 汇总查询先返回核心统计，图表的延迟不阻塞已知结果。 */
export function FactorCoreMetrics({
  score,
  plots,
  training,
}: {
  score: FactorScore
  plots?: Plot | null
  training?: FactorScore
}) {
  useLocale()
  if (score.method === 'event_path') {
    const percent = (value: number | null | undefined) => formatPercent(value == null ? null : value * 100)
    return (
      <div data-testid="factor-core-metrics">
        <h3 className="mb-2 text-sm font-medium">
          {msg('factor.fullSegmentEventsGroupedByTriggerDate', {
            v0: segmentLabels[score.segment],
            v1: formatNumber(score.event_count, 0),
          })}
        </h3>
        <MetricStrip
          compact
          items={[
            { label: msg('factor.maturedEvents'), value: formatNumber(score.event_count, 0) },
            {
              label: msg('factor.meanEventReturn'),
              value: percent(score.mean_forward_return),
              tone: tone(score.mean_forward_return),
            },
            { label: msg('factor.medianEventReturn'), value: percent(score.median_forward_return) },
            {
              label: msg('common.excessVsBenchmark'),
              value: percent(score.mean_excess_return),
              tone: tone(score.mean_excess_return),
            },
            { label: msg('factor.positiveReturnShare'), value: percent(score.positive_return_fraction) },
            {
              label: msg('terms.validCoverage'),
              value: formatPercent(score.value_coverage == null ? null : score.value_coverage * 100),
            },
          ]}
        />
      </div>
    )
  }
  const base = training?.mean_rank_ic
  const current = score.mean_rank_ic
  const comparable = base != null && current != null && score.segment !== 'training'
  const delta = comparable ? current - base : null
  return (
    <div data-testid="factor-core-metrics">
      <MetricStrip
        compact
        items={[
          {
            label: 'Rank IC',
            value: formatNumber(score.mean_rank_ic, 4),
            title: score.reasons.mean_rank_ic,
            tone: tone(score.mean_rank_ic),
          },
          {
            label: 'Rank ICIR',
            value: formatNumber(score.rank_icir, 4),
            title: score.reasons.rank_icir,
          },
          {
            label: msg('terms.topBottomSpread'),
            value: formatPercent(
              score.top_minus_bottom_return == null ? null : score.top_minus_bottom_return * 100,
            ),
            title: score.reasons.top_minus_bottom_return,
            tone: tone(score.top_minus_bottom_return),
          },
          {
            label: msg('factor.longShortTwoWayTurnover'),
            value:
              plots === undefined
                ? '—'
                : plots?.portfolio?.mean_turnover == null
                  ? msg('factor.incompleteRecords')
                  : formatPercent(100 * plots.portfolio.mean_turnover),
          },
          {
            label:
              delta == null
                ? msg('factor.outOfSampleComparison')
                : msg('factor.outOfSampleDifference') + (delta > 0 ? '+' : '') + formatNumber(delta, 4),
            value: (
              <span className="block whitespace-nowrap text-[13px] leading-7">
                {comparable
                  ? formatNumber(base, 4) + ' → ' + formatNumber(current, 4)
                  : score.segment === 'training'
                    ? msg('factor.trainingSegment')
                    : msg('factor.noSegmentComparison')}
              </span>
            ),
            title: comparable ? msg('factor.training') + segmentLabels[score.segment] : undefined,
          },
          {
            label: msg('terms.validCoverage'),
            value: formatPercent(score.value_coverage == null ? null : score.value_coverage * 100),
          },
        ]}
      />
    </div>
  )
}

/** 每行的图和分析共享同一网格高度，窄屏自然堆叠。 */
function MatrixRow({ chart, analysis, label }: { chart: ReactNode; analysis: ReactNode; label: string }) {
  return (
    <div className="grid xl:grid-cols-12 xl:divide-x" data-factor-matrix-row={label}>
      <div className="flex min-w-0 flex-col xl:col-span-8" data-matrix-side="chart">
        {chart}
      </div>
      <div
        className="min-w-0 border-t xl:col-span-4 xl:border-t-0 [&_td:last-child]:font-mono [&_td:last-child]:tabular-nums"
        data-matrix-side="analysis"
      >
        {analysis}
      </div>
    </div>
  )
}

/** 事件路径复用同一统计图，旧版页面可继续同时显示事件摘要。 */
export function FactorEventChart({
  summary,
  showSummary = true,
  fillHeight = false,
}: {
  summary: EventSummary
  showSummary?: boolean
  fillHeight?: boolean
}) {
  useLocale()
  return (
    <div className={fillHeight ? 'flex flex-1 flex-col' : 'space-y-4'}>
      {showSummary && <EventStatistics summary={summary} />}
      <Suspense fallback={<LoadingState>{msg('factor.loadingEventPath')}</LoadingState>}>
        <FactorEChart
          label={msg('factor.meanEventWindowReturnPath')}
          fillHeight={fillHeight}
          minHeight={260}
          option={{
            grid: { left: 52, right: 18, top: 42, bottom: 40 },
            tooltip: {
              trigger: 'axis',
              valueFormatter: (value: number | number[]) =>
                formatPercent(Array.isArray(value) ? value[1] : value),
            },
            xAxis: {
              type: 'value',
              name: msg('factor.relativeTradingPeriod'),
              nameLocation: 'middle',
              nameGap: 24,
              minInterval: 1,
            },
            yAxis: { type: 'value', axisLabel: { formatter: '{value}%' } },
            legend: { show: summary.benchmark_path.length > 0, top: 4, bottom: 'auto' },
            series: [
              ...(summary.benchmark_path.length
                ? [
                    {
                      type: 'line',
                      name: msg('factor.unconditionalBenchmarkForSamePeriod'),
                      showSymbol: false,
                      data: summary.benchmark_path.map((p) => [p.relative_period, p.mean_path_return * 100]),
                      lineStyle: { type: 'dashed' },
                      color: '#94a3b8',
                    },
                  ]
                : []),
              {
                type: 'line',
                name: msg('factor.meanPathReturn'),
                showSymbol: false,
                data: summary.path.map((point) => [point.relative_period, point.mean_path_return * 100]),
                markLine: {
                  symbol: 'none',
                  silent: true,
                  lineStyle: { type: 'dashed' },
                  data: [{ xAxis: 0 }, { yAxis: 0 }],
                },
              },
            ],
          }}
        />
      </Suspense>
    </div>
  )
}

function EventStatistics({ summary }: { summary: EventSummary }) {
  useLocale()
  return (
    <DescriptionTable
      rows={[
        [msg('factor.events'), formatNumber(summary.event_count, 0)],
        [
          msg('factor.meanEventReturn'),
          formatPercent(summary.mean_forward_return == null ? null : summary.mean_forward_return * 100),
        ],
        [
          msg('factor.medianEventReturn'),
          formatPercent(summary.median_forward_return == null ? null : summary.median_forward_return * 100),
        ],
        [
          msg('factor.positiveReturnShare'),
          formatPercent(
            summary.positive_return_fraction == null ? null : summary.positive_return_fraction * 100,
          ),
        ],
        [msg('factor.triggeredCells'), formatNumber(summary.trigger_grid_count, 0)],
        [msg('factor.observableCellsInSegment'), formatNumber(summary.observable_count, 0)],
        [
          msg('factor.overlapRule'),
          summary.overlap_policy === 'keep_each_event' ? msg('factor.keepEachEvent') : summary.overlap_policy,
        ],
      ]}
    />
  )
}

/** 分组按收益正负从零轴向两边延伸，年度色块可打开完整季度和状态明细。 */
function GroupSummary({ plots }: { plots: Plot }) {
  useLocale()
  const groups = plots.groups
  const maximum = Math.max(...groups.map((item) => Math.abs(item.mean_return)), 0)
  const spread = groups.length > 1 ? groups.at(-1)!.mean_return - groups[0].mean_return : null
  const years = plots.calendar?.filter((row) => /^\d{4}$/.test(row.period)) ?? []
  return (
    <>
      <h3 className="cockpit-pane-header text-sm font-medium">{msg('factor.meanForwardReturnsByGroup')}</h3>
      <div className="space-y-2 px-3 py-2 text-xs">
        <div className="grid grid-cols-[2rem_1fr_4rem_4rem] items-center gap-y-2 text-right tabular-nums">
          <span className="text-left text-muted-foreground">{msg('factor.group2')}</span>
          <span />
          <span className="text-muted-foreground">{msg('factor.meanReturn2')}</span>
          <span className="text-muted-foreground">{msg('factor.validCells')}</span>
          {groups.map((group) => (
            <div key={group.quantile} className="contents font-mono">
              <span className="text-left">Q{group.quantile}</span>
              <div className="relative h-3 bg-muted/50">
                <span className="absolute inset-y-0 left-1/2 border-l border-foreground/30" />
                <span
                  className="absolute inset-y-0 rounded-sm"
                  style={{
                    width: (maximum ? (Math.abs(group.mean_return) * 50) / maximum : 0) + '%',
                    ...(group.mean_return < 0
                      ? { right: '50%', background: 'var(--market-down)' }
                      : { left: '50%', background: 'var(--market-up)' }),
                  }}
                />
              </div>
              <span className={marketChangeClass(group.mean_return)}>
                {formatPercent(group.mean_return * 100)}
              </span>
              <span>{formatNumber(group.sample_count, 0)}</span>
            </div>
          ))}
        </div>
        <div className="flex justify-between gap-2 border-t pt-2">
          <span>
            {msg('factor.longShortSpreadHighLow')}{' '}
            <b className="font-mono">{formatPercent(spread == null ? null : spread * 100)}</b>
          </span>
          <span>
            {msg('factor.groupMonotonicity')}{' '}
            <b className="font-mono">{formatNumber(plots.monotonicity, 4)}</b>
          </span>
        </div>
        {plots.long_group_mean != null && plots.short_group_mean != null && (
          <div className="flex justify-between text-muted-foreground">
            <span>{msg('factor.presetLong', { v0: formatPercent(plots.long_group_mean * 100) })}</span>
            <span>{msg('factor.presetShort', { v0: formatPercent(plots.short_group_mean * 100) })}</span>
          </div>
        )}
        {!!plots.calendar?.length && (
          <Popover>
            <PopoverTrigger className="block w-full border-t pt-2 text-left">
              <span className="flex justify-between font-medium">
                <span>{msg('factor.annualRankIcValidPeriods')}</span>
                <span className="text-primary">{msg('factor.quarterAndMarketRegime')}</span>
              </span>
              <span className="mt-2 flex flex-wrap gap-1.5">
                {years.map((row) => (
                  <span
                    key={row.period}
                    title={row.partial ? msg('factor.partialYearCoverage') : row.period}
                    className={
                      'flex items-center gap-2 rounded-sm bg-current/10 px-2 py-1 font-mono ' +
                      marketChangeClass(row.rank_ic)
                    }
                  >
                    <span>
                      {row.period}
                      {row.partial && '*'}
                    </span>
                    <b>{formatNumber(row.rank_ic, 4)}</b>
                    <span className="text-muted-foreground">
                      {row.count}/{row.total}
                    </span>
                  </span>
                ))}
              </span>
            </PopoverTrigger>
            <PopoverContent align="end" className="max-h-[60dvh] w-[min(42rem,92vw)] overflow-auto">
              <h4 className="text-sm font-medium">{msg('factor.yearQuarterAndMarketRegime')}</h4>
              <Table>
                <TableHeader>
                  <TableRow>
                    {[
                      msg('common.period'),
                      msg('factor.samples'),
                      'IC',
                      'Rank IC',
                      msg('common.directionalConsistency'),
                      msg('terms.topBottomSpread'),
                    ].map((k) => (
                      <TableHead key={k}>{k}</TableHead>
                    ))}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {plots.calendar.map((row) => (
                    <TableRow key={row.period}>
                      <TableCell>{row.period}</TableCell>
                      <TableCell>
                        {row.count}/{row.total}
                      </TableCell>
                      <TableCell>{formatNumber(row.ic, 4)}</TableCell>
                      <TableCell>{formatNumber(row.rank_ic, 4)}</TableCell>
                      <TableCell>{formatPercent(row.win_rate == null ? null : row.win_rate * 100)}</TableCell>
                      <TableCell>{formatPercent(row.spread == null ? null : row.spread * 100)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </PopoverContent>
          </Popover>
        )}
      </div>
    </>
  )
}

/** 累计曲线悬停只改变时点读数，整段统计始终使用完整冻结样本。 */
export function FactorPredictionCharts({
  plots,
  groupPlots,
  groupLoading,
  groupError,
  score,
  eventSummary,
  loading,
  error,
  method,
  context,
  dates: availableDates,
}: {
  plots?: Plot | null
  groupPlots?: Plot | null
  groupLoading: boolean
  groupError: Error | null
  score: FactorScore
  eventSummary?: EventSummary | null
  loading: boolean
  error: Error | null
  method: string
  context: FactorContext
  dates: string[]
}) {
  useLocale()
  const [overlays, setOverlays] = useState<string[]>([])
  const [scale, setScale] = useState<ChartScaleMode>('linear')
  const [hoveredDate, setHoveredDate] = useState<string | null>(null)
  const choices = [
    { key: 'rank_ic', label: msg('factor.rankIcByPeriod'), color: '#9333ea' },
    { key: 'ic', label: 'Pearson IC', color: '#f59e0b' },
  ] as const
  const [selectedWindow, setSelectedWindow] = useState<ChartWindow | null>(null)
  const [visibleTimeRange, setVisibleTimeRange] = useState<ChartTimeRange | null>(null)
  const [fitTrigger, setFitTrigger] = useState(0)
  const fullSeries = useMemo(() => plots?.series ?? [], [plots])
  const dates = useMemo(
    () => (availableDates.length ? availableDates : fullSeries.map((row) => row.date)),
    [fullSeries, availableDates],
  )
  const resolution = inferResolution(dates)
  const window = useMemo(
    () => resolveChartWindow(selectedWindow, dates, 'research', 'data_anchored', resolution),
    [selectedWindow, dates, resolution],
  )
  const event = method === 'event_path'
  const partial = window !== null && window.preset !== 'all'
  const windowDates = useMemo(() => dates.filter((date) => inChartWindow(date, window)), [dates, window])
  const options = {
    ...factorOptions(context),

    start: windowDates[0],
    end: windowDates.length
      ? new Date((toEpochSec(windowDates.at(-1)!) + (resolution === 'day' ? 86400 : 1)) * 1000)
          .toISOString()
          .slice(0, resolution === 'day' ? 10 : undefined)
      : undefined,
  }
  const inScope = partial && windowDates.length > 0
  const scoped = useQuery(predictionQuery(context, 'prediction_series', !event && inScope, options))
  const scopedGroups = useQuery(predictionQuery(context, 'prediction_groups', !event && inScope, options))
  const scopedEvents = useQuery({
    queryKey: ['factor-window', context.runId, context.scope, options],
    queryFn: ({ signal }) =>
      api.factorView(context.runId, 'events', { ...options, limit: 1 }, signal, context.scope),
    enabled: event && inScope,
    retry: false,
    staleTime: Infinity,
  })
  const scopedSeries = useMemo(
    () => (partial ? (scoped.data?.plots?.series ?? []) : fullSeries),
    [partial, scoped.data, fullSeries],
  )
  const cumulative = useMemo(
    () =>
      window
        ? sliceAndRebaseSeries(
            [
              {
                id: 'rank_ic',
                valueKind: 'additive',
                initialBase: 0,
                data: scopedSeries.map((row) => ({
                  date: row.date,
                  value: row.cumulative_rank_ic ?? null,
                })),
              },
            ],
            window,
          ).series[0].data
        : [],
    [scopedSeries, window],
  )
  const series = scopedSeries
    .filter((row) => inChartWindow(row.date, window))
    .map((row, index) => ({
      ...row,
      cumulative_rank_ic: cumulative[index]?.value ?? null,
    }))
  const current = hoveredDate
    ? series.find((row) => toEpochSec(row.date) === toEpochSec(hoveredDate))
    : [...series].reverse().find((row) => row.rank_ic != null || row.ic != null)
  const hasRolling = series.some((row) => row.rolling_20_rank_ic != null)
  const active = event ? scopedEvents : scoped
  const scopedLoading = partial ? active.isFetching : loading
  const eventError = partial ? active.error : error
  const groupsError = partial ? scopedGroups.error : groupError
  const groupsLoading = partial ? scopedGroups.isFetching : groupLoading
  const displayedEvent = partial ? scopedEvents.data?.event_summary : eventSummary
  const eventTimeline = useMemo(() => {
    const timeline = displayedEvent?.timeline ?? []
    let cursor = 0
    let count = 0
    const points = []
    for (const date of windowDates) {
      while (cursor < timeline.length && timeline[cursor].date <= date) {
        count = timeline[cursor].cumulative_event_count
        cursor += 1
      }
      points.push({ date, value: count })
    }
    return points
  }, [displayedEvent?.timeline, windowDates])
  const chartLoading = (label: string, minHeight = 260) => (
    <div className="relative flex flex-1 items-center justify-center" style={{ minHeight }} aria-busy="true">
      <Skeleton className="absolute inset-0 rounded-none opacity-40" />
      <div className="relative">
        <LoadingState>{label}</LoadingState>
      </div>
    </div>
  )
  const displayedPlots = partial ? scopedGroups.data?.plots : groupPlots
  const groups = displayedPlots?.groups ?? []
  const portfolio = displayedPlots?.portfolio
  const [afterFees, setAfterFees] = useState(false)
  const groupName = (n: number) =>
    n === 1
      ? msg('factor.lowestGroupQ1')
      : n === groups.length
        ? msg('factor.highestGroupQ', { v0: n })
        : `Q${n}`
  const lines = Array.from(new Set(portfolio?.paths.map((p) => p.group))).map((id) => ({
    name: id === 'spread' ? msg('factor.highMinusLow5050') : groupName(Number(id)),
    color:
      id === 'spread'
        ? '#9460cc'
        : `hsl(${Math.round(24 + (192 * (Number(id) - 1)) / Math.max(groups.length - 1, 1))}, 70%, 45%)`,
    dashed: id === 'spread',
    lastValueVisible: false,
    priceLineVisible: false,
    data: (portfolio?.paths ?? [])
      .filter((p) => p.group === id)
      .map((p) => ({ date: p.date, value: afterFees && portfolio?.mean_turnover != null ? p.net : p.gross })),
  }))
  const canLog =
    lines.length > 0 && lines.every((line) => line.data.every((p) => p.value != null && p.value > 0))
  const sync = {
    resolution,
    window,
    visibleTimeRange,
    fitTrigger,
    hoveredDate,
    syncTimeline: windowDates,
    rightPriceScaleWidth: 62,
    onVisibleTimeRangeChange: setVisibleTimeRange,
    onHoverDate: setHoveredDate,
    fixLeftEdge: true,
  }
  const rangeBar = (
    <TimeRangeBar
      bounds={seriesBounds(dates)}
      window={window}
      context="research"
      mode="data_anchored"
      resolution={resolution}
      zoomed={visibleTimeRange !== null}
      onResetView={() => {
        setVisibleTimeRange(null)
        setFitTrigger((value) => value + 1)
      }}
      onChange={(value) => {
        setSelectedWindow(value)
        setHoveredDate(null)
        setVisibleTimeRange(null)
        setFitTrigger((count) => count + 1)
      }}
    />
  )
  const rangeTitle = partial
    ? msg('factor.byTriggerDateSelectedYearsRangeTo', {
        v0: windowDates[0]?.slice(0, 10) ?? '—',
        v1: windowDates.at(-1)?.slice(0, 10) ?? '—',
        v2: formatNumber(displayedEvent?.event_count, 0),
      })
    : msg('factor.fullSegmentEvents', {
        v0: segmentLabels[score.segment],
        v1: formatNumber(score.event_count, 0),
      })
  return (
    <div className="cockpit-matrix factor-matrix divide-y border" data-testid="factor-workbench">
      {event ? (
        <>
          <MatrixRow
            label="event"
            chart={
              <>
                <div className="cockpit-pane-header">
                  <h3 className="text-sm font-medium">
                    {msg('factor.meanReturnPathOfMaturedEvents')}
                    {!!displayedEvent?.path.length && !displayedEvent.benchmark_path.length && (
                      <span className="ml-2 text-xs font-normal text-muted-foreground">
                        {msg('factor.benchmarkPathNotRecorded')}
                      </span>
                    )}
                  </h3>
                  {rangeBar}
                </div>
                {eventError ? (
                  <QueryError
                    error={eventError}
                    label={
                      eventError instanceof ApiError
                        ? partial
                          ? msg('factor.failedToLoadSelectedEventChart')
                          : msg('factor.failedToLoadFullEventChart')
                        : undefined
                    }
                  />
                ) : scopedLoading ? (
                  chartLoading(msg('factor.loadingEventPaths'))
                ) : displayedEvent?.path.length ? (
                  <FactorEventChart summary={displayedEvent} showSummary={false} fillHeight />
                ) : (
                  <EmptyState>
                    {!windowDates.length
                      ? msg('factor.noObservationDatesInSelection')
                      : displayedEvent?.event_count === 0
                        ? msg('factor.noMaturedEventsInRange')
                        : msg('factor.eventPathsMissing')}
                  </EmptyState>
                )}
              </>
            }
            analysis={
              <>
                <h3 className="cockpit-pane-header text-xs font-medium">{rangeTitle}</h3>
                {displayedEvent && !eventError && <EventStatistics summary={displayedEvent} />}
              </>
            }
          />
          {!eventError && !!displayedEvent?.event_count && (
            <MatrixRow
              label="event-frequency"
              chart={
                <>
                  <h3 className="cockpit-pane-header text-sm font-medium">
                    {msg('factor.cumulativeByTriggerDateMaturedEvents')}
                  </h3>
                  {displayedEvent.timeline.length ? (
                    <TradingChart
                      fillHeight
                      minHeight={235}
                      resolution="day"
                      showScaleControl={false}
                      zeroLine
                      fixLeftEdge
                      showLegend={false}
                      series={[
                        {
                          name: msg('factor.cumulativeTriggers'),
                          color: '#2563eb',
                          precision: 0,
                          data: eventTimeline,
                        },
                      ]}
                    />
                  ) : (
                    <EmptyState>{msg('factor.triggerDatesMissing')}</EmptyState>
                  )}
                </>
              }
              analysis={
                <>
                  <h3 className="cockpit-pane-header text-sm font-medium">
                    {msg('factor.eventsAndBenchmark')}
                  </h3>
                  <DescriptionTable
                    rows={[
                      [msg('factor.currentSegment'), segmentLabels[score.segment] ?? score.segment],
                      [msg('factor.segmentTriggers'), formatNumber(score.trigger_count, 0)],
                      [
                        msg('factor.segmentUnconditionalMeanReturn'),
                        formatPercent(
                          score.baseline_mean_return == null ? null : score.baseline_mean_return * 100,
                        ),
                      ],
                      [
                        msg('factor.segmentExcessVsBenchmark'),
                        formatPercent(
                          score.mean_excess_return == null ? null : score.mean_excess_return * 100,
                        ),
                      ],
                    ]}
                  />
                </>
              }
            />
          )}
        </>
      ) : (
        <>
          <MatrixRow
            label="groups"
            chart={
              <>
                <div className="cockpit-pane-header">
                  <h3 className="shrink-0 text-sm font-medium">{msg('terms.quantileCumulativeNav')}</h3>
                  {rangeBar}
                  {portfolio && portfolio.mean_turnover != null && (
                    <label
                      className="flex shrink-0 items-center gap-1.5 text-xs"
                      title={msg('factor.feesAndSlippageBps', {
                        v0: portfolio.commission_bps,
                        v1: portfolio.slippage_bps,
                      })}
                    >
                      <Checkbox checked={afterFees} onCheckedChange={(v) => setAfterFees(v === true)} />
                      {msg('factor.estimatedAfterCosts')}
                    </label>
                  )}
                  {canLog && <ScaleModeControl value={scale} onChange={setScale} />}
                </div>
                {groupsError ? (
                  <QueryError error={groupsError} />
                ) : groupsLoading ? (
                  chartLoading(msg('factor.loadingQuantileNav'))
                ) : portfolio && lines.length ? (
                  <div className="flex min-h-0 flex-1 flex-col px-2 py-1">
                    <TradingChart
                      {...sync}
                      series={lines}
                      fillHeight
                      minHeight={235}
                      scaleMode={canLog ? scale : 'linear'}
                    />
                    <div className="flex flex-wrap justify-between gap-1 px-1 text-xs text-muted-foreground">
                      <span>
                        {msg('factor.rebalanceEveryPeriods', { v0: portfolio.stride, v1: ' ' })}
                        {portfolio.mean_turnover == null
                          ? msg('factor.turnoverOrRatesMissingGrossNavOnly')
                          : afterFees
                            ? msg('factor.feesSlippageBps', {
                                v0: portfolio.commission_bps,
                                v1: portfolio.slippage_bps,
                              })
                            : msg('terms.gross')}
                      </span>
                      {!!portfolio.missing_dates.length && (
                        <Popover>
                          <PopoverTrigger>
                            {msg('factor.missingPeriods', { v0: portfolio.missing_dates.length })}
                          </PopoverTrigger>
                          <PopoverContent className="max-h-60 overflow-auto text-xs">
                            {msg('factor.compoundingStopsAtInternalGaps', {
                              v0: portfolio.missing_dates.join('、'),
                            })}
                          </PopoverContent>
                        </Popover>
                      )}
                    </div>
                  </div>
                ) : (
                  <EmptyState>{msg('factor.noCompleteQuantileNavForThisSegment')}</EmptyState>
                )}
              </>
            }
            analysis={
              displayedPlots && groups.length ? (
                <GroupSummary plots={displayedPlots} />
              ) : groupsLoading ? (
                chartLoading(msg('factor.loadingGroupReturns'))
              ) : (
                !groupsError && <EmptyState>{msg('factor.noValidGroups')}</EmptyState>
              )
            }
          />
          <MatrixRow
            label="correlation"
            chart={
              <>
                <div className="cockpit-pane-header">
                  <h3 className="text-sm font-medium">{msg('factor.cumulativeRankIc')}</h3>
                  <span className="text-xs text-teal-600 dark:text-teal-400">
                    {hasRolling
                      ? msg('factor.below20PeriodRollingMean')
                      : scopedLoading
                        ? null
                        : msg('factor.noValid20PeriodRollingMean')}
                  </span>
                  <div className="flex gap-2">
                    {choices.map((choice) => (
                      <label key={choice.key} className="flex items-center gap-1 text-xs">
                        <Checkbox
                          checked={overlays.includes(choice.key)}
                          onCheckedChange={(checked) =>
                            setOverlays((previous) =>
                              checked
                                ? [...previous, choice.key]
                                : previous.filter((key) => key !== choice.key),
                            )
                          }
                        />
                        {choice.label}
                      </label>
                    ))}
                  </div>
                </div>
                {eventError ? (
                  <QueryError error={eventError} />
                ) : scopedLoading ? (
                  chartLoading(msg('factor.loadingPredictionCurves'))
                ) : series.length ? (
                  <div className="flex min-h-0 flex-1 flex-col px-2 py-1">
                    <TradingChart
                      {...sync}
                      fillHeight
                      minHeight={300}
                      zeroLine
                      showLegend={false}
                      scaleMargins={{ top: 0.09, bottom: 0.09 }}
                      series={[
                        {
                          name: msg('factor.cumulativeRankIc'),
                          color: '#2563eb',
                          precision: 3,
                          lastValueVisible: false,
                          priceLineVisible: false,
                          data: series.map((row) => ({
                            date: row.date,
                            value: row.cumulative_rank_ic ?? null,
                          })),
                        },
                        ...(hasRolling
                          ? [
                              {
                                name: msg('factor.20PeriodRollingMean'),
                                color: '#0f9f75',
                                lowerPane: true,
                                lastValueVisible: false,
                                priceLineVisible: false,
                                data: series.map((row) => ({
                                  date: row.date,
                                  value: row.rolling_20_rank_ic ?? null,
                                })),
                              },
                            ]
                          : []),
                        ...choices
                          .filter((choice) => overlays.includes(choice.key))
                          .map((choice) => ({
                            id: choice.key,
                            name: choice.label,
                            color: choice.color,
                            lowerPane: true,
                            lastValueVisible: false,
                            priceLineVisible: false,
                            data: series.map((row) => ({ date: row.date, value: row[choice.key] ?? null })),
                          })),
                      ]}
                    />
                  </div>
                ) : (
                  !eventError && <EmptyState>{msg('factor.noValidPredictionCurveForThisSegment')}</EmptyState>
                )}
              </>
            }
            analysis={
              <>
                <h3 className="cockpit-pane-header text-sm font-medium">{msg('factor.snapshot')}</h3>
                <div data-testid="factor-point-snapshot">
                  {scopedLoading ? (
                    chartLoading(msg('factor.loadingSnapshot'), 130)
                  ) : (
                    <DescriptionTable
                      rows={[
                        [msg('common.date'), current?.date ?? '—'],
                        [msg('factor.cumulativeRankIc'), formatNumber(current?.cumulative_rank_ic, 4)],
                        [msg('factor.currentRankIc'), formatNumber(current?.rank_ic, 4)],
                        [msg('factor.20PeriodRollingMean'), formatNumber(current?.rolling_20_rank_ic, 4)],
                        [msg('factor.currentPearsonIc'), formatNumber(current?.ic, 4)],
                      ]}
                    />
                  )}
                </div>
                <h3 className="cockpit-pane-header border-t text-sm font-medium">
                  {msg('factor.frozenSegmentStatistics', { v0: segmentLabels[score.segment] })}
                </h3>
                <DescriptionTable
                  rows={[
                    [msg('factor.meanIc'), formatNumber(score.mean_ic, 4)],
                    ['ICIR', formatNumber(score.icir, 4)],
                    [
                      msg('factor.icDirectionalConsistency'),
                      formatPercent(score.ic_win_rate == null ? null : score.ic_win_rate * 100),
                    ],
                    [
                      msg('factor.validTotalPeriods'),
                      formatNumber(score.period_count, 0) + ' / ' + formatNumber(score.period_total, 0),
                    ],
                    [
                      msg('factor.invalidCellShare'),
                      formatPercent(score.value_coverage == null ? null : (1 - score.value_coverage) * 100),
                    ],
                  ]}
                />
              </>
            }
          />
        </>
      )}
    </div>
  )
}
