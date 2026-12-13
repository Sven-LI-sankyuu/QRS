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
import { factorOptions, segmentLabels, type FactorContext, type FactorScore } from '@/lib/factor-report'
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
  if (score.method === 'event_path') {
    const percent = (value: number | null | undefined) => formatPercent(value == null ? null : value * 100)
    return (
      <div data-testid="factor-core-metrics">
        <h3 className="mb-2 text-sm font-medium">
          {segmentLabels[score.segment]}全段 · {formatNumber(score.event_count, 0)} 次 ·
          按触发日归组，仅含最终到期事件
        </h3>
        <MetricStrip
          compact
          items={[
            { label: '已到期事件数', value: formatNumber(score.event_count, 0) },
            {
              label: '平均事件收益',
              value: percent(score.mean_forward_return),
              tone: tone(score.mean_forward_return),
            },
            { label: '事件收益中位数', value: percent(score.median_forward_return) },
            {
              label: '相对基准超额',
              value: percent(score.mean_excess_return),
              tone: tone(score.mean_excess_return),
            },
            { label: '正收益比例', value: percent(score.positive_return_fraction) },
            {
              label: '有效覆盖率',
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
            label: '高低组收益差',
            value: formatPercent(
              score.top_minus_bottom_return == null ? null : score.top_minus_bottom_return * 100,
            ),
            title: score.reasons.top_minus_bottom_return,
            tone: tone(score.top_minus_bottom_return),
          },
          {
            label: '多空双边换手',
            value:
              plots === undefined
                ? '—'
                : plots?.portfolio?.mean_turnover == null
                  ? '无完整记录'
                  : formatPercent(100 * plots.portfolio.mean_turnover),
          },
          {
            label:
              delta == null
                ? '样本外对照'
                : '样本外对照 · 差 ' + (delta > 0 ? '+' : '') + formatNumber(delta, 4),
            value: (
              <span className="block whitespace-nowrap text-[13px] leading-7">
                {comparable
                  ? formatNumber(base, 4) + ' → ' + formatNumber(current, 4)
                  : score.segment === 'training'
                    ? '当前为训练段'
                    : '无分段对照'}
              </span>
            ),
            title: comparable ? '训练 → ' + segmentLabels[score.segment] : undefined,
          },
          {
            label: '有效覆盖率',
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
  return (
    <div className={fillHeight ? 'flex flex-1 flex-col' : 'space-y-4'}>
      {showSummary && <EventStatistics summary={summary} />}
      <Suspense fallback={<LoadingState>正在加载事件路径…</LoadingState>}>
        <FactorEChart
          label="事件窗口平均收益路径"
          fillHeight={fillHeight}
          minHeight={260}
          option={{
            grid: { left: 52, right: 18, top: 42, bottom: 40 },
            tooltip: {
              trigger: 'axis',
              valueFormatter: (value: number | number[]) =>
                formatPercent(Array.isArray(value) ? value[1] : value),
            },
            xAxis: { type: 'value', name: '相对交易期', nameLocation: 'middle', nameGap: 24, minInterval: 1 },
            yAxis: { type: 'value', axisLabel: { formatter: '{value}%' } },
            legend: { show: summary.benchmark_path.length > 0, top: 4, bottom: 'auto' },
            series: [
              ...(summary.benchmark_path.length
                ? [
                    {
                      type: 'line',
                      name: '同期无条件基准',
                      showSymbol: false,
                      data: summary.benchmark_path.map((p) => [p.relative_period, p.mean_path_return * 100]),
                      lineStyle: { type: 'dashed' },
                      color: '#94a3b8',
                    },
                  ]
                : []),
              {
                type: 'line',
                name: '平均路径收益',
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
  return (
    <DescriptionTable
      rows={[
        ['事件数', formatNumber(summary.event_count, 0)],
        [
          '平均事件收益',
          formatPercent(summary.mean_forward_return == null ? null : summary.mean_forward_return * 100),
        ],
        [
          '事件收益中位数',
          formatPercent(summary.median_forward_return == null ? null : summary.median_forward_return * 100),
        ],
        [
          '正收益比例',
          formatPercent(
            summary.positive_return_fraction == null ? null : summary.positive_return_fraction * 100,
          ),
        ],
        ['触发格数', formatNumber(summary.trigger_grid_count, 0)],
        ['全段可观察格数', formatNumber(summary.observable_count, 0)],
        ['重叠规则', summary.overlap_policy === 'keep_each_event' ? '逐次保留' : summary.overlap_policy],
      ]}
    />
  )
}

/** 分组按收益正负从零轴向两边延伸，年度色块可打开完整季度和状态明细。 */
function GroupSummary({ plots }: { plots: Plot }) {
  const groups = plots.groups
  const maximum = Math.max(...groups.map((item) => Math.abs(item.mean_return)), 0)
  const spread = groups.length > 1 ? groups.at(-1)!.mean_return - groups[0].mean_return : null
  const years = plots.calendar?.filter((row) => /^\d{4}$/.test(row.period)) ?? []
  return (
    <>
      <h3 className="cockpit-pane-header text-sm font-medium">分组平均未来收益</h3>
      <div className="space-y-2 px-3 py-2 text-xs">
        <div className="grid grid-cols-[2rem_1fr_4rem_4rem] items-center gap-y-2 text-right tabular-nums">
          <span className="text-left text-muted-foreground">组别</span>
          <span />
          <span className="text-muted-foreground">均收益</span>
          <span className="text-muted-foreground">有效格数</span>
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
            多空差（高−低） <b className="font-mono">{formatPercent(spread == null ? null : spread * 100)}</b>
          </span>
          <span>
            分组单调性 <b className="font-mono">{formatNumber(plots.monotonicity, 4)}</b>
          </span>
        </div>
        {plots.long_group_mean != null && plots.short_group_mean != null && (
          <div className="flex justify-between text-muted-foreground">
            <span>预设多头 {formatPercent(plots.long_group_mean * 100)}</span>
            <span>预设空头 {formatPercent(plots.short_group_mean * 100)}</span>
          </div>
        )}
        {!!plots.calendar?.length && (
          <Popover>
            <PopoverTrigger className="block w-full border-t pt-2 text-left">
              <span className="flex justify-between font-medium">
                <span>年度 Rank IC · 有效期数</span>
                <span className="text-primary">季度与市场状态 ›</span>
              </span>
              <span className="mt-2 flex flex-wrap gap-1.5">
                {years.map((row) => (
                  <span
                    key={row.period}
                    title={row.partial ? '仅覆盖部分年度' : row.period}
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
              <h4 className="text-sm font-medium">年度、季度与市场状态</h4>
              <Table>
                <TableHeader>
                  <TableRow>
                    {['期间', '样本数', 'IC', 'Rank IC', '方向一致率', '高低组收益差'].map((k) => (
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
  score,
  eventSummary,
  loading,
  error,
  method,
  context,
  dates: availableDates,
}: {
  plots?: Plot | null
  score: FactorScore
  eventSummary?: EventSummary | null
  loading: boolean
  error: Error | null
  method: string
  context: FactorContext
  dates: string[]
}) {
  const [overlays, setOverlays] = useState<string[]>([])
  const [scale, setScale] = useState<ChartScaleMode>('linear')
  const [hoveredDate, setHoveredDate] = useState<string | null>(null)
  const choices = [
    { key: 'rank_ic', label: '逐期 Rank IC', color: '#9333ea' },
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
    ...(event ? { limit: 1 } : { method: 'prediction' }),
    start: windowDates[0],
    end: windowDates.length
      ? new Date((toEpochSec(windowDates.at(-1)!) + (resolution === 'day' ? 86400 : 1)) * 1000)
          .toISOString()
          .slice(0, resolution === 'day' ? 10 : undefined)
      : undefined,
  }
  const scoped = useQuery({
    queryKey: ['factor-window', context.runId, context.scope, options],
    queryFn: ({ signal }) =>
      api.factorView(context.runId, event ? 'events' : 'plots', options, signal, context.scope),
    enabled: partial && windowDates.length > 0,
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
  const scopedLoading = partial ? windowDates.length > 0 && scoped.isPending : loading
  const eventError = partial ? scoped.error : error
  const displayedEvent = partial ? scoped.data?.event_summary : eventSummary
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
  const displayedPlots = partial ? scoped.data?.plots : plots
  const groups = displayedPlots?.groups ?? []
  const portfolio = displayedPlots?.portfolio
  const [afterFees, setAfterFees] = useState(false)
  const groupName = (n: number) =>
    n === 1 ? '最低组（Q1）' : n === groups.length ? `最高组（Q${n}）` : `Q${n}`
  const lines = Array.from(new Set(portfolio?.paths.map((p) => p.group))).map((id) => ({
    name: id === 'spread' ? '高减低（各半）' : groupName(Number(id)),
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
    ? `按触发日 · 所选年份 / 区间 · ${windowDates[0]?.slice(0, 10) ?? '—'} 至 ${windowDates.at(-1)?.slice(0, 10) ?? '—'} · ${formatNumber(displayedEvent?.event_count, 0)} 次（最终到期）`
    : `${segmentLabels[score.segment]}全段 · ${formatNumber(score.event_count, 0)} 次`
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
                    最终到期事件平均收益路径
                    {!!displayedEvent?.path.length && !displayedEvent.benchmark_path.length && (
                      <span className="ml-2 text-xs font-normal text-muted-foreground">未记录基准路径</span>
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
                          ? '所选区间事件图读取失败'
                          : '全段事件图读取失败'
                        : undefined
                    }
                  />
                ) : scopedLoading ? (
                  chartLoading('获取事件路径中…')
                ) : displayedEvent?.path.length ? (
                  <FactorEventChart summary={displayedEvent} showSummary={false} fillHeight />
                ) : (
                  <EmptyState>
                    {!windowDates.length
                      ? '所选区间没有观测日期。'
                      : displayedEvent?.event_count === 0
                        ? '当前范围内没有已到期事件。'
                        : '缺少事件路径记录。'}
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
                  <h3 className="cockpit-pane-header text-sm font-medium">按触发日累计 · 最终到期事件</h3>
                  {displayedEvent.timeline.length ? (
                    <TradingChart
                      fillHeight
                      minHeight={235}
                      resolution="day"
                      showScaleControl={false}
                      zeroLine
                      fixLeftEdge
                      showLegend={false}
                      series={[{ name: '累计触发数', color: '#2563eb', precision: 0, data: eventTimeline }]}
                    />
                  ) : (
                    <EmptyState>缺少事件触发日期记录。</EmptyState>
                  )}
                </>
              }
              analysis={
                <>
                  <h3 className="cockpit-pane-header text-sm font-medium">事件与基准</h3>
                  <DescriptionTable
                    rows={[
                      ['当前样本段', segmentLabels[score.segment] ?? score.segment],
                      ['全段触发次数', formatNumber(score.trigger_count, 0)],
                      [
                        '全段无条件平均收益',
                        formatPercent(
                          score.baseline_mean_return == null ? null : score.baseline_mean_return * 100,
                        ),
                      ],
                      [
                        '全段相对基准超额',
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
                  <h3 className="shrink-0 text-sm font-medium">分层累计净值</h3>
                  {rangeBar}
                  {portfolio && portfolio.mean_turnover != null && (
                    <label
                      className="flex shrink-0 items-center gap-1.5 text-xs"
                      title={`手续费 ${portfolio.commission_bps} 和滑点 ${portfolio.slippage_bps} 基点`}
                    >
                      <Checkbox checked={afterFees} onCheckedChange={(v) => setAfterFees(v === true)} />
                      扣费估算
                    </label>
                  )}
                  {canLog && <ScaleModeControl value={scale} onChange={setScale} />}
                </div>
                {eventError ? (
                  <QueryError error={eventError} />
                ) : scopedLoading ? (
                  chartLoading('获取分层净值中…')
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
                        每 {portfolio.stride} 期再平衡 ·{' '}
                        {portfolio.mean_turnover == null
                          ? '缺少换手或费率记录，仅展示毛净值'
                          : afterFees
                            ? `手续费 ${portfolio.commission_bps} + 滑点 ${portfolio.slippage_bps} 基点`
                            : '扣费前'}
                      </span>
                      {!!portfolio.missing_dates.length && (
                        <Popover>
                          <PopoverTrigger>缺失 {portfolio.missing_dates.length} 期 ›</PopoverTrigger>
                          <PopoverContent className="max-h-60 overflow-auto text-xs">
                            内部缺口处停止复利 · {portfolio.missing_dates.join('、')}
                          </PopoverContent>
                        </Popover>
                      )}
                    </div>
                  </div>
                ) : (
                  <EmptyState>当前切片没有完整分层净值。</EmptyState>
                )}
              </>
            }
            analysis={
              displayedPlots && groups.length ? (
                <GroupSummary plots={displayedPlots} />
              ) : scopedLoading ? (
                chartLoading('获取分组收益中…')
              ) : (
                !eventError && <EmptyState>没有有效分组。</EmptyState>
              )
            }
          />
          <MatrixRow
            label="correlation"
            chart={
              <>
                <div className="cockpit-pane-header">
                  <h3 className="text-sm font-medium">累计 Rank IC</h3>
                  <span className="text-xs text-teal-600 dark:text-teal-400">
                    {hasRolling ? '下图 · 20 期滚动均值' : scopedLoading ? null : '20 期滚动均值暂无有效值'}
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
                {scopedLoading ? (
                  chartLoading('获取预测曲线中…')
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
                          name: '累计 Rank IC',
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
                                name: '20 期滚动均值',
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
                  !eventError && <EmptyState>当前切片没有有效预测曲线。</EmptyState>
                )}
              </>
            }
            analysis={
              <>
                <h3 className="cockpit-pane-header text-sm font-medium">时点快照</h3>
                <div data-testid="factor-point-snapshot">
                  {scopedLoading ? (
                    chartLoading('获取时点数据中…', 130)
                  ) : (
                    <DescriptionTable
                      rows={[
                        ['日期', current?.date ?? '—'],
                        ['累计 Rank IC', formatNumber(current?.cumulative_rank_ic, 4)],
                        ['当期 Rank IC', formatNumber(current?.rank_ic, 4)],
                        ['20 期滚动均值', formatNumber(current?.rolling_20_rank_ic, 4)],
                        ['当期 Pearson IC', formatNumber(current?.ic, 4)],
                      ]}
                    />
                  )}
                </div>
                <h3 className="cockpit-pane-header border-t text-sm font-medium">
                  冻结分段统计 · {segmentLabels[score.segment]}
                </h3>
                <DescriptionTable
                  rows={[
                    ['IC 均值', formatNumber(score.mean_ic, 4)],
                    ['ICIR', formatNumber(score.icir, 4)],
                    [
                      'IC 方向一致率',
                      formatPercent(score.ic_win_rate == null ? null : score.ic_win_rate * 100),
                    ],
                    [
                      '有效期数／总期数',
                      formatNumber(score.period_count, 0) + ' / ' + formatNumber(score.period_total, 0),
                    ],
                    [
                      '无效格占比',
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
