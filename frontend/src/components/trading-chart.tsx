/** 基于 TradingView Lightweight Charts 的金融时序折线/面积图，支持多图时间轴与十字线联动。 */
import { useEffect, useRef, useState } from 'react'
import {
  BaselineSeries,
  ColorType,
  LineSeries,
  LineStyle,
  PriceScaleMode,
  createChart,
  type BaselineData,
  type IChartApi,
  type IPriceLine,
  type MouseEventParams,
  type LineData,
  type Time,
  type WhitespaceData,
} from 'lightweight-charts'
import { ChartContextMenu } from '@/components/chart-context-menu'
import { useAppearance } from '@/components/themes/theme-provider'
import { formatNumber } from '@/lib/format'
import { readMarketPalette } from '@/lib/market-colors'
import {
  formatChartTime,
  UNIFIED_CHART_INTERACTION,
  useChartSync,
  type ChartTimeRange,
} from '@/lib/chart-sync'
import {
  chartTime,
  inferResolution,
  toEpochSec,
  withWindowBounds,
  type ChartWindow,
  type TimeResolution,
} from '@/lib/chart-window'
import { ScaleModeControl, type ChartScaleMode } from '@/components/time-range-bar'

export type { ChartTimeRange } from '@/lib/chart-sync'

export type ChartSeries = {
  id?: string
  name: string
  color: string
  dashed?: boolean
  priceScaleId?: string
  unit?: '%' | 'R'
  lastValueVisible?: boolean
  priceLineVisible?: boolean
  precision?: number
  resolution?: TimeResolution
  data: Array<{ date: string; value: number | null }>
}

export function TradingChart({
  series,
  height = 320,
  fillHeight = false,
  minHeight,
  percentage = false,
  showLegend = true,
  correlation = false,
  intraday = false,
  tradeSequence = false,
  onPointSelect,
  scaleMargins,
  showCrosshairValues = false,
  hideTimeScale = false,
  rightPriceScaleWidth,
  syncLeftPriceScaleWidth = 0,
  syncTimeline,
  zeroLine = false,
  underwaterFill = false,
  visibleTimeRange,
  onVisibleTimeRangeChange,
  fitTrigger = 0,
  hoveredDate,
  onHoverDate,
  resolution,
  scaleMode,
  onScaleModeChange,
  showScaleControl = true,
  window,
}: {
  series: ChartSeries[]
  height?: number
  fillHeight?: boolean
  minHeight?: number
  percentage?: boolean
  showLegend?: boolean
  correlation?: boolean
  intraday?: boolean
  tradeSequence?: boolean
  onPointSelect?: (date: string) => void
  scaleMargins?: { top: number; bottom: number }
  showCrosshairValues?: boolean
  hideTimeScale?: boolean
  rightPriceScaleWidth?: number
  syncLeftPriceScaleWidth?: number
  syncTimeline?: readonly string[]
  zeroLine?: boolean
  underwaterFill?: boolean
  visibleTimeRange?: ChartTimeRange | null
  onVisibleTimeRangeChange?: (range: ChartTimeRange | null) => void
  fitTrigger?: number
  hoveredDate?: string | null
  onHoverDate?: (date: string | null) => void
  resolution?: TimeResolution
  scaleMode?: ChartScaleMode
  onScaleModeChange?: (value: ChartScaleMode) => void
  showScaleControl?: boolean
  window?: ChartWindow | null
}) {
  const container = useRef<HTMLDivElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const timelineRef = useRef<ReturnType<IChartApi['addSeries']> | null>(null)
  const plottedRef = useRef(
    new Map<
      string,
      {
        line: ReturnType<IChartApi['addSeries']>
        kind: 'area' | 'line'
        color: string
        signature: string
        zero?: IPriceLine
      }
    >(),
  )
  const disconnectRef = useRef<(() => void) | null>(null)
  const marginTop = scaleMargins?.top
  const marginBottom = scaleMargins?.bottom
  const [hidden, setHidden] = useState<number[]>([])
  const [hovered, setHovered] = useState<{
    series: ChartSeries[]
    values: Record<number, number>
  } | null>(null)
  const { resolvedTheme, marketColorConvention } = useAppearance()
  const [localScaleMode, setLocalScaleMode] = useState<ChartScaleMode>('linear')
  const activeScaleMode = scaleMode ?? localScaleMode
  const inferred = tradeSequence
    ? 'day'
    : inferResolution(series[0]?.data.map((point) => point.date) ?? [])
  const effectiveResolution = resolution ?? (intraday && inferred === 'day' ? 'minute' : inferred)

  const connectSync = useChartSync({
    visibleTimeRange,
    onVisibleTimeRangeChange,
    hoveredDate,
    onHoverDate,
    fitTrigger,
    syncTimeline,
  })

  useEffect(() => {
    if (!container.current) return
    const chart = createChart(container.current, {
      ...UNIFIED_CHART_INTERACTION,
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
        attributionLogo: false,
      },
    })
    chartRef.current = chart
    const plotted = plottedRef.current
    return () => {
      disconnectRef.current?.()
      disconnectRef.current = null
      chartRef.current = null
      timelineRef.current = null
      plotted.clear()
      chart.remove()
    }
  }, [])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    const dark = resolvedTheme === 'dark'
    chart.applyOptions({
      ...(fillHeight ? {} : { height }),
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
        textColor: dark ? '#a1a1aa' : '#52525b',
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: dark ? '#27272a' : '#f1f1f1' },
        horzLines: { color: dark ? '#27272a' : '#f1f1f1' },
      },
      rightPriceScale: {
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        scaleMargins:
          marginTop != null && marginBottom != null
            ? { top: marginTop, bottom: marginBottom }
            : undefined,
        minimumWidth: rightPriceScaleWidth,
      },
      leftPriceScale: {
        visible: syncLeftPriceScaleWidth > 0 || series.some((item) => item.priceScaleId === 'left'),
        minimumWidth: syncLeftPriceScaleWidth,
        ticksVisible: false,
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        scaleMargins:
          marginTop != null && marginBottom != null
            ? { top: marginTop, bottom: marginBottom }
            : undefined,
      },
      timeScale: {
        visible: !hideTimeScale,
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        timeVisible: effectiveResolution !== 'day',
        secondsVisible: effectiveResolution === 'second',
        rightOffset: 2,
        minBarSpacing: 0.001,
        tickMarkFormatter: tradeSequence ? (value: Time) => String(value) : undefined,
      },
      crosshair: {
        vertLine: { labelBackgroundColor: dark ? '#fafafa' : '#18181b' },
        horzLine: { labelBackgroundColor: dark ? '#fafafa' : '#18181b' },
      },
      ...UNIFIED_CHART_INTERACTION,
      localization: {
        priceFormatter: percentage ? (value: number) => `${value.toFixed(2)}%` : undefined,
        timeFormatter: tradeSequence ? (value: Time) => `第 ${String(value)} 笔交易` : undefined,
      },
    })
  }, [
    height,
    percentage,
    effectiveResolution,
    tradeSequence,
    resolvedTheme,
    marginTop,
    marginBottom,
    hideTimeScale,
    rightPriceScaleWidth,
    fillHeight,
    syncLeftPriceScaleWidth,
    series,
  ])

  useEffect(() => {
    chartRef.current?.priceScale('right').applyOptions({
      mode: activeScaleMode === 'logarithmic' ? PriceScaleMode.Logarithmic : PriceScaleMode.Normal,
    })
  }, [activeScaleMode])

  useEffect(() => {
    const chart = chartRef.current
    if (!chart) return
    const dark = resolvedTheme === 'dark'
    const used = new Set<string>()
    const palette = readMarketPalette()
    chart.applyOptions({
      leftPriceScale: {
        visible: syncLeftPriceScaleWidth > 0 || series.some((item) => item.priceScaleId === 'left'),
        minimumWidth: syncLeftPriceScaleWidth,
      },
    })
    const timeline = timelineRef.current ?? chart.addSeries(LineSeries, {
      lastValueVisible: false,
      priceLineVisible: false,
      crosshairMarkerVisible: false,
    })
    timelineRef.current = timeline
    timeline.applyOptions({ priceScaleId: syncLeftPriceScaleWidth > 0 ? 'left' : 'right' })
    timeline.setData((syncTimeline ?? []).map((date) => ({
      time: chartTime(date, effectiveResolution) as Time,
    })))
    const seriesIndices = new Map<ReturnType<typeof chart.addSeries>, number>()
    let zeroLineAdded = false

    series.forEach((item, index) => {
      if (hidden.includes(index)) return
      const color =
        item.color === 'var(--market-down)'
          ? palette.down
          : item.color === 'var(--market-up)'
            ? palette.up
            : item.color
      const chunks: Array<Array<LineData<Time> | WhitespaceData<Time>>> = [[]]
      const data = index === 0 && !tradeSequence ? withWindowBounds(item.data, window) : item.data
      data.forEach((point) => {
        const time = (
          tradeSequence ? Number(point.date) : chartTime(point.date, effectiveResolution)
        ) as Time
        if (point.value === null) {
          chunks[chunks.length - 1].push({ time })
          if (chunks[chunks.length - 1].some((entry) => 'value' in entry)) chunks.push([])
        } else {
          chunks[chunks.length - 1].push({ time, value: point.value })
        }
      })
      const lastPricedChunk = chunks.reduce(
        (last, data, chunkIdx) => (data.some((point) => 'value' in point) ? chunkIdx : last),
        -1,
      )
      chunks.forEach((data, chunkIndex) => {
        if (!data.length) return
        const commonOptions = {
          title: chunkIndex === lastPricedChunk && item.lastValueVisible !== false ? item.name : '',
          lastValueVisible: chunkIndex === lastPricedChunk && (item.lastValueVisible ?? true),
          priceLineVisible: chunkIndex === lastPricedChunk && (item.priceLineVisible ?? true),
          priceScaleId: item.priceScaleId ?? 'right',
          pointMarkersVisible:
            Boolean(onPointSelect) || data.filter((point) => 'value' in point).length === 1,
          autoscaleInfoProvider:
            correlation && item.priceScaleId !== 'left'
              ? () => ({ priceRange: { minValue: -1, maxValue: 1 } })
              : underwaterFill && index === 0
                ? (
                    original: () => { priceRange: { minValue: number; maxValue: number } } | null,
                  ) => {
                    const res = original()
                    if (!res) return res
                    return {
                      ...res,
                      priceRange: {
                        minValue: Math.min(res.priceRange.minValue, -0.01),
                        maxValue: 0,
                      },
                    }
                  }
                : undefined,
          priceFormat:
            percentage || item.unit
              ? {
                  type: 'custom' as const,
                  minMove: 0.01,
                  formatter: (value: number) => `${value.toFixed(2)}${item.unit ?? '%'}`,
                }
              : {
                  type: 'price' as const,
                  precision: item.precision ?? 4,
                  minMove: 10 ** -(item.precision ?? 4),
                },
        }

        const key = `${item.id ?? index}:${chunkIndex}`
        const kind = underwaterFill && index === 0 ? 'area' : 'line'
        let previous = plottedRef.current.get(key)
        if (previous && previous.kind !== kind) {
          chart.removeSeries(previous.line)
          previous = undefined
        }
        used.add(key)
        const plotted =
          previous?.line ??
          (underwaterFill && index === 0
            ? chart.addSeries(BaselineSeries, {
                ...commonOptions,
                baseValue: { type: 'price', price: 0 },
                topLineColor: color,
                topFillColor1: 'transparent',
                topFillColor2: 'transparent',
                bottomLineColor: color,
                bottomFillColor1: palette.downAreaTop,
                bottomFillColor2: palette.downAreaBottom,
                lineWidth: 2,
              })
            : chart.addSeries(LineSeries, {
                ...commonOptions,
                color,
                lineWidth: 2,
                lineStyle: item.dashed ? LineStyle.Dashed : LineStyle.Solid,
              }))
        seriesIndices.set(plotted, index)
        plotted.applyOptions({
          ...commonOptions,
          ...(kind === 'area'
            ? {
                baseValue: { type: 'price', price: 0 },
                topLineColor: color,
                topFillColor1: 'transparent',
                topFillColor2: 'transparent',
                bottomLineColor: color,
                bottomFillColor1: palette.downAreaTop,
                bottomFillColor2: palette.downAreaBottom,
              }
            : { color }),
        })
        const signature = JSON.stringify(data)
        if (!previous || previous.signature !== signature) {
          plotted.setData(data as Array<BaselineData<Time> | WhitespaceData<Time>>)
        }
        const entry = previous ?? { line: plotted, kind, signature, color: item.color }
        entry.signature = signature
        entry.color = item.color
        plottedRef.current.set(key, entry)
        if (entry.zero && (!zeroLine || chunkIndex !== lastPricedChunk)) {
          plotted.removePriceLine(entry.zero)
          delete entry.zero
        }

        if (zeroLine && !zeroLineAdded && chunkIndex === lastPricedChunk) {
          zeroLineAdded = true
          if (!entry.zero)
            entry.zero = plotted.createPriceLine({
              price: 0,
              color: dark ? 'rgba(161, 161, 170, 0.35)' : 'rgba(113, 113, 122, 0.35)',
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              axisLabelVisible: false,
            })
        }
      })
    })

    for (const [key, entry] of plottedRef.current) {
      if (!used.has(key)) {
        chart.removeSeries(entry.line)
        plottedRef.current.delete(key)
      }
    }

    const disconnectSync = connectSync(
      chart,
      (date) => {
        for (const [plotted, index] of seriesIndices) {
          const source = series[index].data.find((point) =>
            tradeSequence ? point.date === date : toEpochSec(point.date) === toEpochSec(date),
          )
          if (!source || source.value === null) continue
          const time = (tradeSequence ? Number(date) : chartTime(date, effectiveResolution)) as Time
          const logical = chart.timeScale().timeToIndex(time)
          const plottedPoint = logical == null ? null : plotted.dataByIndex(logical)
          if (!plottedPoint || !('value' in plottedPoint)) continue
          return { time, value: source.value, series: plotted }
        }
        return null
      },
      (event) => {
        if (showCrosshairValues) {
          const values: Record<number, number> = {}
          event.seriesData.forEach((point, line) => {
            const index = seriesIndices.get(line)
            if (index != null && 'value' in point) values[index] = point.value
          })
          setHovered({ series, values })
        }
      },
    )

    const handleClick = (event: MouseEventParams<Time>) => {
      if (!event.time || event.seriesData.size === 0) return
      const day = formatChartTime(event.time)
      if (day) onPointSelect?.(day)
    }
    chart.subscribeClick(handleClick)
    let cleaned = false
    const disconnect = () => {
      if (cleaned) return
      cleaned = true
      disconnectSync()
      chart.unsubscribeClick(handleClick)
      if (disconnectRef.current === disconnect) disconnectRef.current = null
    }
    disconnectRef.current = disconnect
    return disconnect
  }, [
    height,
    percentage,
    correlation,
    intraday,
    effectiveResolution,
    window,
    tradeSequence,
    resolvedTheme,
    series,
    hidden,
    onPointSelect,
    marginTop,
    marginBottom,
    showCrosshairValues,
    hideTimeScale,
    rightPriceScaleWidth,
    syncLeftPriceScaleWidth,
    syncTimeline,
    zeroLine,
    underwaterFill,
    fillHeight,
    connectSync,
  ])

  useEffect(() => {
    const palette = readMarketPalette()
    for (const entry of plottedRef.current.values()) {
      const color =
        entry.color === 'var(--market-down)'
          ? palette.down
          : entry.color === 'var(--market-up)'
            ? palette.up
            : entry.color
      if (entry.kind === 'area') {
        entry.line.applyOptions({
          lineColor: color,
          topColor: palette.downAreaTop,
          bottomColor: palette.downAreaBottom,
        })
      } else if (entry.color.startsWith('var(--market-')) {
        entry.line.applyOptions({ color })
      }
    }
  }, [marketColorConvention, resolvedTheme])

  return (
    <div className={fillHeight ? 'flex min-h-0 flex-1 flex-col' : undefined}>
      {showScaleControl && (scaleMode === undefined || onScaleModeChange) && (
        <div className="mb-1 flex shrink-0 justify-end">
          <ScaleModeControl
            value={activeScaleMode}
            onChange={onScaleModeChange ?? setLocalScaleMode}
          />
        </div>
      )}
      {showLegend && (
        <div className="mb-2 flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted-foreground">
          {series.map((item, index) => (
            <button
              type="button"
              aria-pressed={!hidden.includes(index)}
              onClick={() =>
                setHidden(
                  hidden.includes(index)
                    ? hidden.filter((value) => value !== index)
                    : [...hidden, index],
                )
              }
              className={`flex items-center gap-1.5 ${hidden.includes(index) ? 'opacity-40' : ''}`}
              key={item.id ?? `${item.name}-${index}`}
            >
              <span className="size-2 rounded-full" style={{ backgroundColor: item.color }} />
              {item.name}
              {hovered?.series === series && hovered.values[index] != null && (
                <span className="font-mono tabular-nums">
                  {formatNumber(hovered.values[index], item.precision ?? 4)}
                  {item.unit}
                </span>
              )}
            </button>
          ))}
        </div>
      )}
      <ChartContextMenu
        chartRef={chartRef}
        className={fillHeight ? 'min-h-0 flex-1' : undefined}
        style={fillHeight ? { minHeight: minHeight ?? height } : { height }}
      >
        {/* 绘图区先由布局定高；画布脱离文档流，避免自动尺寸反过来撑高父容器。 */}
        <div ref={container} className="absolute inset-0" />
      </ChartContextMenu>
    </div>
  )
}
