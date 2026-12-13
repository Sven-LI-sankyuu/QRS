/** 回测与持续交易共用策略表现工作台：6 列核心指标与 3 行横纵对齐矩阵（市场、账户、实仓与对应分析表）。 */
import { useCallback, useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ActivityDetails } from '@/components/activity-review'

import { StrategyReview } from '@/components/strategy-review'
import type { MarketReviewSource } from '@/lib/market-review'
import { type ActivitySource } from '@/lib/activity'
import { Button } from '@/components/ui/button'
import { QueryError } from '@/components/domain'
import { type ChartSeries, type ChartTimeRange } from '@/components/trading-chart'

import { Table, TableBody, TableCell, TableRow } from '@/components/ui/table'
import { formatMetric, formatNumber, formatPercent, metricDefinitions, type MetricKey } from '@/lib/format'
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
function CompactMetricRows({ rows, emptyText }: { rows: Array<[string, ReactNode]>; emptyText?: string }) {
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
  rangeContext?: RangeContext
  rangeMode?: RangeMode
  resolution?: TimeResolution
  syncLeftPriceScaleWidth?: number
  activity?: ActivitySource
  identity?: string
  marketReview?: MarketReviewSource
}) {
  const [visibleTimeRange, setVisibleTimeRange] = useState<ChartTimeRange | null>(null)
  const [fitTrigger, setFitTrigger] = useState(0)
  const [hoverDate, setHoverDate] = useState<string | null>(null)
  const [lockedDate, setLockedDate] = useState<string | null>(null)
  const [detailDay, setDetailDay] = useState<string | null>(null)
  const [detailsOpen, setDetailsOpen] = useState(false)
  const [detailInstrument, setDetailInstrument] = useState('')
  const [showMarkers, setShowMarkers] = useState(true)
  const hoveredDate = lockedDate ?? hoverDate
  const setHoveredDate = useCallback(
    (value: string | null) => {
      if (!lockedDate) setHoverDate(value)
    },
    [lockedDate],
  )
  const selectDate = useCallback((value: string) => {
    setLockedDate((previous) => (previous === value ? null : value))
    setHoverDate(value)
  }, [])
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
  const returnLabel = partial ? (fullReturnPercentage ? '区间累计收益率' : '区间净值变化率') : fullReturnLabel

  const changeWindow = useCallback((value: ChartWindow) => {
    setSelectedWindow(value)
    setVisibleTimeRange(null)
    setHoverDate(null)
    setLockedDate(null)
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
      { ...directional('区间最大回撤', first?.maxDrawdownPercent ?? null), key: 'max_ddpercent' },
      {
        label: '区间有效观测点',
        value: String(first?.data.filter((point) => point.value !== null).length ?? 0),
      },
      {
        label: '区间跨度（天）',
        value: formatNumber(window ? (window.endSec - window.startSec) / 86400 : null, 2),
      },
      directional(benchmark ? `${fullReturns[1].name} · 区间收益` : '基准区间收益', comparison.benchmark),
      directional(fullReturnPercentage ? '区间同日超额收益' : '区间同日净值变化差', comparison.excess),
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

  const reviewQuery = useQuery({
    queryKey: ['market-review-capabilities', marketReview?.key],
    queryFn: ({ signal }) => marketReview!.capabilities(signal),
    enabled: Boolean(marketReview),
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
    enabled: Boolean(activity),
    staleTime: Infinity,
  })
  const buildPerformanceRows = useCallback((): Array<[string, ReactNode]> => {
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
  }, [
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
        className="flex h-5 items-center justify-between text-xs font-mono text-muted-foreground"
        data-testid="fixed-statistical-range"
      >
        {dates.length || metrics?.start_date
          ? `统计区间 ${metrics?.start_date ?? dates[0]?.slice(0, 10)} 至 ${metrics?.end_date ?? dates.at(-1)?.slice(0, 10)}`
          : '尚无完整收盘日'}
        {lockedDate && (
          <Button
            variant="ghost"
            size="sm"
            className="h-5 px-1 text-xs"
            onClick={() => {
              setLockedDate(null)
              setHoverDate(null)
            }}
          >
            解除锁定 {lockedDate.slice(0, 10)}
          </Button>
        )}
      </div>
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
      {activity && detailsOpen && (
        <ActivityDetails
          key={`${activity.key}:${detailDay}`}
          source={activity}
          initialDay={detailDay}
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
        locked={Boolean(lockedDate)}
        onHoverDate={setHoveredDate}
        onDateSelect={selectDate}
        lockDate={setLockedDate}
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
