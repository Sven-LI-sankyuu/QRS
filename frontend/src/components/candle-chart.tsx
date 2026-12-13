import type { PlotLine } from './review-layers'
import { tradeColor } from '@/lib/activity'
/** 原生蜡烛图复用全站手势、视口与日期锁定，只把标记接到实际 K 线上。 */
import { useEffect, useMemo, useRef } from 'react'
import {
  CandlestickSeries,
  ColorType,
  LineSeries,
  PriceScaleMode,
  createChart,
  createSeriesMarkers,
  type IChartApi,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type Time,
} from 'lightweight-charts'
import { ChartContextMenu } from '@/components/chart-context-menu'
import { useAppearance } from '@/components/themes/theme-provider'
import { readMarketPalette } from '@/lib/market-colors'
import {
  chartTapGuard,
  formatChartTime,
  formatChartAxisTime,
  UNIFIED_CHART_INTERACTION,
  useChartSync,
  type ChartTimeRange,
} from '@/lib/chart-sync'
import { chartTime, toEpochSec } from '@/lib/chart-window'
import type { CandleBar } from '@/lib/market-review'
import type { ActivityMarker } from '@/lib/activity'
import type { ChartScaleMode } from '@/components/time-range-bar'

export function CandleChart({
  bars,
  layers,
  markers,
  daily,
  timeline,
  visibleTimeRange,
  onVisibleTimeRangeChange,
  hoveredDate,
  onHoverDate,
  onDateSelect,
  fitTrigger,
  timezone,
  scaleMode,
}: {
  bars: CandleBar[]
  layers?: PlotLine[]
  markers: ActivityMarker[]
  daily: boolean
  timeline: readonly string[]
  visibleTimeRange: ChartTimeRange | null
  onVisibleTimeRangeChange: (range: ChartTimeRange | null) => void
  hoveredDate: string | null
  onHoverDate?: (date: string | null) => void
  onDateSelect: (date: string) => void
  fitTrigger: number
  timezone: string
  scaleMode: ChartScaleMode
}) {
  const selectRef = useRef(onDateSelect)
  useEffect(() => {
    selectRef.current = onDateSelect
  }, [onDateSelect])
  const container = useRef<HTMLDivElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const candles = useRef<ISeriesApi<'Candlestick'> | null>(null)
  const timelineRef = useRef<ISeriesApi<'Line'> | null>(null)
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null)
  const signatures = useRef({ candles: '', timeline: '' })
  const { resolvedTheme, marketColorConvention } = useAppearance()
  const resolution = daily ? 'day' : 'minute'
  const points = useMemo(
    () => new Map(bars.map((bar) => [toEpochSec(daily ? bar.session_date : bar.close_at), bar])),
    [bars, daily],
  )
  const connectSync = useChartSync({
    visibleTimeRange,
    onVisibleTimeRangeChange,
    hoveredDate,
    onHoverDate,
    fitTrigger,
    syncTimeline: timeline,
  })

  useEffect(() => {
    if (!container.current) return
    const chart = createChart(container.current, {
      ...UNIFIED_CHART_INTERACTION,
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: 'transparent' }, attributionLogo: false },
      rightPriceScale: {
        minimumWidth: 84,
        borderVisible: false,
        scaleMargins: { top: 0.18, bottom: 0.18 },
      },
      leftPriceScale: { visible: true, minimumWidth: 58, borderVisible: false },
      timeScale: { borderVisible: false, minBarSpacing: 0.01 },
    })
    chartRef.current = chart
    candles.current = chart.addSeries(CandlestickSeries, { priceLineVisible: false })
    timelineRef.current = chart.addSeries(LineSeries, {
      priceScaleId: 'left',
      lastValueVisible: false,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
    })
    markersRef.current = createSeriesMarkers(candles.current, [], { autoScale: false })
    return () => {
      markersRef.current?.detach()
      chart.remove()
      chartRef.current = null
      candles.current = null
      timelineRef.current = null
      markersRef.current = null
      signatures.current = { candles: '', timeline: '' }
    }
  }, [])

  useEffect(() => {
    const chart = chartRef.current
    const series = candles.current
    if (!chart || !series || !timelineRef.current || !markersRef.current) return
    const palette = readMarketPalette()
    const dark = resolvedTheme === 'dark'
    chart.priceScale('right').applyOptions({
      mode: scaleMode === 'logarithmic' ? PriceScaleMode.Logarithmic : PriceScaleMode.Normal,
    })
    chart.applyOptions({
      layout: { textColor: dark ? '#a1a1aa' : '#52525b', fontSize: 11 },
      grid: {
        vertLines: { color: dark ? '#ffffff0a' : '#00000009' },
        horzLines: { color: dark ? '#ffffff0a' : '#00000009' },
      },
      timeScale: {
        timeVisible: !daily,
        secondsVisible: false,
        tickMarkFormatter: !daily
          ? (value: Time, type: number) =>
              typeof value === 'number'
                ? new Intl.DateTimeFormat('zh-CN', {
                    timeZone: timezone,
                    ...(type >= 3
                      ? { hour: '2-digit', minute: '2-digit', hour12: false }
                      : { month: '2-digit', day: '2-digit' }),
                  }).format(new Date(Number(value) * 1000))
                : (formatChartTime(value) ?? '')
          : undefined,
      },
      localization: {
        locale: 'zh-CN',
        timeFormatter: (value: Time) => formatChartAxisTime(value, timezone),
      },
    })
    series.applyOptions({
      upColor: palette.up,
      downColor: palette.down,
      borderUpColor: palette.up,
      borderDownColor: palette.down,
      wickUpColor: palette.up,
      wickDownColor: palette.down,
    })
    const data = bars.map((bar) => ({
      time: chartTime(daily ? bar.session_date : bar.close_at, resolution) as Time,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    }))
    const signature = JSON.stringify(data)
    if (signature !== signatures.current.candles) {
      series.setData(data)
      signatures.current.candles = signature
    }
    const times = timeline.map((date) => ({ time: chartTime(date, resolution) as Time }))
    const timelineSignature = JSON.stringify(times)
    if (timelineSignature !== signatures.current.timeline) {
      timelineRef.current.setData(times)
      signatures.current.timeline = timelineSignature
    }
    const updateMarkers = () => {
      let previousX = -Infinity
      markersRef.current?.setMarkers(
        [...markers]
          .filter((marker) => points.has(toEpochSec(marker.date)))
          .sort((a, b) => toEpochSec(a.date) - toEpochSec(b.date))
          .map((marker) => {
            const time = chartTime(marker.date, resolution) as Time
            const x = chart.timeScale().timeToCoordinate(time)
            const text = x !== null && x - previousX >= 44
            if (text && x !== null) previousX = x
            return {
              time,
              position: marker.kind === 'buy' ? ('belowBar' as const) : ('aboveBar' as const),
              shape:
                marker.kind === 'buy'
                  ? ('arrowUp' as const)
                  : marker.kind === 'sell'
                    ? ('arrowDown' as const)
                    : ('circle' as const),
              color: tradeColor(marker.kind, dark),
              text: text ? marker.text : '',
              size: text ? 0.7 : 0.3,
            }
          }),
      )
    }
    const disconnect = connectSync(chart, (date) => {
      const bar = points.get(toEpochSec(date))
      return bar
        ? {
            time: chartTime(daily ? bar.session_date : bar.close_at, resolution) as Time,
            value: bar.close,
            series,
          }
        : null
    })
    const tap = chartTapGuard(chart.chartElement())
    const click = (event: { time?: Time }) => {
      const at = event.time ? formatChartTime(event.time) : null
      if (at && tap.isTap() && points.has(toEpochSec(at))) selectRef.current(at)
    }
    chart.subscribeClick(click)
    updateMarkers()
    chart.timeScale().subscribeVisibleLogicalRangeChange(updateMarkers)
    const resize = new ResizeObserver(updateMarkers)
    resize.observe(chart.chartElement())
    return () => {
      disconnect()
      tap.dispose()
      resize.disconnect()
      chart.unsubscribeClick(click)
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(updateMarkers)
    }
  }, [
    bars,
    markers,
    daily,
    timeline,
    resolution,
    points,
    resolvedTheme,
    marketColorConvention,
    timezone,
    connectSync,
    scaleMode,
  ])

  const layerSignature = JSON.stringify(layers ?? [])
  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    const drawn: ISeriesApi<'Line'>[] = []
    const panes = new Map<string, number>()
    for (const line of JSON.parse(layerSignature) as PlotLine[]) {
      const paneKey = line.unit === 'factor' ? line.id : line.unit
      if (line.pane === 'subpane' && !panes.has(paneKey)) panes.set(paneKey, panes.size + 1)
      const pane = line.pane === 'overlay' ? 0 : panes.get(paneKey)!
      const values = new Map<number, number | null>()
      for (const point of line.points) {
        const t = Date.parse(point.at)
        if (!daily && Date.parse(point.available_at) > t) continue
        values.set(t, values.has(t) && values.get(t) !== point.value ? null : point.value)
      }
      let series: ISeriesApi<'Line'> | undefined
      let segment: { time: Time; value: number }[] = []
      function flush() {
        if (!segment.length) return
        series = chart!.addSeries(
          LineSeries,
          {
            color: line.color,
            lineWidth: 1,
            priceLineVisible: false,
            lastValueVisible: false,
            pointMarkersVisible: segment.length === 1,
            crosshairMarkerRadius: 2,
          },
          pane,
        )
        series.setData(segment)
        drawn.push(series)
        segment = []
      }
      for (const bar of bars) {
        const value = values.get(Date.parse(bar.close_at))
        if (value == null) {
          flush()
          continue
        }
        segment.push({ time: chartTime(daily ? bar.session_date : bar.close_at, resolution) as Time, value })
      }
      flush()
    }
    chart.panes().forEach((p, i) => p.setStretchFactor(i ? 1 : 3))
    return () => {
      if (chartRef.current === chart) drawn.reverse().forEach((s) => chart.removeSeries(s))
    }
  }, [layerSignature, bars, daily, resolution])

  return (
    <ChartContextMenu chartRef={chartRef} className="min-h-[190px] flex-1 xl:min-h-0">
      <div ref={container} className="absolute inset-0" aria-label="单资产价格 K 线" />
    </ChartContextMenu>
  )
}
