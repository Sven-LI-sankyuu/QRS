/** 因子工作台将完整样本曲线、时点事实与分组明细按行对齐。 */
import { lazy, Suspense, useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { TimeRangeBar } from '@/components/time-range-bar'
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
import { useAppearance } from '@/components/themes/theme-provider'
import { marketChangeClass, readMarketPalette } from '@/lib/market-colors'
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
          {segmentLabels[score.segment]}全段 · {formatNumber(score.event_count, 0)} 次 · 按触发日归组，仅含最终到期事件
        </h3>
        <MetricStrip
          items={[
            { label: '已到期事件数', value: formatNumber(score.event_count, 0) },
            {
              label: '平均事件收益',
              value: percent(score.mean_forward_return),
              tone: tone(score.mean_forward_return),
            },
            { label: '事件收益中位数', value: percent(score.median_forward_return) },
            {
              label: '相对无条件均值',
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
  const retention =
    comparable && Math.abs(base) > 1e-6 && base * current >= 0
      ? formatPercent((100 * current) / base)
      : comparable
        ? `${formatNumber(base, 4)} → ${formatNumber(current, 4)}`
        : '无对照段'
  return (
    <div data-testid="factor-core-metrics">
      <MetricStrip
        items={[
          {
            label: 'Rank IC 均值',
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
            label: '顶底组收益差',
            value: formatPercent(
              score.top_minus_bottom_return == null ? null : score.top_minus_bottom_return * 100,
            ),
            title: score.reasons.top_minus_bottom_return,
            tone: tone(score.top_minus_bottom_return),
          },
          {
            label: '多空双边换手率',
            value:
              plots?.portfolio?.mean_turnover == null
                ? '无完整记录'
                : formatPercent(100 * plots.portfolio.mean_turnover),
          },
          {
            label: 'Rank IC 相对训练段',
            value: retention,
            title: comparable
              ? `训练 ${formatNumber(base, 4)}，当前 ${formatNumber(current, 4)}，差 ${formatNumber(current - base, 4)}`
              : undefined,
          },
          {
            label: 'Rank IC 方向一致率',
            value: formatPercent(score.rank_ic_win_rate == null ? null : score.rank_ic_win_rate * 100),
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
      <div className="flex min-w-0 flex-col p-4 xl:col-span-8" data-matrix-side="chart">
        {chart}
      </div>
      <div
        className="min-w-0 border-t p-4 xl:col-span-4 xl:border-t-0 [&_td:last-child]:font-mono [&_td:last-child]:tabular-nums"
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
            grid: { left: 70, right: 24, top: 24, bottom: 48 },
            tooltip: { trigger: 'axis', valueFormatter: (value: number) => formatPercent(value) },
            xAxis: { type: 'value', name: '相对交易期', minInterval: 1 },
            yAxis: { type: 'value', axisLabel: { formatter: '{value}%' } },
            legend: { show: summary.benchmark_path.length > 0 },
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
  const [overlays, setOverlays] = useState<string[]>(['rolling_20_rank_ic'])
  useAppearance()
  const palette = readMarketPalette()
  const [hoveredDate, setHoveredDate] = useState<string | null>(null)
  const choices = [
    { key: 'rank_ic', label: '逐期 Rank IC', color: '#9333ea' },
    { key: 'rolling_20_rank_ic', label: '20 期滚动均值', color: '#0f9f75' },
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
  const windowDates = dates.filter((date) => inChartWindow(date, window))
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
    : series.at(-1)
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
  const lines = Array.from(new Set(portfolio?.paths.map((p) => p.group))).map((id, i) => ({
    name: id === 'spread' ? '高减低（各半）' : groupName(Number(id)),
    color: id === 'spread' ? '#7c3aed' : ['#dc2626', '#ea580c', '#64748b', '#0891b2', '#16a34a'][i % 5],
    data: (portfolio?.paths ?? [])
      .filter((p) => p.group === id)
      .map((p) => ({ date: p.date, value: afterFees && portfolio?.mean_turnover != null ? p.net : p.gross })),
  }))
  return (
    <div className="divide-y border" data-testid="factor-workbench">
      <div className="px-4 py-2">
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
        {!event && <QueryError error={scoped.error} />}
      </div>
      {!event && portfolio && lines.length > 0 && (
        <div className="space-y-3 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
            <h3>分层累计净值 · 统计分组估算 · 每 {portfolio.stride} 期再平衡</h3>
            {portfolio.mean_turnover != null ? (
              <label className="flex items-center gap-2 text-xs">
                <Checkbox checked={afterFees} onCheckedChange={(v) => setAfterFees(v === true)} />
                扣手续费 {portfolio.commission_bps} 和滑点 {portfolio.slippage_bps} 基点
              </label>
            ) : (
              <span className="text-xs">缺少换手或费率记录，仅展示毛净值</span>
            )}
          </div>
          <TradingChart series={lines} height={260} showScaleControl />
          {!!portfolio.missing_dates.length && (
            <details className="text-xs text-muted-foreground">
              <summary>内部缺口处停止复利 · 缺失持有期数 {portfolio.missing_dates.length}</summary>
              {portfolio.missing_dates.join('、')}
            </details>
          )}
        </div>
      )}
      {event && eventError && (
        <div className="min-w-0 p-4 [overflow-wrap:anywhere]">
          <QueryError
            error={eventError}
            label={eventError instanceof ApiError
              ? (partial ? '所选区间事件图读取失败' : '全段事件图读取失败')
              : undefined}
          />
        </div>
      )}
      {event && !eventError && (
        <MatrixRow
          label="event-frequency"
          chart={
            <>
              <h3 className="mb-3 text-sm font-medium">按触发日累计 · 最终到期事件</h3>
              {scopedLoading ? (
                chartLoading('获取事件分布中…')
              ) : displayedEvent?.timeline.length ? (
                <TradingChart
                  fillHeight
                  minHeight={270}
                  resolution="day"
                  showScaleControl={false}
                  zeroLine
                  series={[
                    {
                      name: '累计触发数',
                      color: '#2563eb',
                      precision: 0,
                      data: eventTimeline,
                    },
                  ]}
                />
              ) : (
                <EmptyState>
                  {!windowDates.length
                    ? '所选区间没有观测日期。'
                    : displayedEvent?.event_count === 0
                      ? '当前范围内没有已到期事件。'
                      : '缺少事件触发日期记录。'}
                </EmptyState>
              )}
            </>
          }
          analysis={
            <>
              <h3 className="mb-3 text-sm font-medium">
                {partial
                  ? `按触发日 · 所选年份 / 区间 · ${windowDates[0]?.slice(0, 10) ?? '—'} 至 ${windowDates.at(-1)?.slice(0, 10) ?? '—'} · ${formatNumber(displayedEvent?.event_count, 0)} 次（最终到期）`
                  : `${segmentLabels[score.segment]}全段 · ${formatNumber(score.event_count, 0)} 次`}
              </h3>
              {partial ? (
                displayedEvent ? (
                  displayedEvent.event_count > 0 ? <EventStatistics summary={displayedEvent} /> : null
                ) : scopedLoading ? (
                  <LoadingState>读取区间统计中…</LoadingState>
                ) : (
                  <EmptyState>缺少区间统计。</EmptyState>
                )
              ) : (
                <DescriptionTable
                  rows={[
                    ['触发次数', formatNumber(score.trigger_count, 0)],
                    ['已到期事件数', formatNumber(score.event_count, 0)],
                    [
                      '平均事件收益',
                      formatPercent(
                        score.mean_forward_return == null ? null : score.mean_forward_return * 100,
                      ),
                    ],
                    [
                      '无条件平均收益',
                      formatPercent(
                        score.baseline_mean_return == null ? null : score.baseline_mean_return * 100,
                      ),
                    ],
                    ['当前样本段', segmentLabels[score.segment] ?? score.segment],
                  ]}
                />
              )}
            </>
          }
        />
      )}
      {!event && (
        <MatrixRow
          label="correlation"
          chart={
            <>
              <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
                <h3 className="text-sm font-medium">累计 Rank IC</h3>
                <span className="font-mono text-xs text-muted-foreground">{current?.date ?? '—'}</span>
              </div>
              <div className="mb-3 flex flex-wrap gap-3">
                {choices.map((choice) => (
                  <label key={choice.key} className="flex items-center gap-2 text-xs">
                    <Checkbox
                      checked={overlays.includes(choice.key)}
                      onCheckedChange={(checked) =>
                        setOverlays((previous) =>
                          checked ? [...previous, choice.key] : previous.filter((key) => key !== choice.key),
                        )
                      }
                    />
                    {choice.label}
                  </label>
                ))}
              </div>
              {loading ? (
                chartLoading('获取预测曲线中…', 270)
              ) : plots ? (
                <TradingChart
                  fillHeight
                  minHeight={270}
                  zeroLine
                  resolution={resolution}
                  window={window}
                  scaleMode="linear"
                  showScaleControl={false}
                  visibleTimeRange={visibleTimeRange}
                  onVisibleTimeRangeChange={setVisibleTimeRange}
                  fitTrigger={fitTrigger}
                  showLegend={false}
                  scaleMargins={{ top: 0.15, bottom: 0.15 }}
                  onHoverDate={setHoveredDate}
                  series={[
                    {
                      name: '累计 Rank IC',
                      color: '#2563eb',
                      precision: 2,
                      lastValueVisible: false,
                      priceLineVisible: false,
                      data: series.map((row) => ({
                        date: row.date,
                        value: row.cumulative_rank_ic ?? null,
                      })),
                    },
                    ...choices
                      .filter((choice) => overlays.includes(choice.key))
                      .map((choice) => ({
                        name: choice.label,
                        color: choice.color,
                        priceScaleId: 'left',
                        lastValueVisible: false,
                        priceLineVisible: false,
                        data: series.map((row) => ({
                          date: row.date,
                          value: row[choice.key] ?? null,
                        })),
                      })),
                  ]}
                />
              ) : (
                <EmptyState>当前冻结切片未声明横截面预测评价。</EmptyState>
              )}
              <QueryError error={error} />
            </>
          }
          analysis={
            <>
              <h3 className="mb-2 text-sm font-medium">时点快照</h3>
              <div data-testid="factor-point-snapshot">
                <DescriptionTable
                  rows={[
                    ['日期', current?.date ?? '—'],
                    [
                      '累计 Rank IC',
                      <span className={marketChangeClass(current?.cumulative_rank_ic)}>
                        {formatNumber(current?.cumulative_rank_ic, 4)}
                      </span>,
                    ],
                    [
                      '当期 Rank IC',
                      <span className={marketChangeClass(current?.rank_ic)}>
                        {formatNumber(current?.rank_ic, 4)}
                      </span>,
                    ],
                    [
                      '当期 Pearson IC',
                      <span className={marketChangeClass(current?.ic)}>{formatNumber(current?.ic, 4)}</span>,
                    ],
                  ]}
                />
              </div>
              <h3 className="mb-2 mt-4 text-sm font-medium">冻结分段 · 相关性与样本覆盖</h3>
              <DescriptionTable
                rows={[
                  [
                    'IC 均值',
                    <span className={marketChangeClass(score.mean_ic)}>
                      {formatNumber(score.mean_ic, 4)}
                    </span>,
                  ],
                  ['ICIR', formatNumber(score.icir, 4)],
                  [
                    'IC 方向一致率',
                    formatPercent(score.ic_win_rate == null ? null : score.ic_win_rate * 100),
                  ],
                  [
                    '有效期数／总期数',
                    `${formatNumber(score.period_count, 0)} / ${formatNumber(score.period_total, 0)}`,
                  ],
                  [
                    '无效格占比',
                    formatPercent(score.value_coverage == null ? null : (1 - score.value_coverage) * 100),
                  ],
                  ['当前样本段', segmentLabels[score.segment] ?? score.segment],
                ]}
              />
            </>
          }
        />
      )}
      {!event && displayedPlots?.calendar && (
        <div className="p-4">
          <h3 className="mb-2 text-sm">年度 Rank IC · 有效期数 / 总期数</h3>
          <div className="flex flex-wrap gap-3">
            {displayedPlots.calendar
              .filter((row) => /^\d{4}$/.test(row.period))
              .map((row) => (
                <div className="min-w-36 text-xs" key={row.period}>
                  {row.period} {row.partial && '仅覆盖部分年度'} · {row.count}/{row.total}
                  <div className={marketChangeClass(row.rank_ic)}>
                    {formatNumber(row.rank_ic, 4)}
                    <div
                      className="mt-1 h-1 bg-current"
                      style={{ width: `${Math.min(100, Math.abs(row.rank_ic ?? 0) * 100)}%` }}
                    />
                  </div>
                </div>
              ))}
          </div>
          <details className="mt-3 text-xs">
            <summary>年度、季度与市场状态</summary>
            <Table>
              <TableHeader>
                <TableRow>
                  {['期间', '样本数', 'IC', 'Rank IC', '方向一致率', '高低组收益差'].map((k) => (
                    <TableHead key={k}>{k}</TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {displayedPlots.calendar.map((row) => (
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
          </details>
        </div>
      )}
      {(!event || (!eventError && !!displayedEvent?.event_count)) && (
        <MatrixRow
          label={event ? 'event' : 'groups'}
          chart={
            <>
              <div className="mb-3 flex items-center justify-between gap-3">
                <h3 className="text-sm font-medium">{event ? '最终到期事件平均收益路径 · 按触发日归组' : '分组平均未来收益'}</h3>
                {!event && (
                  <span className="font-mono text-xs text-muted-foreground">
                    {loading ? '—' : `${groups.length} 组`}
                  </span>
                )}
              </div>
              {scopedLoading ? (
                chartLoading(event ? '获取事件路径中…' : '获取分组收益中…')
              ) : event && displayedEvent ? (
                <FactorEventChart summary={displayedEvent} showSummary={false} fillHeight />
              ) : groups.length > 0 ? (
                <Suspense fallback={chartLoading('获取分组收益中…')}>
                  <FactorEChart
                    label="分组平均未来收益"
                    fillHeight
                    minHeight={260}
                    option={{
                      grid: { left: 68, right: 18, top: 20, bottom: 36 },
                      tooltip: { trigger: 'axis' },
                      xAxis: { type: 'category', data: groups.map((row) => groupName(row.quantile)) },
                      yAxis: { type: 'value', axisLabel: { formatter: '{value}%' } },
                      series: [
                        {
                          type: 'bar',
                          name: '平均未来收益（%）',
                          data: groups.map((row) => ({
                            value: row.mean_return * 100,
                            name: `${row.period_count} 期 / ${row.sample_count} 标的格`,
                            itemStyle: {
                              color:
                                row.mean_return < 0
                                  ? palette.down
                                  : row.mean_return > 0
                                    ? palette.up
                                    : undefined,
                            },
                          })),
                        },
                      ],
                    }}
                  />
                </Suspense>
              ) : (
                <EmptyState>当前切片没有有效分组或事件样本。</EmptyState>
              )}
            </>
          }
          analysis={
            event ? (
              displayedEvent ? (
                <EventStatistics summary={displayedEvent} />
              ) : (
                <EmptyState>尚无事件统计。</EmptyState>
              )
            ) : (
              <>
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>分组</TableHead>
                      <TableHead className="text-right">平均未来收益</TableHead>
                      <TableHead className="text-right">有效样本格数</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {groups.map((group) => (
                      <TableRow key={group.quantile}>
                        <TableCell>{groupName(group.quantile)}</TableCell>
                        <TableCell
                          className={`text-right font-mono tabular-nums ${
                            group.mean_return < 0
                              ? 'text-market-down'
                              : group.mean_return > 0
                                ? 'text-market-up'
                                : ''
                          }`}
                        >
                          {formatPercent(group.mean_return * 100)}
                        </TableCell>
                        <TableCell className="text-right font-mono tabular-nums">
                          {formatNumber(group.sample_count, 0)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
                <div className="mt-3 border-t pt-2">
                  <DescriptionTable
                    rows={[
                      [
                        '预设多头组均值',
                        <span className={marketChangeClass(displayedPlots?.long_group_mean)}>
                          {formatPercent(
                            displayedPlots?.long_group_mean == null
                              ? null
                              : displayedPlots.long_group_mean * 100,
                          )}
                        </span>,
                      ],
                      [
                        '预设空头组均值',
                        <span className={marketChangeClass(displayedPlots?.short_group_mean)}>
                          {formatPercent(
                            displayedPlots?.short_group_mean == null
                              ? null
                              : displayedPlots.short_group_mean * 100,
                          )}
                        </span>,
                      ],
                      ['分组单调性', formatNumber(displayedPlots?.monotonicity, 4)],
                    ]}
                  />
                </div>
              </>
            )
          }
        />
      )}
    </div>
  )
}
