import { msg, useLocale, useMessages } from '@/lib/i18n'
import { MetricStrip } from '@/components/domain'
/** 回测与持续交易共用策略表现工作台：6 列核心指标与 3 行横纵对齐矩阵（市场、账户、实仓与对应分析表）。 */
import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ActivityDetails } from '@/components/activity-review'

import { useAfterFirstPaint } from '@/lib/page-queries'
import { StrategyReview } from '@/components/strategy-review'
import type { MarketReviewSource } from '@/lib/market-review'
import { type ActivitySource } from '@/lib/activity'
import { Button } from '@/components/ui/button'
import { QueryError } from '@/components/domain'
import { type ChartSeries, type ChartTimeRange } from '@/components/trading-chart'

import { Table, TableBody, TableCell, TableRow } from '@/components/ui/table'
import { formatMetric, formatNumber, formatPercent, metricDefinitions, type MetricKey } from '@/lib/format'
import type { MetricSummary } from '@/lib/schemas'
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
  onDateSelect: (date: string) => void
  onInstrumentSelect: (instrument: string) => void
  toolbarHost: HTMLElement | null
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
function buildDefaultHeadlines(
  metrics: MetricSummary | null | undefined,
  visibleGroups: Array<'performance' | 'activity' | 'cost'> | undefined,
  labelOverrides: Partial<Record<MetricKey, string>> | undefined,
): HeadlineMetric[] {
  const performanceOnly =
    visibleGroups !== undefined && !visibleGroups.includes('activity') && !visibleGroups.includes('cost')

  const keys: Array<{ key: MetricKey; shortLabel: string; directional?: boolean }> = performanceOnly
    ? [
        { key: 'total_return', shortLabel: msg('terms.cumulativeReturn'), directional: true },
        { key: 'annual_return', shortLabel: msg('terms.annualizedReturn'), directional: true },
        { key: 'sharpe_ratio', shortLabel: msg('terms.sharpeRatio') },
        { key: 'max_ddpercent', shortLabel: msg('terms.maximumDrawdown'), directional: true },
        { key: 'calmar_ratio', shortLabel: msg('terms.calmarRatio') },
        { key: 'sortino_ratio', shortLabel: msg('terms.sortinoRatio') },
      ]
    : [
        { key: 'total_return', shortLabel: msg('terms.cumulativeReturn'), directional: true },
        { key: 'annual_return', shortLabel: msg('terms.annualizedReturn'), directional: true },
        { key: 'sharpe_ratio', shortLabel: msg('terms.sharpeRatio') },
        { key: 'max_ddpercent', shortLabel: msg('terms.maximumDrawdown'), directional: true },
        { key: 'total_trade_count', shortLabel: msg('common.totalFills') },
        { key: 'transaction_cost_ratio_percent', shortLabel: msg('common.transactionCostsInitialCapital') },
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
function CompactMetricRows({ rows, emptyText }: { rows: Array<[string, ReactNode]>; emptyText?: string }) {
  useLocale()
  if (!rows.length) {
    return <p className="py-4 text-xs text-muted-foreground">{emptyText ?? msg('review.noRelatedMetrics')}</p>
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
  returnLabel: fullReturnLabel = msg('terms.cumulativeReturn2'),

  rangeStatus,
  rangeContext = 'research',
  rangeMode = 'data_anchored',
  resolution: declaredResolution,
  syncLeftPriceScaleWidth = 0,
  activity,
  identity,
  marketReview,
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
  rangeStatus?: ReactNode
  rangeContext?: RangeContext
  rangeMode?: RangeMode
  resolution?: TimeResolution
  syncLeftPriceScaleWidth?: number
  activity?: ActivitySource
  identity?: string
  marketReview?: MarketReviewSource
}) {
  const msg = useMessages()
  const [visibleTimeRange, setVisibleTimeRange] = useState<ChartTimeRange | null>(null)
  const [fitTrigger, setFitTrigger] = useState(0)
  const [hoverDate, setHoveredDate] = useState<string | null>(null)
  const [lockedDate, setLockedDate] = useState<string | null>(null)
  const [detailDay, setDetailDay] = useState<string | null>(null)
  const [detailsOpen, setDetailsOpen] = useState(false)
  const [detailInstrument, setDetailInstrument] = useState('')
  const [showMarkers, setShowMarkers] = useState(true)
  // 鼠标所在时刻优先预览。移出图表后再回到单击选定的时刻，方便移到侧栏读数。
  const hoveredDate = hoverDate ?? lockedDate
  const lockDate = useCallback((value: string | null) => {
    setLockedDate(value)
    setHoveredDate(null)
  }, [])
  const selectDate = useCallback((value: string) => {
    setLockedDate((previous) => (previous && toEpochSec(previous) === toEpochSec(value) ? null : value))
    setHoveredDate(value)
  }, [])
  useEffect(() => {
    if (!lockedDate || detailsOpen) return
    const release = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing) return
      if (document.querySelector('[role="dialog"],[role="listbox"],[role="menu"]')) return
      event.preventDefault()
      setLockedDate(null)
    }
    document.addEventListener('keydown', release, true)
    return () => document.removeEventListener('keydown', release, true)
  }, [lockedDate, detailsOpen])
  const [allocationToolbarEl, setAllocationToolbarEl] = useState<HTMLDivElement | null>(null)
  const [allocationSidebarEl, setAllocationSidebarEl] = useState<HTMLDivElement | null>(null)
  const [allocationFooterEl, setAllocationFooterEl] = useState<HTMLDivElement | null>(null)
  const [selectedWindow, setSelectedWindow] = useState<ChartWindow | null>(null)
  const [scaleMode, setScaleMode] = useState<ChartScaleMode>('linear')
  const logAllowed =
    !fullReturnPercentage &&
    fullReturns.some((item) => item.data.length > 0) &&
    fullReturns.every((item) => item.data.every((point) => point.value == null || point.value > 0))
  const [measuredLeftPriceScaleWidth, setMeasuredLeftPriceScaleWidth] = useState(0)
  const effectiveLeftPriceScaleWidth =
    syncLeftPriceScaleWidth > 0 ? Math.max(syncLeftPriceScaleWidth, measuredLeftPriceScaleWidth) : 0
  const dates = useMemo(() => {
    const observations = [
      ...fullReturns.flatMap((series) => series.data.map((point) => point.date)),
      ...fullDrawdowns.flatMap((series) => series.data.map((point) => point.date)),
      ...(allocation?.dates ?? []),
    ]
    return [...new Set(observations.map(toEpochSec))]
      .sort((a, b) => a - b)
      .map((second) => new Date(second * 1000).toISOString())
  }, [fullReturns, fullDrawdowns, allocation?.dates])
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
      ? msg('review.periodCumulativeReturn')
      : msg('review.periodNavChange')
    : fullReturnLabel

  const changeWindow = useCallback((value: ChartWindow) => {
    setSelectedWindow(value)
    setVisibleTimeRange(null)
    setHoveredDate(null)
    setLockedDate(null)
    setFitTrigger((count) => count + 1)
  }, [])

  const handleRangeChange = useCallback((range: ChartTimeRange | null) => {
    if (!range) setLockedDate(null)
    setVisibleTimeRange(range)
  }, [])

  const handleResetZoom = useCallback(() => {
    setLockedDate(null)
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
      onDateSelect: selectDate,
      onInstrumentSelect: (instrument) => {
        setDetailInstrument(instrument)
        setDetailDay(resolution === 'day' ? hoveredDate : null)
        setDetailsOpen(true)
      },
      toolbarHost: allocationToolbarEl,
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
      setHoveredDate,
      selectDate,
      allocationToolbarEl,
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
      {
        ...directional(msg('review.periodMaxDrawdown'), first?.maxDrawdownPercent ?? null),
        key: 'max_ddpercent',
      },
      {
        label: msg('review.validObservations'),
        value: String(first?.data.filter((point) => point.value !== null).length ?? 0),
      },
      {
        label: msg('review.periodLengthDays'),
        value: formatNumber(window ? (window.endSec - window.startSec) / 86400 : null, 2),
      },
      directional(
        benchmark
          ? msg('review.periodReturn', { v0: fullReturns[1].name })
          : msg('review.benchmarkPeriodReturn'),
        comparison.benchmark,
      ),
      directional(
        fullReturnPercentage ? msg('review.sameDayExcessReturn') : msg('review.sameDayNavChangeDifference'),
        comparison.excess,
      ),
    ]
  }, [
    msg,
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

  const painted = useAfterFirstPaint()
  const reviewQuery = useQuery({
    queryKey: ['market-review-capabilities', marketReview?.key],
    queryFn: ({ signal }) => marketReview!.capabilities(signal),
    enabled: painted && Boolean(marketReview),
    staleTime: Infinity,
  })
  const [focusRequest, setFocusRequest] = useState<{ symbol: string; date: string } | null>(null)
  const activityQuery = useQuery({
    queryKey: ['activity-summary', activity?.key, window?.startSec, window?.endSec],
    queryFn: ({ signal }) =>
      activity!.read(
        {
          start: window ? new Date(window.startSec * 1000).toISOString().slice(0, 10) : undefined,
          end: window ? new Date(window.endSec * 1000).toISOString().slice(0, 10) : undefined,
        },
        signal,
      ),
    // 初次载入尚未确定统计窗口，避免先读取全量摘要再重复读取同一期间。
    enabled: painted && Boolean(activity) && (!returnsLoading || window !== null),
    staleTime: Infinity,
  })
  const buildPerformanceRows = useCallback((): Array<[string, ReactNode]> => {
    if (partial && windowed)
      return [
        [msg('review.firstPoint'), returns[0]?.data[0]?.date ?? '—'],
        [msg('review.lastPoint'), returns[0]?.data.at(-1)?.date ?? '—'],
        ...(returns.length > 1
          ? ([
              [msg('common.benchmarkComparisonDate'), comparison.date ?? '—'],
              [
                msg('review.primaryBenchmarkChange'),
                <span className={marketChangeClass(comparison.benchmark)}>
                  {formatPercent(comparison.benchmark)}
                </span>,
              ],
              [
                fullReturnPercentage
                  ? msg('review.matchedPeriodExcessReturn')
                  : msg('review.matchedPeriodNavChangeDifference'),
                <span className={marketChangeClass(comparison.excess)}>
                  {formatPercent(comparison.excess)}
                </span>,
              ],
            ] as Array<[string, ReactNode]>)
          : []),
        ...windowed.excess.map((extra, index): [string, ReactNode] => [
          msg('review.sharedObservation', { v0: returns[index + 1].name }),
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
        if (key.startsWith('native_') && value == null) return false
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
  }, [
    msg,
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
  ])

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
          label: msg('review.twoWayTurnoverDailyAnnualized'),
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
          label: msg('common.cumulativeTwoWayTurnover'),
          value: formatMetric(metrics.cumulative_turnover_ratio_percent, 'percent', null),
          present: metrics.cumulative_turnover_ratio_percent != null,
        },
        {
          label: msg('review.tradedValueTotalDaily'),
          value: formatPair(metrics.total_turnover, metrics.daily_turnover, 'number'),
          present: metrics.total_turnover != null || metrics.daily_turnover != null,
        },
        {
          label: msg('common.averageFillsPerDay'),
          value: formatMetric(metrics.daily_trade_count, 'number', null),
          present: metrics.daily_trade_count != null,
        },
      )
      if (!headlineKeySet.has('total_trade_count')) {
        candidates.push({
          label: metricLabelOverrides?.total_trade_count ?? msg('common.totalFills'),
          value: formatMetric(metrics.total_trade_count, 'integer', null),
          present: metrics.total_trade_count != null,
        })
      }
    }

    if (allowCost) {
      candidates.push(
        {
          label: msg('review.feesTotalDaily'),
          value: formatPair(metrics.total_commission, metrics.daily_commission, 'number'),
          present: metrics.total_commission != null || metrics.daily_commission != null,
        },
        {
          label: msg('review.slippageTotalDaily'),
          value: formatPair(metrics.total_slippage, metrics.daily_slippage, 'number'),
          present: metrics.total_slippage != null || metrics.daily_slippage != null,
        },
      )
      if (!headlineKeySet.has('total_transaction_cost')) {
        candidates.push({
          label: metricLabelOverrides?.total_transaction_cost ?? msg('common.totalTransactionCosts'),
          value: formatMetric(metrics.total_transaction_cost, 'number', null),
          present: metrics.total_transaction_cost != null,
        })
      }
      if (!headlineKeySet.has('transaction_cost_ratio_percent')) {
        candidates.push({
          label:
            metricLabelOverrides?.transaction_cost_ratio_percent ??
            msg('common.transactionCostsInitialCapital'),
          value: formatMetric(metrics.transaction_cost_ratio_percent, 'percent', null),
          present: metrics.transaction_cost_ratio_percent != null,
        })
      }
    }

    return candidates
      .filter((item) => !availableOnlyMetrics || item.present)
      .map((item): [string, ReactNode] => [item.label, item.value])
  }, [
    msg,
    frictionGroupOverride,
    metrics,
    metricGroups,
    availableOnlyMetrics,
    headlineKeySet,
    metricLabelOverrides,
  ])

  return (
    <div className="space-y-3" data-testid="strategy-performance">
      <TimeRangeBar
        bounds={seriesBounds(dates)}
        window={window}
        context={rangeContext}
        mode={rangeMode}
        resolution={resolution}
        onChange={changeWindow}
        scaleMode={logAllowed ? scaleMode : undefined}
        onScaleModeChange={logAllowed ? setScaleMode : undefined}
        zoomed={visibleTimeRange !== null}
        onResetView={handleResetZoom}
      />
      <div
        className="flex min-h-5 flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs font-mono text-muted-foreground"
        data-testid="fixed-statistical-range"
      >
        {dates.length || metrics?.start_date
          ? msg('review.periodTo', {
              v0: metrics?.start_date ?? dates[0]?.slice(0, 10),
              v1: metrics?.end_date ?? dates.at(-1)?.slice(0, 10),
            })
          : msg('review.noCompleteClosesYet')}
        {rangeStatus}
        {lockedDate && (
          <Button
            variant="ghost"
            size="sm"
            className="h-5 px-1 text-xs"
            aria-keyshortcuts="Escape"
            onClick={() => lockDate(null)}
          >
            {msg('review.unlock', { v0: lockedDate.slice(0, 10) })}
            <kbd className="text-[10px] text-muted-foreground">Esc</kbd>
          </Button>
        )}
      </div>
      {kpis.length > 0 && <MetricStrip compact items={kpis} />}

      {notes && <div className="space-y-1 text-xs leading-5 text-muted-foreground">{notes}</div>}
      {activity && detailsOpen && (
        <ActivityDetails
          key={`${activity.key}:${detailDay}`}
          source={activity}
          initialDay={detailDay}
          serverClock={reviewQuery.data?.time_basis === 'server_clock'}
          initialInstrument={detailInstrument}
          open={detailsOpen}
          onFocus={(symbol, date) => {
            setFocusRequest({ symbol, date })
            setDetailsOpen(false)
          }}
          onClose={() => setDetailsOpen(false)}
        />
      )}

      {reviewQuery.error && <QueryError error={reviewQuery.error} />}
      <StrategyReview
        identity={identity}
        detailsOpen={detailsOpen}
        source={marketReview}
        capabilities={reviewQuery.data}
        loading={reviewQuery.isPending && !!marketReview}
        activitySummary={activityQuery.data}
        activityError={activityQuery.error}
        deployment={rangeContext === 'deployment'}
        focusRequest={focusRequest}
        sidebarRef={setAllocationSidebarEl}
        toolbarRef={setAllocationToolbarEl}
        legacyAllocation={allocation}
        sync={syncContext}
        scaleMode={scaleMode}
        controls={controls}
        returns={returns}
        drawdowns={drawdowns}
        accountError={returnsError ?? drawdownsError}
        accountLoading={returnsLoading || drawdownsLoading}
        percentage={returnPercentage}
        returnLabel={returnLabel}
        metrics={metrics}
        window={window}
        visibleTimeRange={visibleTimeRange}
        onVisibleTimeRangeChange={handleRangeChange}
        hoveredDate={hoveredDate}
        lockedDate={lockedDate}
        onHoverDate={setHoveredDate}
        onDateSelect={selectDate}
        lockDate={lockDate}
        fitTrigger={fitTrigger}
        showMarkers={showMarkers}
        toggleMarkers={() => setShowMarkers((value) => !value)}
        openDetails={(day) => {
          setDetailInstrument('')
          setDetailDay(day)
          setDetailsOpen(true)
        }}
        costDetails={
          <>
            <CompactMetricRows rows={frictionRows} />
            <CompactMetricRows rows={returnMetricRows} />
          </>
        }
      />
      <div ref={setAllocationFooterEl} data-testid="allocation-footer-drawer" />
    </div>
  )
}
