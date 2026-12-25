import { createChart } from '@/lib/lightweight-chart'
import { msg, useLocale } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
import { numberFormat } from '@/lib/format'
/** 回测目标与交易实际持仓共用逐标的堆积、日期选择与统一持仓明细表。 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { createStackedAreaSeries } from '@tradingview/lwc-plugin-stacked-area-series'
import {
  ColorType,
  HistogramSeries,
  LineSeries,
  LineStyle,
  LineType,
  type IChartApi,
  type ISeriesApi,
  type Time,
} from 'lightweight-charts'
import { ChartChoice } from '@/components/chart-choice'
import { ChartContextMenu } from '@/components/chart-context-menu'
import {
  formatChartTime,
  formatChartAxisTime,
  intradayTicks,
  chartTapGuard,
  UNIFIED_CHART_INTERACTION,
  SYNC_LEFT_PRICE_SCALE_WIDTH,
  useChartSync,
  type ChartTimeRange,
} from '@/lib/chart-sync'
import {
  chartTime,
  withWindowBounds,
  inferResolution,
  inChartWindow,
  lastMatching,
  toEpochSec,
  type ChartWindow,
  type TimeResolution,
} from '@/lib/chart-window'
import { useAppearance } from '@/components/themes/theme-provider'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import {
  activeWeightThreshold,
  allocationBandAt,
  allocationColor,
  allocationHistory,
  allocationSnapshot,
  prepareAllocation,
  prepareObservedAllocation,
  type AllocationAccountDay,
  type AllocationPoint,
  type ObservedAllocation,
} from '@/lib/allocation'

const directionLabels: Record<string, string> = {
  get active() {
    return msg('review.bothSides')
  },
  get long() {
    return msg('terms.long')
  },
  get short() {
    return msg('terms.short')
  },
}
const lotFormatter = () => numberFormat({ maximumFractionDigits: 6 })
type PreparedAllocation =
  | ReturnType<typeof allocationHistory>
  | ReturnType<typeof prepareObservedAllocation>
  | null

type AllocationInput = (
  | { points: AllocationPoint[]; account: AllocationAccountDay[]; snapshots?: never }
  | { snapshots: ObservedAllocation[]; points?: never; account?: never }
) & {
  date?: string
  onDateChange?: (date: string) => void
  onPointSelect?: (date: string) => void
  onInstrumentSelect?: (instrument: string) => void
  height?: number
  fillHeight?: boolean
  scope?: 'strategy' | 'account' | 'estimated' | 'notional'
  embedded?: boolean
  rightPriceScaleWidth?: number
  syncLeftPriceScaleWidth?: number
  onLeftPriceScaleWidthChange?: (width: number) => void
  syncTimeline?: readonly string[]
  positionSeries?: Array<{ name: string; points: Array<{ date: string; value: number | null }> }>
  visibleTimeRange?: ChartTimeRange | null
  onVisibleTimeRangeChange?: (range: ChartTimeRange | null) => void
  fitTrigger?: number
  hoveredDate?: string | null
  onHoverDate?: (date: string | null) => void
  toolbarHost?: HTMLElement | null
  sidebarHost?: HTMLElement | null
  footerHost?: HTMLElement | null
  chartOnly?: boolean
  highlight?: string | null
  extraDetails?: ReactNode
  window?: ChartWindow | null
  timezone?: string
  resolution?: TimeResolution
}

/** 两位百分比统一消除负零，微小的单标的权重保留科学计数便于审计。 */
function percent(value: number | null | undefined, exact = false) {
  if (value == null) return '—'
  if (exact && value !== 0 && Math.abs(value) < 0.0001) return `${(value * 100).toExponential(2)}%`
  return `${Number((value * 100).toFixed(2)).toFixed(2)}%`
}

/** 复用绩效表的两列表格样式展示独立模式仓位指标，保持名称在左、数值在右。 */
function SummaryTable({ rows }: { rows: Array<[string, ReactNode]> }) {
  return (
    <Table>
      <TableBody>
        {rows.map(([label, value]) => (
          <TableRow key={label}>
            <TableCell className="whitespace-normal text-muted-foreground">{label}</TableCell>
            <TableCell className="text-right font-mono font-medium tabular-nums">{value}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

/** 标的代码复用平台按钮，点击突出堆积图对应区域，同时保留文本拖选复制能力。 */
function AssetLabel({
  symbol,
  index,
  focused,
  onSelect,
}: {
  symbol: string
  index: number
  focused: boolean
  onSelect: (symbol: string) => void
}) {
  useLocale()
  return (
    <Button
      variant="ghost"
      size="sm"
      className="h-auto max-w-full select-text justify-start gap-1.5 px-0 py-0.5 font-mono text-xs font-normal"
      aria-label={msg('review.locate', { v0: symbol })}
      aria-pressed={focused}
      onClick={() => onSelect(symbol)}
    >
      <span
        className="size-2 shrink-0 rounded-sm"
        style={{ backgroundColor: allocationColor(index, focused) }}
      />
      <span className="truncate">{symbol}</span>
    </Button>
  )
}

/** 展示逐标的堆积历史与单日统一持仓明细表，支持点击日期与标的高亮联动。 */
export function AllocationChart({
  points,
  account,
  snapshots,
  date,
  onDateChange,
  onPointSelect,
  onInstrumentSelect,
  height,
  fillHeight = false,
  scope = 'strategy',
  embedded = false,
  rightPriceScaleWidth,
  syncLeftPriceScaleWidth = 0,
  onLeftPriceScaleWidthChange,
  syncTimeline,
  positionSeries,
  visibleTimeRange,
  onVisibleTimeRangeChange,
  fitTrigger = 0,
  hoveredDate,
  onHoverDate,
  toolbarHost,
  sidebarHost,
  footerHost,
  chartOnly,
  highlight,
  extraDetails,
  window = null,
  timezone,
  resolution: declaredResolution,
}: AllocationInput) {
  const localeChoice = useLocale()
  const chartHeight = height ?? (embedded ? 180 : 520)
  const container = useRef<HTMLDivElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const timelineRef = useRef<ISeriesApi<'Line'> | null>(null)
  const clock = useRef<{ dates: AllocationInput['syncTimeline']; update?: () => void }>({
    dates: syncTimeline,
  })
  const turnoverRef = useRef<ISeriesApi<'Histogram'> | null>(null)
  const cleanupDataRef = useRef<(() => void) | null>(null)
  const onDateChangeRef = useRef(onDateChange)
  const onPointSelectRef = useRef(onPointSelect)
  useEffect(() => {
    onDateChangeRef.current = onDateChange
    onPointSelectRef.current = onPointSelect
  }, [onDateChange, onPointSelect])
  const highlightRef = useRef<((symbol: string | null) => void) | null>(null)
  const { resolvedTheme } = useAppearance()
  const [selectedDate, setSelectedDate] = useState<string | null>(null)
  const [hoverDate, setHoverDate] = useState<string | null>(null)
  const [localFocus, setFocusSymbol] = useState<string | null>(null)
  const focusSymbol = highlight === undefined ? localFocus : highlight
  const [search, setSearch] = useState('')
  const [layers, setLayers] = useState({ bands: true, net: true, turnover: true, lots: true })
  const layersRef = useRef(layers)
  const applyLayers = useRef<(() => void) | null>(null)
  useEffect(() => {
    layersRef.current = layers
    applyLayers.current?.()
  }, [layers])
  const [direction, setDirection] = useState('active')

  const connectSync = useChartSync({
    visibleTimeRange,
    onVisibleTimeRangeChange,
    hoveredDate,
    onHoverDate,
    fitTrigger,
    syncTimeline,
  })

  const result = useMemo(() => {
    try {
      if (snapshots) return { prepared: prepareObservedAllocation(snapshots), error: null }
      if (!points || !account) throw new Error(msg('review.accountOrWeightDataIsMissing'))
      return { prepared: allocationHistory(prepareAllocation(points), account), error: null }
    } catch (error) {
      return { prepared: null, error: (error as Error).message }
    }
  }, [points, account, snapshots])

  const preparedSignature = useMemo(() => JSON.stringify(result.prepared), [result.prepared])
  const completePrepared = useMemo<PreparedAllocation>(
    () => JSON.parse(preparedSignature),
    [preparedSignature],
  )
  const prepared = useMemo(
    () =>
      completePrepared
        ? {
            ...completePrepared,
            data: completePrepared.data.filter((point) => inChartWindow(point.date, window)),
          }
        : null,
    [completePrepared, window],
  )
  const resolution = inferResolution(prepared?.data.map((point) => point.date) ?? [], declaredResolution)
  const positionSignature = JSON.stringify(
    scope === 'notional' && positionSeries?.length === 1 ? positionSeries[0] : null,
  )
  const netPosition = useMemo<NonNullable<AllocationInput['positionSeries']>[number] | null>(
    () => JSON.parse(positionSignature),
    [positionSignature],
  )
  const estimated = scope === 'estimated'
  const latestActiveDate = useMemo(
    () => lastMatching(prepared?.data ?? [], (point) => point.gross >= activeWeightThreshold)?.date ?? null,
    [prepared],
  )
  const latestDate = prepared?.data.at(-1)?.date
  const requestedDate = date || selectedDate
  const byTime = useMemo(
    () => new Map(prepared?.data.map((point) => [toEpochSec(point.date), point])),
    [prepared],
  )
  const chosenDate = requestedDate && byTime.has(toEpochSec(requestedDate)) ? requestedDate : latestDate
  const snapshot = useMemo(
    () => (prepared ? allocationSnapshot(prepared, chosenDate) : null),
    [prepared, chosenDate],
  )
  const hasSnapshot = snapshot !== null
  const selectDate = (value: string | null) => {
    setSelectedDate(value)
    if (onDateChange) onDateChange(value ?? '')
  }
  const detailDate = embedded ? (hoveredDate ?? hoverDate ?? chosenDate) : chosenDate
  const detailSnapshot = useMemo(
    () => (detailDate === chosenDate ? snapshot : prepared ? allocationSnapshot(prepared, detailDate) : null),
    [prepared, detailDate, chosenDate, snapshot],
  )
  const displayDate = hoveredDate ?? hoverDate ?? chosenDate
  const displayPoint = displayDate ? byTime.get(toEpochSec(displayDate)) : null
  const displayPosition = netPosition?.points.find(
    (point) => displayDate && toEpochSec(point.date) === toEpochSec(displayDate),
  )?.value

  // 走势逐条到达时只更新共享时间轴和联动，保留已经绘制的仓位与换手图层。
  useEffect(() => {
    clock.current.dates = syncTimeline
    clock.current.update?.()
  }, [syncTimeline])

  useEffect(
    () => () => {
      cleanupDataRef.current?.()
      cleanupDataRef.current = null
      chartRef.current?.remove()
      chartRef.current = null
      timelineRef.current = null
      turnoverRef.current = null
    },
    [chartHeight, resolvedTheme, rightPriceScaleWidth, embedded, fillHeight, hasSnapshot],
  )

  useEffect(() => {
    if (!container.current || !prepared?.data.length) return
    const dark = resolvedTheme === 'dark'
    const chart =
      chartRef.current ??
      createChart(container.current, {
        ...UNIFIED_CHART_INTERACTION,
        ...(fillHeight ? {} : { height: chartHeight }),
        autoSize: true,
        layout: {
          background: { type: ColorType.Solid, color: 'transparent' },
          textColor: dark ? '#a1a1aa' : '#52525b',
          fontSize: 11,
          panes: {
            separatorColor: dark ? '#3f3f46' : '#e4e4e7',
            separatorHoverColor: dark ? '#52525b' : '#d4d4d8',
          },
        },
        grid: {
          vertLines: { color: dark ? '#27272a' : '#f1f1f1' },
          horzLines: { color: dark ? '#27272a' : '#f1f1f1' },
        },
        rightPriceScale: {
          borderColor: dark ? '#3f3f46' : '#e4e4e7',
          scaleMargins: { top: 0.06, bottom: 0.06 },
          minimumWidth: rightPriceScaleWidth,
        },
        timeScale: {
          borderColor: dark ? '#3f3f46' : '#e4e4e7',
          rightOffset: 2,
          minBarSpacing: 0.001,
          timeVisible: resolution !== 'day',
          secondsVisible: resolution === 'second',
        },
      })
    chartRef.current = chart
    chart.applyOptions({
      ...UNIFIED_CHART_INTERACTION,
      leftPriceScale: {
        visible: Boolean(netPosition) || syncLeftPriceScaleWidth > 0,
        minimumWidth: syncLeftPriceScaleWidth || SYNC_LEFT_PRICE_SCALE_WIDTH,
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        scaleMargins: { top: 0.12, bottom: 0.06 },
      },
      timeScale: {
        timeVisible: resolution !== 'day',
        secondsVisible: resolution === 'second',
        tickMarkFormatter: resolution !== 'day' ? intradayTicks(timezone) : intradayTicks(),
      },
      localization: {
        locale: localeTag(),
        timeFormatter: (value: Time) => formatChartAxisTime(value, timezone),
      },
    })
    const bandColors = prepared.symbols.map((_, index) => ({
      line: allocationColor(index),
      area: `${allocationColor(index)}b8`,
    }))
    const options = {
      colors: bandColors,
      lineWidth: 1 as const,
      lineVisible: false,
      lineType: 'step' as const,
      percent: false,
      priceLineVisible: false,
      lastValueVisible: false,
      priceFormat: {
        type: 'custom' as const,
        minMove: 0.01,
        formatter: (value: number) => percent(value / 100),
      },
    }
    const segments: Array<typeof prepared.data> = [[]]
    for (const point of prepared.data) {
      if (point.complete) segments[segments.length - 1].push(point)
      else if (segments.at(-1)!.length) segments.push([])
    }
    const positives = segments
      .filter((segment) => segment.length)
      .map((segment) => {
        const series = createStackedAreaSeries(chart, options)
        series.setData(
          segment.map((point) => ({
            time: chartTime(point.date, resolution) as Time,
            values: point.values.map((value) => Math.max(0, value) * 100),
          })),
        )
        return series
      })
    const positive = positives[0]
    const hasShort = prepared.data.some((point) => point.short > 0)
    const negatives = hasShort
      ? segments
          .filter((segment) => segment.length)
          .map((segment) => {
            const series = createStackedAreaSeries(chart, options)
            series.setData(
              segment.map((point) => ({
                time: chartTime(point.date, resolution) as Time,
                values: point.values.map((value) => Math.min(0, value) * 100),
              })),
            )
            return series
          })
      : []
    positive?.createPriceLine({
      price: 0,
      color: dark ? '#d4d4d8' : '#52525b',
      lineWidth: 1,
      lineStyle: LineStyle.Solid,
      axisLabelVisible: false,
    })
    const maximum = Math.max(...prepared.data.map((point) => Math.max(point.long, point.short))) * 100
    const bound = hasShort ? Math.max(1, maximum * 1.1) : maximum <= 100 + 1e-6 ? 100 : maximum * 1.1
    const netOptions = {
      title: '',
      color: '#2563eb',
      lineStyle: LineStyle.Dashed,
      lineType: LineType.WithSteps,
      lineWidth: 2 as const,
      priceLineVisible: false,
      lastValueVisible: false,
      priceFormat: { type: 'custom' as const, formatter: (value: number) => percent(value / 100) },
      autoscaleInfoProvider: () => ({
        priceRange: { minValue: hasShort ? -bound : 0, maxValue: bound },
      }),
    }
    const netByDate = new Map<number, { series: ISeriesApi<'Line'>; value: number }>()
    const netLines: ISeriesApi<'Line'>[] = []
    for (const segment of segments.filter((items) => items.length)) {
      const net = chart.addSeries(LineSeries, {
        ...netOptions,
        pointMarkersVisible: segment.length === 1,
      })
      netLines.push(net)
      net.setData(
        segment.map((point) => ({
          time: chartTime(point.date, resolution) as Time,
          value: point.net * 100,
        })),
      )
      for (const point of segment) {
        netByDate.set(toEpochSec(point.date), { series: net, value: point.net * 100 })
      }
    }
    const timeline = timelineRef.current ?? chart.addSeries(LineSeries, netOptions)
    timelineRef.current = timeline
    timeline.applyOptions(netOptions)
    const timelinePoints = withWindowBounds(
      prepared.data.map((point) => ({ date: point.date, value: null })),
      window,
    )
    const ownDates = new Map(timelinePoints.map((point) => [toEpochSec(point.date), point.date]))
    const positionLines: ISeriesApi<'Line'>[] = []
    const positionSegments: Array<Array<{ date: string; value: number }>> = [[]]
    const lotPrecision =
      [0, 1, 2, 3, 4, 5, 6].find((precision) =>
        netPosition?.points.every(
          (point) => point.value == null || Number(point.value.toFixed(precision)) === point.value,
        ),
      ) ?? 6
    const scaleLotFormatter = numberFormat({ maximumFractionDigits: lotPrecision })
    for (const point of netPosition?.points ?? []) {
      if (!inChartWindow(point.date, window)) continue
      if (point.value === null) {
        if (positionSegments.at(-1)!.length) positionSegments.push([])
      } else positionSegments.at(-1)!.push({ date: point.date, value: point.value })
    }
    for (const segment of positionSegments.filter((points) => points.length)) {
      const line = chart.addSeries(LineSeries, {
        priceScaleId: 'left',
        color: dark ? '#fbbf24' : '#b45309',
        lineType: LineType.WithSteps,
        lineWidth: 2,
        lastValueVisible: false,
        priceLineVisible: false,
        pointMarkersVisible: segment.length === 1,
        priceFormat: {
          type: 'custom',
          minMove: 10 ** -lotPrecision,
          formatter: (value: number) =>
            msg('review.lots', { count: value, amount: scaleLotFormatter.format(value) }),
        },
      })
      line.setData(
        segment.map((point) => ({
          time: chartTime(point.date, resolution) as Time,
          value: point.value,
        })),
      )
      positionLines.push(line)
    }
    const changes =
      turnoverRef.current ??
      chart.addSeries(
        HistogramSeries,
        {
          color: '#94a3b8',
          priceLineVisible: false,
          lastValueVisible: false,
          priceFormat: { type: 'custom', formatter: (value: number) => percent(value / 100) },
        },
        1,
      )
    turnoverRef.current = changes
    changes.setData(
      prepared.data.map((point) =>
        point.dailyTurnover !== null
          ? { time: chartTime(point.date, resolution) as Time, value: point.dailyTurnover * 100 }
          : { time: chartTime(point.date, resolution) as Time },
      ),
    )
    chart.panes()[0].setStretchFactor(embedded ? 4.5 : 4)
    chart.panes()[1].setStretchFactor(1)
    highlightRef.current = (symbol) => {
      const focused = prepared.symbols.indexOf(symbol ?? '')
      const assetColors = bandColors.map((color, index) =>
        focused < 0
          ? color
          : index === focused
            ? { line: allocationColor(index, true), area: `${allocationColor(index, true)}e6` }
            : { line: color.line, area: `${color.line}18` },
      )
      positives.forEach((series) => series.applyOptions({ colors: assetColors }))
      negatives.forEach((series) => series.applyOptions({ colors: assetColors }))
    }
    applyLayers.current = () => {
      const shown = layersRef.current
      for (const line of [...positives, ...negatives]) line.applyOptions({ visible: shown.bands })
      for (const line of netLines) line.applyOptions({ visible: shown.net })
      for (const line of positionLines) line.applyOptions({ visible: shown.lots })
      changes.applyOptions({ visible: shown.turnover })
    }
    applyLayers.current()
    const axis = clock.current
    let disconnectSync: (() => void) | undefined
    axis.update = () => {
      disconnectSync?.()
      const dates = new Map(ownDates)
      for (const date of axis.dates ?? []) dates.set(toEpochSec(date), date)
      for (const { date } of netPosition?.points ?? []) {
        if (inChartWindow(date, window)) dates.set(toEpochSec(date), date)
      }
      timeline.setData(
        [...dates.entries()]
          .sort(([a], [b]) => a - b)
          .map(([at, date]) => ({ time: (resolution === 'day' ? chartTime(date, resolution) : at) as Time })),
      )
      disconnectSync = connectSync(
        chart,
        timeline,
        (date) => {
          const point = netByDate.get(toEpochSec(date))
          return point ? { time: chartTime(date, resolution) as Time, ...point } : null
        },
        (event) => setHoverDate(formatChartTime(event.time)),
      )
    }
    axis.update()
    const tap = chartTapGuard(chart.chartElement())
    const handleClick = (event: import('lightweight-charts').MouseEventParams<Time>) => {
      if (!tap.isTap()) return
      const clickedDate = formatChartTime(event.time)
      if (!clickedDate) return
      setSelectedDate(clickedDate)
      onDateChangeRef.current?.(clickedDate)
      onPointSelectRef.current?.(clickedDate)
      const point = byTime.get(toEpochSec(clickedDate))
      const price =
        event.point && event.paneIndex === 0 ? (positive?.coordinateToPrice(event.point.y) ?? null) : null
      const index = point?.complete && price !== null ? allocationBandAt(point.values, price / 100) : null
      if (index !== null) setFocusSymbol(prepared.symbols[index])
    }
    chart.subscribeClick(handleClick)
    if (chartOnly) chart.subscribeDblClick(handleClick)
    let cleaned = false
    const cleanup = () => {
      if (cleaned) return
      cleaned = true
      axis.update = undefined
      disconnectSync?.()
      tap.dispose()
      chart.unsubscribeClick(handleClick)
      if (chartOnly) chart.unsubscribeDblClick(handleClick)
      highlightRef.current = null
      applyLayers.current = null
      for (const plotted of [...positives, ...negatives, ...netLines, ...positionLines]) {
        chart.removeSeries(plotted)
      }
      if (cleanupDataRef.current === cleanup) cleanupDataRef.current = null
    }
    cleanupDataRef.current = cleanup
    return cleanup
  }, [
    localeChoice,
    chartOnly,
    chartHeight,
    prepared,
    resolvedTheme,
    hasSnapshot,
    estimated,
    rightPriceScaleWidth,
    embedded,
    fillHeight,
    connectSync,
    resolution,
    timezone,
    window,
    byTime,
    syncLeftPriceScaleWidth,
    netPosition,
  ])

  useEffect(() => {
    highlightRef.current?.(focusSymbol)
  }, [focusSymbol, prepared, resolvedTheme])

  /** 轴标签的实际宽度随手数精度变化，将测量结果回传给同组收益与回撤图。 */
  useEffect(() => {
    const chart = chartRef.current
    if (!chart || !container.current || !netPosition || !onLeftPriceScaleWidthChange) return
    let frame = 0
    const reportWidth = () => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(() => {
        const width = chart.priceScale('left').width()
        if (width > syncLeftPriceScaleWidth) onLeftPriceScaleWidthChange(width)
      })
    }
    const observer = new ResizeObserver(reportWidth)
    observer.observe(container.current)
    chart.timeScale().subscribeVisibleLogicalRangeChange(reportWidth)
    reportWidth()
    return () => {
      observer.disconnect()
      cancelAnimationFrame(frame)
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(reportWidth)
    }
  }, [netPosition, onLeftPriceScaleWidthChange, syncLeftPriceScaleWidth, prepared, resolvedTheme])

  if (result.error) {
    return (
      <p role="alert" className="text-sm text-destructive">
        {result.error}
      </p>
    )
  }
  if (!prepared || !snapshot) {
    return (
      <p className="text-sm text-muted-foreground">
        {chosenDate
          ? msg('review.noSavedPositionSnapshotFor', { v0: chosenDate })
          : msg('review.noPositionWeightSnapshots')}
      </p>
    )
  }

  const observed = snapshots !== undefined
  const assetLabel = scope === 'notional' ? msg('review.contractInstrument') : msg('terms.instrument')
  const activeRows = [...(detailSnapshot?.rows ?? [])]
    .filter((row) => Math.abs(row.weight) >= activeWeightThreshold)
    .sort((a, b) => Math.abs(b.weight) - Math.abs(a.weight))
  const filtered = activeRows.filter(
    (row) =>
      row.symbol.toLowerCase().includes(search.toLowerCase()) &&
      (!prepared.signed ||
        direction === 'active' ||
        (direction === 'long' ? row.weight > 0 : row.weight < 0)),
  )
  const selectedTurnover = detailSnapshot?.dailyTurnover

  /** 单一统一持仓明细表：按权重降序排列，支持搜索、方向过滤与点击高亮左侧堆积带。 */
  const renderUnifiedHoldings = (compact: boolean) => {
    const snapshot = detailSnapshot
    if (!snapshot) {
      if (compact) {
        return (
          <div
            className="flex min-h-0 flex-1 flex-col"
            aria-label={msg('review.positionDetailsForSelectedDay')}
          >
            <div className="cockpit-pane-header">
              <h4 className="text-xs font-medium tracking-wide text-muted-foreground">
                {msg('review.positionsOnSelectedDay')}
              </h4>
              <span className="font-mono text-xs tabular-nums">{detailDate}</span>
            </div>
            <p className="px-3 py-3 text-xs text-muted-foreground" role="status">
              {msg('review.noSavedPositionSnapshotFor', { v0: detailDate })}
            </p>
          </div>
        )
      }
      return (
        <div
          className="px-4 py-3 text-xs text-muted-foreground"
          role="status"
          aria-label={msg('review.positionDetailsForSelectedDay')}
        >
          {msg('review.noSavedPositionSnapshotFor', { v0: detailDate })}
        </div>
      )
    }
    return (
      <div
        className={compact ? 'flex h-full min-h-0 flex-1 flex-col' : 'space-y-3 border-t pt-4'}
        aria-label={msg('review.positionDetailsForSelectedDay')}
      >
        {compact ? (
          <>
            <div className="cockpit-pane-header">
              <h4 className="min-w-0 truncate text-xs font-medium tracking-wide text-muted-foreground">
                {msg('review.positionsOnSelectedDay2', { v0: filtered.length, v1: activeRows.length })}
              </h4>
              <div className="flex shrink-0 items-center gap-1.5">
                <span className="whitespace-nowrap font-mono text-xs font-medium tabular-nums">
                  {snapshot.date}
                </span>
                {renderDateActions()}
              </div>
            </div>
            <div
              className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-border/60 px-3 py-1 text-xs text-muted-foreground"
              role="status"
              aria-label={msg('review.positionExposure')}
            >
              {prepared.signed && (
                <span>
                  {msg('review.long', { v0: ' ' })}
                  <strong className="font-mono font-medium text-foreground">
                    {percent(snapshot.complete ? snapshot.long : null)}
                  </strong>
                </span>
              )}
              {prepared.signed && (
                <span>
                  {msg('review.short', { v0: ' ' })}
                  <strong className="font-mono font-medium text-foreground">
                    {percent(snapshot.complete ? snapshot.short : null)}
                  </strong>
                </span>
              )}
              <span>
                {msg('review.netExposure', { v0: ' ' })}
                <strong className="font-mono font-medium text-foreground">
                  {percent(snapshot.complete ? snapshot.net : null)}
                </strong>
              </span>
              {selectedTurnover != null && (
                <span>
                  {msg('review.dailyTurnover', { v0: ' ' })}
                  <strong className="font-mono font-medium text-foreground">
                    {percent(selectedTurnover)}
                  </strong>
                </span>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-2 border-b border-border/60 px-3 py-1">
              <Input
                className="h-7 flex-1 text-xs"
                placeholder={msg('review.searchCode', { v0: assetLabel })}
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
              {prepared.signed && (
                <Select
                  value={direction}
                  onValueChange={(value) => {
                    if (value) setDirection(value)
                  }}
                >
                  <SelectTrigger aria-label={msg('review.positionSide')} className="h-7 w-24 text-xs">
                    <SelectValue>{directionLabels[direction]}</SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    {Object.entries(directionLabels).map(([value, label]) => (
                      <SelectItem key={value} value={value}>
                        {label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            </div>
            <div className="max-h-64 min-h-0 flex-1 overflow-y-auto px-2" data-testid="holdings-scroll">
              <Table>
                <TableHeader className="sticky top-0 z-10 bg-background">
                  <TableRow className="hover:bg-transparent">
                    <TableHead className="h-8 px-2 text-xs">{assetLabel}</TableHead>
                    {prepared.signed && (
                      <TableHead className="h-8 px-2 text-xs">{msg('common.side')}</TableHead>
                    )}
                    <TableHead className="h-8 px-2 text-right text-xs">{msg('common.weight')}</TableHead>
                    <TableHead className="h-8 px-2 text-right text-xs">
                      {msg('review.shareOfExposure')}
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filtered.map((row) => (
                    <TableRow key={row.symbol} className="border-border/50">
                      <TableCell className="max-w-[140px] py-1.5 px-2">
                        <AssetLabel {...row} focused={focusSymbol === row.symbol} onSelect={setFocusSymbol} />
                        {onInstrumentSelect && (
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-5 px-1 text-xs"
                            onClick={() => onInstrumentSelect(row.symbol)}
                          >
                            {msg('review.activity')}
                          </Button>
                        )}
                      </TableCell>
                      {prepared.signed && (
                        <TableCell className="py-1.5 px-2 text-xs text-muted-foreground">
                          {row.weight > 0 ? msg('terms.long') : msg('terms.short')}
                        </TableCell>
                      )}
                      <TableCell className="py-1.5 px-2 text-right font-mono text-xs tabular-nums">
                        {percent(row.weight, true)}
                      </TableCell>
                      <TableCell className="py-1.5 px-2 text-right font-mono text-xs tabular-nums text-muted-foreground">
                        {percent(snapshot.gross ? Math.abs(row.weight) / snapshot.gross : null, true)}
                      </TableCell>
                    </TableRow>
                  ))}
                  {!filtered.length && (
                    <TableRow>
                      <TableCell
                        colSpan={prepared.signed ? 4 : 3}
                        className="py-6 text-center text-xs text-muted-foreground"
                      >
                        {activeRows.length
                          ? msg('review.noPositionsMatchTheseFilters')
                          : snapshot.complete
                            ? msg('review.noOpenPositionsAtDayEnd')
                            : msg('review.positionsOnThisDateAreUnconfirmed')}
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
            </div>
          </>
        ) : (
          <>
            <div className="flex flex-wrap items-center gap-3">
              <h3 className="text-sm font-medium">{msg('review.dailyPositions', { v0: snapshot.date })}</h3>
              <Input
                className="h-8 w-44"
                placeholder={msg('review.searchCode', { v0: assetLabel })}
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
              {prepared.signed && (
                <Select
                  value={direction}
                  onValueChange={(value) => {
                    if (value) setDirection(value)
                  }}
                >
                  <SelectTrigger aria-label={msg('review.positionSide')}>
                    <SelectValue>{directionLabels[direction]}</SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    {Object.entries(directionLabels).map(([value, label]) => (
                      <SelectItem key={value} value={value}>
                        {label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
              <span className="text-xs text-muted-foreground">
                {msg('review.ofPositions', { v0: filtered.length, v1: activeRows.length })}
              </span>
            </div>
            <div className="max-h-80 overflow-auto">
              <Table>
                <TableHeader className="sticky top-0 bg-background">
                  <TableRow>
                    <TableHead>{assetLabel}</TableHead>
                    {prepared.signed && <TableHead>{msg('common.side')}</TableHead>}
                    <TableHead className="text-right">{msg('review.positionWeight')}</TableHead>
                    <TableHead className="text-right">{msg('review.shareOfGrossExposure')}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {filtered.map((row) => (
                    <TableRow key={row.symbol}>
                      <TableCell>
                        <AssetLabel {...row} focused={focusSymbol === row.symbol} onSelect={setFocusSymbol} />
                        {onInstrumentSelect && (
                          <Button
                            variant="ghost"
                            size="sm"
                            className="h-5 px-1 text-xs"
                            onClick={() => onInstrumentSelect(row.symbol)}
                          >
                            {msg('review.activity')}
                          </Button>
                        )}
                      </TableCell>
                      {prepared.signed && (
                        <TableCell>{row.weight > 0 ? msg('terms.long') : msg('terms.short')}</TableCell>
                      )}
                      <TableCell className="text-right font-mono tabular-nums">
                        {percent(row.weight, true)}
                      </TableCell>
                      <TableCell className="text-right font-mono tabular-nums">
                        {percent(snapshot.gross ? Math.abs(row.weight) / snapshot.gross : null, true)}
                      </TableCell>
                    </TableRow>
                  ))}
                  {!filtered.length && (
                    <TableRow>
                      <TableCell colSpan={prepared.signed ? 4 : 3} className="text-muted-foreground">
                        {activeRows.length
                          ? msg('review.noPositionsMatchTheseFilters')
                          : snapshot.complete
                            ? msg('review.noOpenPositionsAtDayEnd')
                            : msg('review.positionsOnThisDateAreUnconfirmed')}
                      </TableCell>
                    </TableRow>
                  )}
                </TableBody>
              </Table>
            </div>
          </>
        )}
      </div>
    )
  }

  /** 日期和定位动作统一跟随右侧当前持仓，独立模式复用相同按钮。 */
  function renderDateActions() {
    return (
      <>
        {focusSymbol && (
          <Button variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => setFocusSymbol(null)}>
            {msg('review.clearFocus')}
          </Button>
        )}
        {chosenDate !== latestDate && (
          <Button variant="ghost" size="sm" className="h-7 px-2 text-xs" onClick={() => selectDate(null)}>
            {msg('review.backToLatest')}
          </Button>
        )}
        {snapshot?.complete && snapshot.gross < activeWeightThreshold && latestActiveDate && (
          <Button
            variant="outline"
            size="sm"
            className="h-7 px-2 text-xs"
            onClick={() => selectDate(latestActiveDate)}
          >
            {msg('review.daysWithPositions')}
          </Button>
        )}
      </>
    )
  }

  const layerChoices = (
    <div className="flex min-w-0 items-center gap-1 overflow-x-auto">
      {(
        [
          ['bands', msg('review.portfolioPositions')],
          ['net', msg('terms.netExposure')],
          ['turnover', msg('review.twoWayTurnover')],
          ...(netPosition ? [['lots', msg('review.netLots')]] : []),
        ] as Array<[keyof typeof layers, string]>
      ).map(([key, label]) => (
        <ChartChoice
          key={key}
          selected={layers[key]}
          onClick={() => setLayers((previous) => ({ ...previous, [key]: !previous[key] }))}
        >
          {label}
        </ChartChoice>
      ))}
    </div>
  )
  if (embedded) {
    return (
      <div
        className={fillHeight ? 'flex min-h-0 flex-1 flex-col gap-2.5' : 'space-y-2.5'}
        data-testid="allocation-dashboard"
      >
        {toolbarHost ? createPortal(layerChoices, toolbarHost) : layerChoices}
        {!snapshot.complete && (
          <p
            role="status"
            className="mx-2 border-l-2 border-amber-500 px-3 py-2 text-xs text-amber-700 dark:text-amber-400"
          >
            {msg('review.positionMetricsAreUnavailable', {
              v0: snapshot.date,
              v1: snapshot.reason ?? msg('review.positionValuationUnconfirmed'),
            })}
          </p>
        )}
        {observed &&
          !prepared.data.some((point, index) => point.complete && prepared.data[index + 1]?.complete) && (
            <p className="px-2 text-xs text-muted-foreground">
              {msg('review.insufficientConsecutiveSnapshotsForStackedChart')}
            </p>
          )}
        <ChartContextMenu
          chartRef={chartRef}
          className={fillHeight ? 'min-h-[180px] flex-1 xl:min-h-0' : undefined}
          style={fillHeight ? undefined : { height: chartHeight }}
        >
          {/* 外层分配高度，自动尺寸画布只读取绘图区，不参与父容器定高。 */}
          <div
            ref={container}
            className="absolute inset-0"
            aria-label={
              scope === 'notional'
                ? msg('review.stackedNotionalExposureByContract')
                : msg('review.stackedPositionsByInstrument')
            }
          />
          {netPosition && (
            <div
              className="pointer-events-none absolute top-1 z-10 flex flex-wrap gap-x-3 bg-background/85 px-1 text-[11px]"
              style={{ left: syncLeftPriceScaleWidth || SYNC_LEFT_PRICE_SCALE_WIDTH }}
              aria-label={msg('review.notionalExposureAndNetLots')}
            >
              <span>
                {msg('review.notionalExposure', {
                  v0: percent(displayPoint?.complete ? displayPoint.net : null),
                })}
              </span>
              <span className="text-amber-700 dark:text-amber-400">
                {msg('review.netLots2', {
                  v0: displayPosition == null ? '—' : lotFormatter().format(displayPosition),
                })}
              </span>
            </div>
          )}
        </ChartContextMenu>
        {!chartOnly &&
          (sidebarHost
            ? createPortal(renderUnifiedHoldings(true), sidebarHost)
            : renderUnifiedHoldings(false))}
        {extraDetails &&
          (footerHost ? (
            createPortal(extraDetails, footerHost)
          ) : (
            <div className="mx-2 border-t pt-3">{extraDetails}</div>
          ))}
      </div>
    )
  }

  return (
    <div className="space-y-5" data-testid="allocation-dashboard">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p className="text-xs text-muted-foreground">
          {msg('review.netExposureTurnover', {
            v0: displayPoint?.date ?? '—',
            v1: percent(displayPoint?.complete ? displayPoint.net : null),
            v2: percent(displayPoint?.dailyTurnover),
          })}
        </p>
        <div className="flex flex-wrap items-center gap-2">{renderDateActions()}</div>
      </div>
      {!snapshot.complete && (
        <p
          role="status"
          className="border-l-2 border-amber-500 px-4 py-3 text-sm text-amber-700 dark:text-amber-400"
        >
          {msg('review.positionMetricsAreUnavailable', {
            v0: snapshot.date,
            v1: snapshot.reason ?? msg('review.positionValuationUnconfirmed'),
          })}
        </p>
      )}
      <div
        className="grid gap-x-10 gap-y-4 lg:grid-cols-3"
        role="status"
        aria-label={msg('review.positionExposure')}
      >
        <SummaryTable
          rows={[
            [msg('review.longExposure'), percent(snapshot.complete ? snapshot.long : null)],
            [msg('review.shortExposure'), percent(snapshot.complete ? snapshot.short : null)],
            [msg('terms.netExposure'), percent(snapshot.complete ? snapshot.net : null)],
            [msg('terms.grossExposure'), percent(snapshot.complete ? snapshot.gross : null)],
          ]}
        />
        <SummaryTable
          rows={[
            [msg('review.viewDate'), snapshot.date],
            [
              estimated
                ? msg('review.estimatedAtUtc')
                : observed
                  ? msg('review.snapshotTimeUtc')
                  : msg('review.lastRebalance'),
              observed
                ? (snapshots?.find((item) => item.date === snapshot.date)?.at ?? msg('review.noSnapshotsYet'))
                : (snapshot.targetDate ?? msg('review.noRebalancesYet')),
            ],
            [msg('review.longCount', { v0: assetLabel }), snapshot.complete ? snapshot.longs.length : '—'],
            [msg('review.shortCount', { v0: assetLabel }), snapshot.complete ? snapshot.shorts.length : '—'],
            [
              msg('review.heldCount', { v0: assetLabel }),
              snapshot.complete ? snapshot.longs.length + snapshot.shorts.length : '—',
            ],
          ]}
        />
        <SummaryTable
          rows={[
            [
              msg('review.largestLong'),
              snapshot.longs[0] ? `${snapshot.longs[0].symbol} · ${percent(snapshot.longs[0].weight)}` : '—',
            ],
            [
              msg('review.largestShort'),
              snapshot.shorts[0]
                ? `${snapshot.shorts[0].symbol} · ${percent(snapshot.shorts[0].weight)}`
                : '—',
            ],
            [
              msg('review.topTenShareOfGrossExposure'),
              percent(snapshot.complete ? snapshot.topTenShare : null),
            ],
            [
              estimated
                ? msg('review.estimatedDailyTwoWayTurnover')
                : msg('review.actualDailyTwoWayTurnover'),
              percent(selectedTurnover),
            ],
          ]}
        />
      </div>
      <div className="min-w-0 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-medium">
            {scope === 'notional'
              ? msg('review.notionalExposureHistoryByContract')
              : msg('review.positionHistoryByInstrument')}
          </h3>
          {focusSymbol && (
            <Button variant="ghost" size="sm" onClick={() => setFocusSymbol(null)}>
              {msg('review.clearFocus')}
            </Button>
          )}
        </div>
        {observed &&
          !prepared.data.some((point, index) => point.complete && prepared.data[index + 1]?.complete) && (
            <p className="text-xs text-muted-foreground">
              {msg('review.insufficientConsecutiveSnapshotsForStackedChart')}
            </p>
          )}
        <ChartContextMenu chartRef={chartRef}>
          <div
            ref={container}
            style={{ height: chartHeight }}
            aria-label={
              scope === 'notional'
                ? msg('review.stackedNotionalExposureByContract')
                : msg('review.stackedPositionsByInstrument')
            }
          />
        </ChartContextMenu>
      </div>
      {renderUnifiedHoldings(false)}
    </div>
  )
}
