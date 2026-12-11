/** 回测与持续交易共用策略表现工作台：6 列核心指标与 3 行横纵对齐矩阵（收益/回撤/仓位与对应分析表）。 */
import { useCallback, useMemo, useState, type ReactNode } from 'react'
import { EmptyState, QueryError } from '@/components/domain'
import { TradingChart, type ChartSeries, type ChartTimeRange } from '@/components/trading-chart'
import { Skeleton } from '@/components/ui/skeleton'
import { Table, TableBody, TableCell, TableRow } from '@/components/ui/table'
import {
  formatMetric,
  formatNumber,
  formatPercent,
  metricDefinitions,
  type MetricKey,
} from '@/lib/format'
import type { MetricSummary } from '@/lib/schemas'
import { cn } from '@/lib/utils'
import { marketChangeClass, marketMetricClass } from '@/lib/market-colors'
import { TimeRangeBar, type ChartScaleMode } from '@/components/time-range-bar'
import {
  inferResolution,
  inChartWindow,
  resolveChartWindow,
  seriesBounds,
  sliceAndRebaseSeries,
  toEpochSec,
  withWindowBounds,
  type ChartWindow,
  type RangeContext,
  type RangeMode,
  type TimeResolution,
} from '@/lib/chart-window'

const SYNC_PRICE_SCALE_WIDTH = 84

export type HeadlineMetric = {
  key?: MetricKey
  label: string
  value: string
  tone?: 'positive' | 'negative' | 'neutral'
}

export type MetricGroupOverride = {
  title: string
  unit?: string
  rows: Array<[string, ReactNode]>
}

export type ChartSyncContext = {
  rightPriceScaleWidth: number
  syncLeftPriceScaleWidth: number
  onLeftPriceScaleWidthChange: (width: number) => void
  syncTimeline: readonly string[]
  visibleTimeRange: ChartTimeRange | null
  onVisibleTimeRangeChange: (range: ChartTimeRange | null) => void
  fitTrigger: number
  hoveredDate: string | null
  onHoverDate: (date: string | null) => void
  sidebarHost: HTMLElement | null
  footerHost: HTMLElement | null
  window: ChartWindow | null
  resolution: TimeResolution
}

export type AllocationPaneConfig = {
  title: string
  dates?: string[]
  loading?: boolean
  error?: Error | null
  summary?: string
  emptyMessage?: string
  render?: (sync: ChartSyncContext) => ReactNode
}

/** 格式化成对指标（如“总额 / 日均”），任一侧缺失时如实展示横线。 */
function formatPair(
  first: number | null | undefined,
  second: number | null | undefined,
  kind: 'percent' | 'number',
): string {
  const renderOne = (value: number | null | undefined) => {
    if (value == null || !Number.isFinite(value)) return '—'
    return kind === 'percent' ? formatPercent(value) : formatNumber(value)
  }
  const a = renderOne(first)
  const b = renderOne(second)
  if (a === '—' && b === '—') return '—'
  return `${a} / ${b}`
}

/** 悬停时只读取当日事实；未悬停时读取最近有效观测点。 */
function lookupPoint(
  series: ChartSeries,
  date: string | null,
): { date: string; value: number } | null {
  if (date) {
    const exact = series.data.find(
      (point) => toEpochSec(point.date) === toEpochSec(date) && point.value !== null,
    )
    return exact && exact.value !== null ? { date: exact.date, value: exact.value } : null
  }
  for (let index = series.data.length - 1; index >= 0; index -= 1) {
    const point = series.data[index]
    if (point.value !== null) return { date: point.date, value: point.value }
  }
  return null
}

/** 构造默认 6 项核心指标条，同时携带指标键供右侧细项去重。 */
function buildDefaultHeadlines(
  metrics: MetricSummary | null | undefined,
  visibleGroups: Array<'performance' | 'activity' | 'cost'> | undefined,
  labelOverrides: Partial<Record<MetricKey, string>> | undefined,
): HeadlineMetric[] {
  const performanceOnly =
    visibleGroups !== undefined &&
    !visibleGroups.includes('activity') &&
    !visibleGroups.includes('cost')

  const keys: Array<{ key: MetricKey; shortLabel: string; directional?: boolean }> = performanceOnly
    ? [
        { key: 'total_return', shortLabel: '累计收益率', directional: true },
        { key: 'annual_return', shortLabel: '年化收益率', directional: true },
        { key: 'sharpe_ratio', shortLabel: '夏普比率' },
        { key: 'max_ddpercent', shortLabel: '最大回撤', directional: true },
        { key: 'calmar_ratio', shortLabel: '卡玛比率' },
        { key: 'sortino_ratio', shortLabel: '索提诺比率' },
      ]
    : [
        { key: 'total_return', shortLabel: '累计收益率', directional: true },
        { key: 'annual_return', shortLabel: '年化收益率', directional: true },
        { key: 'sharpe_ratio', shortLabel: '夏普比率' },
        { key: 'max_ddpercent', shortLabel: '最大回撤', directional: true },
        { key: 'total_trade_count', shortLabel: '总成交笔数' },
        { key: 'transaction_cost_ratio_percent', shortLabel: '交易成本/初始资金' },
      ]

  return keys.map(({ key, shortLabel, directional }) => {
    const definition = metricDefinitions.find((item) => item.key === key)!
    const raw = metrics?.[key] as number | null | undefined
    const label = labelOverrides?.[key] ?? shortLabel
    const value = formatMetric(raw, definition.kind, metrics?.currency ?? null)
    const tone: HeadlineMetric['tone'] =
      directional && raw != null && Number.isFinite(raw)
        ? raw > 0
          ? 'positive'
          : raw < 0
            ? 'negative'
            : 'neutral'
        : 'neutral'
    return { key, label, value, tone }
  })
}

/** 独立面板骨架占位，防止三图分步加载时产生高度抖动。 */
function PaneLoading({ minHeight, label }: { minHeight: number; label: string }) {
  return (
    <div
      role="status"
      className="flex flex-1 flex-col justify-between gap-3 px-4 py-4"
      style={{ minHeight }}
    >
      <div className="flex items-center justify-between">
        <Skeleton className="h-3.5 w-28" />
        <span className="font-mono text-xs text-muted-foreground">{label}</span>
      </div>
      <div className="space-y-2.5">
        <Skeleton className="h-3 w-full opacity-40" />
        <Skeleton className="h-3 w-11/12 opacity-30" />
        <Skeleton className="h-3 w-4/5 opacity-25" />
      </div>
      <div className="flex justify-between gap-4">
        <Skeleton className="h-2.5 w-16 opacity-35" />
        <Skeleton className="h-2.5 w-16 opacity-35" />
        <Skeleton className="h-2.5 w-16 opacity-35" />
      </div>
    </div>
  )
}

/** 侧栏紧凑指标表，名称居左、数值右对齐等宽字体。 */
function CompactMetricRows({
  rows,
  emptyText,
}: {
  rows: Array<[string, ReactNode]>
  emptyText?: string
}) {
  if (!rows.length) {
    return <p className="py-4 text-xs text-muted-foreground">{emptyText ?? '暂无相关指标。'}</p>
  }
  return (
    <Table>
      <TableBody>
        {rows.map(([label, value]) => (
          <TableRow key={label} className="border-border/50 hover:bg-transparent">
            <TableCell className="w-[46%] py-1 pl-0 pr-2 align-top text-xs whitespace-normal text-muted-foreground">
              {label}
            </TableCell>
            <TableCell className="py-1 pl-2 pr-0 text-right align-top font-mono text-xs font-medium whitespace-normal break-words tabular-nums">
              {value}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

export function StrategyPerformance({
  metrics,
  headlineMetrics,
  extraReturnRows,
  frictionGroupOverride,
  returns: fullReturns,
  drawdowns: fullDrawdowns,
  returnsLoading = false,
  drawdownsLoading = false,
  returnsError = null,
  drawdownsError = null,
  allocation,
  controls,
  notes,
  intraday = false,
  showMetrics = true,
  availableOnlyMetrics = false,
  metricGroups,
  metricLabelOverrides,
  returnPercentage: fullReturnPercentage = true,
  returnLabel: fullReturnLabel = '累计收益率（Cumulative Return）',
  drawdownLabel: fullDrawdownLabel = '水下回撤',
  rangeContext = 'research',
  rangeMode = 'data_anchored',
  resolution: declaredResolution,
  syncLeftPriceScaleWidth = 0,
}: {
  metrics: MetricSummary | null | undefined
  headlineMetrics?: HeadlineMetric[]
  extraReturnRows?: Array<[string, ReactNode]>
  frictionGroupOverride?: MetricGroupOverride
  returns: ChartSeries[]
  drawdowns: ChartSeries[]
  returnsLoading?: boolean
  drawdownsLoading?: boolean
  returnsError?: Error | null
  drawdownsError?: Error | null
  allocation?: AllocationPaneConfig
  controls?: ReactNode
  notes?: ReactNode
  intraday?: boolean
  showMetrics?: boolean
  availableOnlyMetrics?: boolean
  metricGroups?: Array<'performance' | 'activity' | 'cost'>
  metricLabelOverrides?: Partial<Record<MetricKey, string>>
  returnPercentage?: boolean
  returnLabel?: string
  drawdownLabel?: string
  rangeContext?: RangeContext
  rangeMode?: RangeMode
  resolution?: TimeResolution
  syncLeftPriceScaleWidth?: number
}) {
  const [visibleTimeRange, setVisibleTimeRange] = useState<ChartTimeRange | null>(null)
  const [fitTrigger, setFitTrigger] = useState(0)
  const [hoveredDate, setHoveredDate] = useState<string | null>(null)
  const [allocationSidebarEl, setAllocationSidebarEl] = useState<HTMLDivElement | null>(null)
  const [allocationFooterEl, setAllocationFooterEl] = useState<HTMLDivElement | null>(null)
  const [selectedWindow, setSelectedWindow] = useState<ChartWindow | null>(null)
  const [scaleMode, setScaleMode] = useState<ChartScaleMode>('linear')
  const [measuredLeftPriceScaleWidth, setMeasuredLeftPriceScaleWidth] = useState(0)
  const effectiveLeftPriceScaleWidth = syncLeftPriceScaleWidth > 0
    ? Math.max(syncLeftPriceScaleWidth, measuredLeftPriceScaleWidth)
    : 0
  const dates = useMemo(
    () => {
      const observations = [
        ...fullReturns.flatMap((series) => series.data.map((point) => point.date)),
        ...fullDrawdowns.flatMap((series) => series.data.map((point) => point.date)),
        ...(allocation?.dates ?? []),
      ]
      return [...new Set(observations.map(toEpochSec))]
        .sort((a, b) => a - b)
        .map((second) => new Date(second * 1000).toISOString())
    },
    [fullReturns, fullDrawdowns, allocation?.dates],
  )
  const inferredResolution = inferResolution(dates)
  const resolution =
    declaredResolution ?? (intraday && inferredResolution === 'day' ? 'minute' : inferredResolution)
  const window = useMemo(
    () => resolveChartWindow(selectedWindow, dates, rangeContext, rangeMode, resolution),
    [selectedWindow, dates, rangeContext, rangeMode, resolution],
  )
  const syncTimeline = useMemo(() => {
    const boundaryDates = withWindowBounds([], window).map((point) => point.date)
    const observations = [...dates.filter((date) => inChartWindow(date, window)), ...boundaryDates]
    return [...new Set(observations.map(toEpochSec))]
      .sort((a, b) => a - b)
      .map((second) => {
        const iso = new Date(second * 1000).toISOString()
        return resolution === 'day' && second % 86400 === 0 ? iso.slice(0, 10) : iso
      })
  }, [dates, window, resolution])
  const windowed = useMemo(
    () =>
      window
        ? sliceAndRebaseSeries(
            fullReturns.map((series, index) => ({
              id: series.id ?? String(index),
              data: series.data,
              valueKind: fullReturnPercentage ? 'return_percent' : 'level',
              initialBase: 1,
              resolution:
                index === 0
                  ? resolution
                  : inferResolution(
                      series.data.map((point) => point.date),
                      series.resolution,
                    ),
            })),
            window,
          )
        : null,
    [fullReturns, fullReturnPercentage, resolution, window],
  )
  const partial = window !== null && window.preset !== 'all'
  const returns = useMemo(
    () =>
      partial && windowed
        ? fullReturns.map((series, index) => ({
            ...series,
            data: windowed.series[index].data,
          }))
        : fullReturns,
    [partial, windowed, fullReturns],
  )
  const drawdowns = useMemo(
    () =>
      partial && windowed
        ? fullReturns.map((series, index) => ({
            ...series,
            data: windowed.series[index].drawdowns,
          }))
        : fullDrawdowns,
    [partial, windowed, fullReturns, fullDrawdowns],
  )
  const returnPercentage = partial || fullReturnPercentage
  const returnLabel = partial
    ? fullReturnPercentage
      ? '区间累计收益率'
      : '区间净值变化率'
    : fullReturnLabel
  const drawdownLabel = partial ? '区间回撤' : fullDrawdownLabel
  const changeWindow = useCallback((value: ChartWindow) => {
    setSelectedWindow(value)
    setVisibleTimeRange(null)
    setHoveredDate(null)
    setFitTrigger((count) => count + 1)
  }, [])

  const handleRangeChange = useCallback((range: ChartTimeRange | null) => {
    setVisibleTimeRange(range)
  }, [])

  const handleResetZoom = useCallback(() => {
    setVisibleTimeRange(null)
    setFitTrigger((count) => count + 1)
  }, [])

  const syncContext = useMemo<ChartSyncContext>(
    () => ({
      rightPriceScaleWidth: SYNC_PRICE_SCALE_WIDTH,
      syncLeftPriceScaleWidth: effectiveLeftPriceScaleWidth,
      onLeftPriceScaleWidthChange: setMeasuredLeftPriceScaleWidth,
      syncTimeline,
      visibleTimeRange,
      onVisibleTimeRangeChange: handleRangeChange,
      fitTrigger,
      hoveredDate,
      onHoverDate: setHoveredDate,
      sidebarHost: allocationSidebarEl,
      footerHost: allocationFooterEl,
      window,
      resolution,
    }),
    [
      visibleTimeRange,
      handleRangeChange,
      fitTrigger,
      hoveredDate,
      allocationSidebarEl,
      allocationFooterEl,
      window,
      resolution,
      effectiveLeftPriceScaleWidth,
      syncTimeline,
    ],
  )

  const comparison = useMemo(() => {
    const extra = windowed?.excess[0]
    const point = extra ? [...extra.data].reverse().find((item) => item.value !== null) : null
    const benchmark = point
      ? windowed?.series[1]?.data.find((item) => toEpochSec(item.date) === toEpochSec(point.date))
      : null
    return { date: point?.date, benchmark: benchmark?.value ?? null, excess: point?.value ?? null }
  }, [windowed])

  const kpis = useMemo(() => {
    if (!partial || !windowed)
      return (
        headlineMetrics ??
        (showMetrics ? buildDefaultHeadlines(metrics, metricGroups, metricLabelOverrides) : [])
      )
    const first = windowed.series[0]
    const benchmark = windowed.series[1]
    const directional = (label: string, value: number | null): HeadlineMetric => ({
      label,
      value: formatPercent(value),
      tone: value == null || value === 0 ? 'neutral' : value > 0 ? 'positive' : 'negative',
    })
    return [
      { ...directional(returnLabel, first?.totalReturnPercent ?? null), key: 'total_return' },
      { ...directional('区间最大回撤', first?.maxDrawdownPercent ?? null), key: 'max_ddpercent' },
      {
        label: '区间有效观测点',
        value: String(first?.data.filter((point) => point.value !== null).length ?? 0),
      },
      {
        label: '区间跨度（天）',
        value: formatNumber(window ? (window.endSec - window.startSec) / 86400 : null, 2),
      },
      directional(
        benchmark ? `${fullReturns[1].name} · 区间收益` : '基准区间收益',
        comparison.benchmark,
      ),
      directional(
        fullReturnPercentage ? '区间同日超额收益' : '区间同日净值变化差',
        comparison.excess,
      ),
    ]
  }, [
    headlineMetrics,
    showMetrics,
    metrics,
    metricGroups,
    metricLabelOverrides,
    partial,
    windowed,
    returnLabel,
    window,
    fullReturns,
    fullReturnPercentage,
    comparison,
  ])

  const headlineKeySet = useMemo(
    () => new Set(kpis.map((item) => item.key).filter((key): key is MetricKey => Boolean(key))),
    [kpis],
  )

  const primaryReturn = returns[0]
  const primaryDrawdown = drawdowns[0]
  const coloredDrawdowns = useMemo(
    () =>
      drawdowns.map((series, index) =>
        index === 0 ? { ...series, color: 'var(--market-down)' } : series,
      ),
    [drawdowns],
  )
  const hasNegativeDrawdown = Boolean(
    primaryDrawdown?.data.some((point) => point.value !== null && point.value < 0),
  )
  const activeSnapshotDate =
    hoveredDate ?? (primaryReturn ? lookupPoint(primaryReturn, null)?.date : null) ?? null
  const returnReadout = primaryReturn ? lookupPoint(primaryReturn, hoveredDate) : null
  const drawdownReadout = primaryDrawdown ? lookupPoint(primaryDrawdown, hoveredDate) : null

  const buildPerformanceRows = useCallback(
    (): Array<[string, ReactNode]> => {
      if (partial && windowed)
        return [
          ['区间首点', returns[0]?.data[0]?.date ?? '—'],
          ['区间末点', returns[0]?.data.at(-1)?.date ?? '—'],
          ...(returns.length > 1
            ? ([
                ['主基准对照日', comparison.date ?? '—'],
                [
                  '主基准区间涨跌',
                  <span className={marketChangeClass(comparison.benchmark)}>
                    {formatPercent(comparison.benchmark)}
                  </span>,
                ],
                [
                  fullReturnPercentage ? '区间同期超额收益' : '区间同期净值变化差',
                  <span className={marketChangeClass(comparison.excess)}>
                    {formatPercent(comparison.excess)}
                  </span>,
                ],
              ] as Array<[string, ReactNode]>)
            : []),
          ...windowed.excess.map((extra, index): [string, ReactNode] => [
            `${returns[index + 1].name} · 共同观测点`,
            extra.data.filter((point) => point.value !== null).length,
          ]),
        ]
      if (!metrics) return []
      return metricDefinitions
        .filter(({ group, key }) => {
          if (group !== 'performance') return false
          if (metricGroups && !metricGroups.includes(group)) return false
          if (headlineKeySet.has(key)) return false
          const value = metrics[key]
          return !availableOnlyMetrics || (value != null && Number.isFinite(value))
        })
        .map((definition): [string, ReactNode] => [
          metricLabelOverrides?.[definition.key] ?? definition.label,
          <span className={marketMetricClass(definition.key, metrics[definition.key])}>
            {formatMetric(
              metrics[definition.key] as number | null | undefined,
              definition.kind,
              metrics.currency ?? null,
            )}
          </span>,
        ])
    },
    [
      metrics,
      metricGroups,
      headlineKeySet,
      availableOnlyMetrics,
      metricLabelOverrides,
      partial,
      windowed,
      returns,
      comparison,
      fullReturnPercentage,
    ],
  )

  const returnMetricRows = useMemo<Array<[string, ReactNode]>>(() => {
    const deduped = buildPerformanceRows()
    return [...deduped, ...(extraReturnRows ?? [])]
  }, [buildPerformanceRows, extraReturnRows])

  /** 第二行右栏：将换手与交易成本按总量/日均配对合并，零丢失且与回撤图等高。 */
  const frictionRows = useMemo<Array<[string, ReactNode]>>(() => {
    if (frictionGroupOverride) return frictionGroupOverride.rows
    if (!metrics) return []
    const allowActivity = !metricGroups || metricGroups.includes('activity')
    const allowCost = !metricGroups || metricGroups.includes('cost')
    const candidates: Array<{
      label: string
      value: string
      present: boolean
    }> = []

    if (allowActivity) {
      candidates.push(
        {
          label: '双边换手率（日均 / 年化）',
          value: formatPair(
            metrics.average_daily_turnover_ratio_percent,
            metrics.annualized_turnover_ratio_percent,
            'percent',
          ),
          present:
            metrics.average_daily_turnover_ratio_percent != null ||
            metrics.annualized_turnover_ratio_percent != null,
        },
        {
          label: '累计双边换手率',
          value: formatMetric(metrics.cumulative_turnover_ratio_percent, 'percent', null),
          present: metrics.cumulative_turnover_ratio_percent != null,
        },
        {
          label: '成交额（总 / 日均）',
          value: formatPair(metrics.total_turnover, metrics.daily_turnover, 'number'),
          present: metrics.total_turnover != null || metrics.daily_turnover != null,
        },
        {
          label: '日均成交笔数',
          value: formatMetric(metrics.daily_trade_count, 'number', null),
          present: metrics.daily_trade_count != null,
        },
      )
      if (!headlineKeySet.has('total_trade_count')) {
        candidates.push({
          label: metricLabelOverrides?.total_trade_count ?? '总成交笔数',
          value: formatMetric(metrics.total_trade_count, 'integer', null),
          present: metrics.total_trade_count != null,
        })
      }
    }

    if (allowCost) {
      candidates.push(
        {
          label: '手续费（总 / 日均）',
          value: formatPair(metrics.total_commission, metrics.daily_commission, 'number'),
          present: metrics.total_commission != null || metrics.daily_commission != null,
        },
        {
          label: '滑点成本（总 / 日均）',
          value: formatPair(metrics.total_slippage, metrics.daily_slippage, 'number'),
          present: metrics.total_slippage != null || metrics.daily_slippage != null,
        },
      )
      if (!headlineKeySet.has('total_transaction_cost')) {
        candidates.push({
          label: metricLabelOverrides?.total_transaction_cost ?? '总交易成本',
          value: formatMetric(metrics.total_transaction_cost, 'number', null),
          present: metrics.total_transaction_cost != null,
        })
      }
      if (!headlineKeySet.has('transaction_cost_ratio_percent')) {
        candidates.push({
          label: metricLabelOverrides?.transaction_cost_ratio_percent ?? '交易成本/初始资金',
          value: formatMetric(metrics.transaction_cost_ratio_percent, 'percent', null),
          present: metrics.transaction_cost_ratio_percent != null,
        })
      }
    }

    return candidates
      .filter((item) => !availableOnlyMetrics || item.present)
      .map((item): [string, ReactNode] => [item.label, item.value])
  }, [
    frictionGroupOverride,
    metrics,
    metricGroups,
    availableOnlyMetrics,
    headlineKeySet,
    metricLabelOverrides,
  ])

  const frictionUnit =
    frictionGroupOverride?.unit ??
    (metrics && frictionRows.length > 0 ? (metrics.currency ?? '账户货币') : undefined)

  const allocationHasChart = Boolean(
    allocation && !allocation.loading && !allocation.error && allocation.render,
  )

  const formatSeriesValue = (value: number) =>
    returnPercentage ? `${formatNumber(value)}%` : formatNumber(value, 4)

  return (
    <div className="space-y-3" data-testid="strategy-performance">
      <TimeRangeBar
        bounds={seriesBounds(dates)}
        window={window}
        context={rangeContext}
        mode={rangeMode}
        resolution={resolution}
        onChange={changeWindow}
        scaleMode={scaleMode}
        onScaleModeChange={setScaleMode}
        zoomed={visibleTimeRange !== null}
        onResetView={handleResetZoom}
      />
      {kpis.length > 0 && (
        <div
          className="grid grid-cols-2 border-y border-border sm:grid-cols-3 xl:grid-cols-6"
          aria-label="核心绩效摘要"
        >
          {kpis.map((item, index) => (
            <div
              key={item.label}
              className={cn(
                'px-3 py-2',
                index > 0 && 'border-t border-border sm:border-t-0',
                index % 2 === 1 && 'border-l border-border',
                index % 3 !== 0 && 'sm:border-l sm:border-border',
                index >= 3 && 'sm:border-t sm:border-border xl:border-t-0',
                index > 0 && 'xl:border-l xl:border-border',
              )}
            >
              <div className="truncate text-xs text-muted-foreground">{item.label}</div>
              <div
                className={cn(
                  'mt-0.5 font-mono text-lg font-semibold tracking-tight tabular-nums',
                  item.tone === 'positive' && 'text-market-up',
                  item.tone === 'negative' && 'text-market-down',
                )}
              >
                {item.value}
              </div>
            </div>
          ))}
        </div>
      )}

      {notes && <div className="space-y-1 text-xs leading-5 text-muted-foreground">{notes}</div>}
      {controls}

      <div className="divide-y divide-border border border-border" data-testid="cockpit-matrix">
        {/* 第一行：累计收益曲线 ↔ 日期快照与收益风险评估 */}
        <div className="grid xl:h-[225px] 2xl:h-[240px] xl:grid-cols-12 xl:divide-x xl:divide-border">
          <div className="flex min-h-0 min-w-0 flex-col xl:col-span-8">
            <div className="cockpit-pane-header">
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
                <h3 className="text-sm font-medium">{returnLabel}</h3>
                {returnsLoading ? (
                  <span className="font-mono text-xs text-muted-foreground">获取中…</span>
                ) : (
                  returnReadout && (
                    <span className="font-mono text-xs tabular-nums text-muted-foreground">
                      {returnReadout.date} ·{' '}
                      <strong className="font-medium text-foreground">
                        {formatSeriesValue(returnReadout.value)}
                      </strong>
                    </span>
                  )
                )}
              </div>
            </div>
            <div className="flex min-h-0 flex-1 flex-col px-2 py-1.5">
              {returnsLoading ? (
                <PaneLoading minHeight={170} label="获取收益数据中…" />
              ) : returnsError ? (
                <div className="px-2 py-3">
                  <QueryError error={returnsError} />
                </div>
              ) : returns.some((item) => item.data.length) ? (
                <TradingChart
                  fillHeight
                  minHeight={170}
                  percentage={returnPercentage}
                  intraday={intraday}
                  resolution={resolution}
                  window={window}
                  scaleMode={scaleMode}
                  showScaleControl={false}
                  series={returns}
                  showLegend={false}
                  zeroLine
                  hideTimeScale
                  rightPriceScaleWidth={SYNC_PRICE_SCALE_WIDTH}
                  syncLeftPriceScaleWidth={effectiveLeftPriceScaleWidth}
                  syncTimeline={syncTimeline}
                  visibleTimeRange={visibleTimeRange}
                  onVisibleTimeRangeChange={handleRangeChange}
                  fitTrigger={fitTrigger}
                  hoveredDate={hoveredDate}
                  onHoverDate={setHoveredDate}
                />
              ) : (
                <EmptyState>暂无收益时序数据。</EmptyState>
              )}
            </div>
          </div>

          <div className="flex min-h-0 min-w-0 flex-col border-t border-border xl:col-span-4 xl:border-t-0">
            <div className="cockpit-pane-header">
              <h4 className="text-xs font-medium tracking-wide text-muted-foreground">
                {hoveredDate ? '悬停日期快照' : '最新交易日快照'}
              </h4>
              <span className="font-mono text-xs font-medium tabular-nums">
                {activeSnapshotDate ?? '—'}
              </span>
            </div>
            <div className="min-h-0 flex-1 divide-y divide-border/60 xl:overflow-y-auto">
              <div className="space-y-1 px-3 py-1.5">
                {returns.map((series) => {
                  const point = lookupPoint(series, activeSnapshotDate)
                  return (
                    <div
                      key={series.id ?? series.name}
                      className="flex items-center justify-between gap-2 text-xs"
                    >
                      <span className="flex min-w-0 items-center gap-1.5 truncate text-muted-foreground">
                        <span
                          className="size-2 shrink-0 rounded-full"
                          style={{ backgroundColor: series.color }}
                        />
                        <span className="truncate">{series.name}</span>
                      </span>
                      <span
                        className={cn(
                          'font-mono font-medium tabular-nums',
                          returnPercentage && marketChangeClass(point?.value),
                        )}
                      >
                        {point ? formatSeriesValue(point.value) : '—'}
                      </span>
                    </div>
                  )
                })}
                {windowed?.excess.map((extra, index) => {
                  const point = lookupPoint(
                    { name: extra.id, color: '', data: extra.data },
                    activeSnapshotDate,
                  )
                  return (
                    <div key={extra.id} className="flex items-center justify-between gap-2 text-xs">
                      <span className="min-w-0 truncate text-muted-foreground">
                        {fullReturnPercentage ? '超额收益' : '净值变化差'} ·{' '}
                        {returns[index + 1]?.name}
                      </span>
                      <span
                        className={cn(
                          'font-mono font-medium tabular-nums',
                          marketChangeClass(point?.value),
                        )}
                      >
                        {formatPercent(point?.value)}
                      </span>
                    </div>
                  )
                })}
                {primaryDrawdown && (
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <span className="text-muted-foreground">{drawdownLabel}</span>
                    <span
                      className={cn(
                        'font-mono font-medium tabular-nums',
                        marketChangeClass(drawdownReadout?.value),
                      )}
                    >
                      {drawdownReadout ? `${formatNumber(drawdownReadout.value)}%` : '—'}
                    </span>
                  </div>
                )}
              </div>
              <div className="shrink-0 px-3 py-1.5">
                <h4 className="mb-1.5 text-xs font-medium tracking-wide text-muted-foreground">
                  {partial ? '区间与共同观测' : '收益与风险细项'}
                </h4>
                <CompactMetricRows rows={returnMetricRows} emptyText="暂无收益与风险细项。" />
              </div>
            </div>
          </div>
        </div>

        {/* 第二行：水下回撤曲线 ↔ 换手与交易成本（执行摩擦） */}
        <div className="grid xl:h-[145px] 2xl:h-[155px] xl:grid-cols-12 xl:divide-x xl:divide-border">
          <div className="flex min-h-0 min-w-0 flex-col xl:col-span-8">
            <div className="cockpit-pane-header">
              <h3 className="text-sm font-medium">{drawdownLabel}</h3>
              <span className="font-mono text-xs tabular-nums text-muted-foreground">
                {drawdownsLoading
                  ? '获取中…'
                  : drawdownReadout
                    ? `${drawdownReadout.date} · ${formatNumber(drawdownReadout.value)}%`
                    : '—'}
              </span>
            </div>
            <div className="flex min-h-0 flex-1 flex-col px-2 py-1.5">
              {drawdownsLoading ? (
                <PaneLoading minHeight={95} label="获取回撤数据中…" />
              ) : drawdownsError ? (
                <div className="px-2 py-3">
                  <QueryError error={drawdownsError} />
                </div>
              ) : drawdowns.some((item) => item.data.length) ? (
                <TradingChart
                  fillHeight
                  minHeight={95}
                  percentage
                  intraday={intraday}
                  resolution={resolution}
                  window={window}
                  showScaleControl={false}
                  series={coloredDrawdowns}
                  showLegend={false}
                  zeroLine
                  underwaterFill={hasNegativeDrawdown}
                  hideTimeScale={allocationHasChart}
                  rightPriceScaleWidth={SYNC_PRICE_SCALE_WIDTH}
                  syncLeftPriceScaleWidth={effectiveLeftPriceScaleWidth}
                  syncTimeline={syncTimeline}
                  visibleTimeRange={visibleTimeRange}
                  onVisibleTimeRangeChange={handleRangeChange}
                  fitTrigger={fitTrigger}
                  hoveredDate={hoveredDate}
                  onHoverDate={setHoveredDate}
                />
              ) : (
                <EmptyState>暂无回撤数据。</EmptyState>
              )}
            </div>
          </div>

          <div className="flex min-h-0 min-w-0 flex-col border-t border-border xl:col-span-4 xl:border-t-0">
            <div className="cockpit-pane-header">
              <h4 className="text-xs font-medium tracking-wide text-muted-foreground">
                {partial ? '全期间 · ' : ''}
                {frictionGroupOverride?.title ?? '换手与交易成本'}
              </h4>
              {frictionUnit && (
                <span className="font-mono text-[11px] text-muted-foreground">
                  金额单位：{frictionUnit}
                </span>
              )}
            </div>
            <div className="min-h-0 flex-1 px-3 py-1.5 xl:overflow-y-auto">
              <CompactMetricRows
                rows={frictionRows}
                emptyText="当前口径未提供换手与交易成本明细。"
              />
            </div>
          </div>
        </div>

        {/* 第三行：仓位堆积图与换手柱图 ↔ 选定日持仓明细单一表 */}
        {allocation && (
          <div className="grid xl:h-[205px] 2xl:h-[220px] xl:grid-cols-12 xl:divide-x xl:divide-border">
            <div className="flex min-h-0 min-w-0 flex-col xl:col-span-8">
              <div className="cockpit-pane-header">
                <h3 className="text-sm font-medium">{allocation.title}</h3>
                <span className="font-mono text-xs tabular-nums text-muted-foreground">
                  {allocation.loading
                    ? '获取中…'
                    : allocation.error
                      ? '待恢复'
                      : (allocation.summary ?? '')}
                </span>
              </div>
              <div className="flex min-h-0 flex-1 flex-col px-2 py-1.5">
                {allocation.loading ? (
                  <PaneLoading minHeight={150} label="获取仓位数据中…" />
                ) : allocation.error ? (
                  <div className="px-2 py-3">
                    <QueryError error={allocation.error} />
                  </div>
                ) : allocation.render ? (
                  allocation.render(syncContext)
                ) : (
                  <EmptyState>{allocation.emptyMessage ?? '暂无可用仓位数据。'}</EmptyState>
                )}
              </div>
            </div>

            <div className="flex min-h-0 min-w-0 flex-col border-t border-border xl:col-span-4 xl:border-t-0">
              {allocation.loading ? (
                <>
                  <div className="cockpit-pane-header">
                    <h4 className="text-xs font-medium tracking-wide text-muted-foreground">
                      选定日持仓
                    </h4>
                  </div>
                  <PaneLoading minHeight={150} label="获取持仓明细中…" />
                </>
              ) : allocation.error || !allocation.render ? (
                <div className="flex flex-1 flex-col">
                  <div className="cockpit-pane-header">
                    <h4 className="text-xs font-medium tracking-wide text-muted-foreground">
                      选定日持仓
                    </h4>
                  </div>
                  <div className="flex flex-1 items-center justify-center px-4 py-8 text-xs text-muted-foreground">
                    {allocation.error
                      ? '仓位明细待恢复。'
                      : (allocation.emptyMessage ?? '暂无可用持仓明细。')}
                  </div>
                </div>
              ) : (
                <div
                  ref={setAllocationSidebarEl}
                  className="flex min-h-0 flex-1 flex-col"
                  data-testid="allocation-sidebar-host"
                />
              )}
            </div>
          </div>
        )}

        {/* 通栏底部扩展条：仅在部署实际记录模式下承载宽列券商快照持仓明细 */}
        <div
          ref={setAllocationFooterEl}
          className="bg-muted/10 px-4 py-3 empty:hidden"
          data-testid="allocation-footer-drawer"
        />
      </div>
    </div>
  )
}
