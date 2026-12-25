import { createChart } from '@/lib/lightweight-chart'
import { msg, useLocale } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
import { tradeColor } from '@/lib/activity'
/** 基于 TradingView Lightweight Charts 的金融时序折线/面积图，支持多图时间轴与十字线联动。 */
import { useEffect, useMemo, useRef, useState } from 'react'
import {
  BaselineSeries,
  ColorType,
  LineSeries,
  LineStyle,
  LineType,
  PriceScaleMode,
  createSeriesMarkers,
  type ISeriesMarkersPluginApi,
  type BaselineData,
  type IChartApi,
  type IPriceLine,
  type MouseEventParams,
  type LineData,
  type Time,
  type WhitespaceData,
} from 'lightweight-charts'
import { ChartChoice } from '@/components/chart-choice'
import { ChartContextMenu } from '@/components/chart-context-menu'
import { useAppearance } from '@/components/themes/theme-provider'
import { formatNumber } from '@/lib/format'
import { readMarketPalette } from '@/lib/market-colors'
import {
  formatChartTime,
  formatChartAxisTime,
  intradayTicks,
  chartTapGuard,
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
import type { AccountFill, ActivityMarker } from '@/lib/activity'

export type { ChartTimeRange } from '@/lib/chart-sync'
const EMPTY_MARKERS: ActivityMarker[] = []

export type ChartSeries = {
  id?: string
  markers?: ActivityMarker[]
  sparse?: boolean
  name: string
  color: string
  dashed?: boolean
  lowerPane?: boolean
  priceScaleId?: string
  unit?: '%' | 'R'
  lastValueVisible?: boolean
  priceLineVisible?: boolean
  precision?: number
  steps?: boolean
  resolution?: TimeResolution
  data: Array<{ date: string; value: number | null }>
}

export function TradingChart({
  series: inputSeries,
  height = 320,
  fillHeight = false,
  minHeight,
  percentage = false,
  showLegend = true,
  correlation = false,
  intraday = false,
  tradeSequence,
  timezone,
  onPointSelect,
  onSeriesSelect,
  onDateSelect,
  markers = EMPTY_MARKERS,
  accountFills,
  scaleMargins,
  showCrosshairValues = false,
  hideTimeScale = false,
  fixLeftEdge = false,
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
  showScaleControl = false,
  showVisibleEndLabel = false,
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
  tradeSequence?: 'trade' | 'slice'
  timezone?: string
  onSeriesSelect?: (id: string, day: string) => void
  onPointSelect?: (date: string) => void
  onDateSelect?: (date: string) => void
  markers?: ActivityMarker[]
  accountFills?: AccountFill[]
  scaleMargins?: { top: number; bottom: number }
  showCrosshairValues?: boolean
  hideTimeScale?: boolean
  fixLeftEdge?: boolean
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
  showVisibleEndLabel?: boolean
  window?: ChartWindow | null
}) {
  const localeChoice = useLocale()
  // 调用方可重建等值数组；交互只更新十字线，不重新配置或重连数据层。
  const seriesSignature = JSON.stringify(inputSeries)
  const series = useMemo<ChartSeries[]>(() => JSON.parse(seriesSignature), [seriesSignature])
  const callbacks = useRef({ onPointSelect, onDateSelect, onSeriesSelect })
  useEffect(() => {
    callbacks.current = { onPointSelect, onDateSelect, onSeriesSelect }
  }, [onPointSelect, onDateSelect, onSeriesSelect])
  const container = useRef<HTMLDivElement>(null)
  const sellRow = useRef<SVGPathElement>(null)
  const buyRow = useRef<SVGPathElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const timelineRef = useRef<ReturnType<IChartApi['addSeries']> | null>(null)
  const timelineSignatureRef = useRef<string | null>(null)
  const plottedRef = useRef(
    new Map<
      string,
      {
        line: ReturnType<IChartApi['addSeries']>
        kind: 'area' | 'line'
        color: string
        signature: string
        zero?: IPriceLine
        markers?: ISeriesMarkersPluginApi<Time>
      }
    >(),
  )
  const disconnectRef = useRef<(() => void) | null>(null)
  const pointSelection = Boolean(onPointSelect)
  const marginTop = scaleMargins?.top
  const marginBottom = scaleMargins?.bottom
  const [hidden, setHidden] = useState<number[]>([])
  const [hovered, setHovered] = useState<{
    series: ChartSeries[]
    values: Record<number, number>
  } | null>(null)
  const { resolvedTheme, marketColorConvention } = useAppearance()
  const [localScaleMode, setLocalScaleMode] = useState<ChartScaleMode>('linear')
  const allowsLog =
    !percentage &&
    !zeroLine &&
    !underwaterFill &&
    !correlation &&
    series.some((item) => item.data.length > 0) &&
    series.every((item) => item.data.every((point) => point.value == null || point.value > 0))
  const activeScaleMode = allowsLog ? (scaleMode ?? localScaleMode) : 'linear'
  const inferred = tradeSequence ? 'day' : inferResolution(series[0]?.data.map((point) => point.date) ?? [])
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
      // 右侧留白和最小间距只在建图时设定。分批加线或切换标记时写入会覆盖当前视口。
      timeScale: { rightOffset: 2, minBarSpacing: 0.001 },
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
      },
    })
    chartRef.current = chart
    const plotted = plottedRef.current
    return () => {
      disconnectRef.current?.()
      disconnectRef.current = null
      chartRef.current = null
      timelineRef.current = null
      timelineSignatureRef.current = null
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
        fontSize: 11,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: dark ? '#27272a' : '#f1f1f1' },
        horzLines: { color: dark ? '#27272a' : '#f1f1f1' },
      },
      rightPriceScale: {
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        scaleMargins:
          marginTop != null && marginBottom != null ? { top: marginTop, bottom: marginBottom } : undefined,
        minimumWidth: rightPriceScaleWidth,
      },
      leftPriceScale: {
        visible: syncLeftPriceScaleWidth > 0 || series.some((item) => item.priceScaleId === 'left'),
        minimumWidth: syncLeftPriceScaleWidth,
        ticksVisible: false,
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        scaleMargins:
          marginTop != null && marginBottom != null ? { top: marginTop, bottom: marginBottom } : undefined,
      },
      timeScale: {
        visible: !hideTimeScale,
        fixLeftEdge,
        borderColor: dark ? '#3f3f46' : '#e4e4e7',
        timeVisible: effectiveResolution !== 'day',
        secondsVisible: effectiveResolution === 'second',
        tickMarkFormatter: tradeSequence
          ? (value: Time) => String(value)
          : effectiveResolution !== 'day'
            ? intradayTicks(timezone)
            : intradayTicks(),
      },
      ...UNIFIED_CHART_INTERACTION,
      localization: {
        priceFormatter: percentage ? (value: number) => `${value.toFixed(2)}%` : undefined,
        locale: localeTag(),
        timeFormatter: tradeSequence
          ? (value: Time) =>
              tradeSequence === 'slice'
                ? msg('review.slice', { v0: String(value) })
                : msg('review.trade', { v0: String(value) })
          : (value: Time) => formatChartAxisTime(value, timezone),
      },
    })
  }, [
    localeChoice,
    height,
    percentage,
    effectiveResolution,
    tradeSequence,
    timezone,
    resolvedTheme,
    marginTop,
    marginBottom,
    hideTimeScale,
    fixLeftEdge,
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
    const timeline =
      timelineRef.current ??
      chart.addSeries(LineSeries, {
        lastValueVisible: false,
        priceLineVisible: false,
        crosshairMarkerVisible: false,
      })
    timelineRef.current = timeline
    timeline.applyOptions({ priceScaleId: syncLeftPriceScaleWidth > 0 ? 'left' : 'right' })
    const timelineData = (syncTimeline ?? []).map((date) => ({
      time: chartTime(date, effectiveResolution) as Time,
    }))
    const timelineSignature = JSON.stringify(timelineData)
    if (timelineSignatureRef.current !== timelineSignature) {
      timeline.setData(timelineData)
      timelineSignatureRef.current = timelineSignature
    }
    const seriesIndices = new Map<ReturnType<typeof chart.addSeries>, number>()
    const markerCleanups: Array<() => void> = []
    const zeroPanes = new Set<number>()

    series.forEach((item, index) => {
      if (hidden.includes(index)) return
      const pane = item.lowerPane ? 1 : 0
      const color =
        item.color === 'var(--market-down)'
          ? palette.down
          : item.color === 'var(--market-up)'
            ? palette.up
            : item.color
      const chunks: Array<Array<LineData<Time> | WhitespaceData<Time>>> = [[]]
      const data = index === 0 && !tradeSequence ? withWindowBounds(item.data, window) : item.data
      if (item.sparse) {
        // 普通折线按起点颜色绘制下一段。缺口前关闭这一段，孤立报价集中画点，
        // 避免为每个行情缺口创建独立图层、末值标签和缩放监听器。
        const dots: LineData<Time>[] = []
        data.forEach((point, i) => {
          const time = chartTime(point.date, effectiveResolution) as Time
          if (point.value === null) {
            chunks[0].push({ time })
            return
          }
          const value = point.value
          if (data[i - 1]?.value == null && data[i + 1]?.value == null) dots.push({ time, value })
          else
            chunks[0].push(
              data[i + 1]?.value === null ? { time, value, color: 'transparent' } : { time, value },
            )
        })
        if (dots.length) chunks.push(dots)
      } else {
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
      }
      // 每次平移只二分查找当前可见末值，不为每个分段重新解析整条曲线的时间。
      const priced = showVisibleEndLabel
        ? item.data.flatMap((point) =>
            point.value == null ? [] : [{ ...point, at: toEpochSec(point.date) }],
          )
        : []
      const lastPricedChunk = chunks.reduce(
        (last, data, chunkIdx) => (data.some((point) => 'value' in point) ? chunkIdx : last),
        -1,
      )
      chunks.forEach((data, chunkIndex) => {
        if (!data.length) return
        const dotsOnly = item.sparse && chunkIndex === 1
        const commonOptions = {
          title: '',
          lastValueVisible:
            !showVisibleEndLabel && chunkIndex === lastPricedChunk && (item.lastValueVisible ?? true),
          priceLineVisible:
            !showVisibleEndLabel && chunkIndex === lastPricedChunk && (item.priceLineVisible ?? true),
          priceScaleId: item.priceScaleId ?? 'right',
          lineVisible: !dotsOnly,
          pointMarkersRadius: dotsOnly ? 1.5 : undefined,
          pointMarkersVisible:
            dotsOnly || pointSelection || data.filter((point) => 'value' in point).length === 1,
          autoscaleInfoProvider: item.lowerPane
            ? (original: () => { priceRange: { minValue: number; maxValue: number } } | null) => {
                const range = original()?.priceRange
                return range
                  ? {
                      priceRange: {
                        minValue: Math.min(0, range.minValue),
                        maxValue: Math.max(0, range.maxValue),
                      },
                    }
                  : null
              }
            : correlation && item.priceScaleId !== 'left'
              ? () => ({ priceRange: { minValue: -1, maxValue: 1 } })
              : underwaterFill && index === 0
                ? (original: () => { priceRange: { minValue: number; maxValue: number } } | null) => {
                    const res = original()
                    if (!res?.priceRange) return null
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

        const key = `${pane}:${item.id ?? index}:${chunkIndex}`
        const kind = underwaterFill && index === 0 ? 'area' : 'line'
        let previous = plottedRef.current.get(key)
        if (previous && previous.kind !== kind) {
          previous.markers?.detach()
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
            : chart.addSeries(
                LineSeries,
                {
                  ...commonOptions,
                  color,
                  lineWidth: 2,
                  lineStyle: item.dashed ? LineStyle.Dashed : LineStyle.Solid,
                  lineType: item.steps ? LineType.WithSteps : LineType.Simple,
                },
                pane,
              ))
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
            : { color, lineType: item.steps ? LineType.WithSteps : LineType.Simple }),
        })
        const signature = JSON.stringify(data)
        if (!previous || previous.signature !== signature) {
          plotted.setData(data as Array<BaselineData<Time> | WhitespaceData<Time>>)
        }
        const entry = previous ?? { line: plotted, kind, signature, color: item.color }
        entry.signature = signature
        entry.color = item.color
        plottedRef.current.set(key, entry)
        const validTimes = new Set(
          data.filter((point) => 'value' in point).map((point) => String(point.time)),
        )
        if (showVisibleEndLabel && item.lastValueVisible !== false && data.some((p) => 'value' in p)) {
          let endLine: IPriceLine | undefined
          const updateEnd = () => {
            const range = chart.timeScale().getVisibleRange()
            const until = range ? formatChartTime(range.to) : null
            const since = range ? formatChartTime(range.from) : null
            const end = until ? toEpochSec(until) : Infinity
            let left = 0
            let right = priced.length
            while (left < right) {
              const mid = Math.floor((left + right) / 2)
              if (priced[mid].at <= end) left = mid + 1
              else right = mid
            }
            const last = priced[left - 1]
            const inChunk =
              last &&
              (!since || last.at >= toEpochSec(since)) &&
              validTimes.has(String(chartTime(last.date, effectiveResolution)))
            if (!last || !inChunk) {
              if (endLine) {
                plotted.removePriceLine(endLine)
                endLine = undefined
              }
              return
            }
            const options = {
              price: last.value!,
              title: '',
              color,
              axisLabelVisible: true,
              lineVisible: false,
            }
            if (endLine) endLine.applyOptions(options)
            else endLine = plotted.createPriceLine(options)
          }
          updateEnd()
          chart.timeScale().subscribeVisibleTimeRangeChange(updateEnd)
          markerCleanups.push(() => {
            chart.timeScale().unsubscribeVisibleTimeRangeChange(updateEnd)
            if (endLine) plotted.removePriceLine(endLine)
          })
        }
        const anchors = (item.markers ?? (index === 0 ? markers : EMPTY_MARKERS))
          .filter((marker) => validTimes.has(String(chartTime(marker.date, effectiveResolution))))
          .sort((left, right) => toEpochSec(left.date) - toEpochSec(right.date))
        if (anchors.length || entry.markers) {
          entry.markers ??= createSeriesMarkers(plotted, [], { autoScale: false })
          const updateMarkers = () => {
            let previousX = -Infinity
            entry.markers!.setMarkers(
              anchors.map((marker) => {
                const time = chartTime(marker.date, effectiveResolution) as Time
                const x = chart.timeScale().timeToCoordinate(time)
                const textWidth = [...marker.text].reduce(
                  (width, letter) => width + (letter.charCodeAt(0) > 127 ? 14 : 7),
                  0,
                )
                const showText = x !== null && x - previousX >= Math.max(46, textWidth)
                if (showText && x !== null) previousX = x
                const shape =
                  marker.kind === 'buy'
                    ? ('arrowUp' as const)
                    : marker.kind === 'sell'
                      ? ('arrowDown' as const)
                      : ('circle' as const)
                return {
                  time,
                  position: marker.kind === 'buy' ? ('belowBar' as const) : ('aboveBar' as const),
                  shape,
                  color: tradeColor(marker.kind, dark),
                  size: 0.6,
                  text: showText ? marker.text : '',
                }
              }),
            )
          }
          updateMarkers()
          chart.timeScale().subscribeVisibleLogicalRangeChange(updateMarkers)
          markerCleanups.push(() => chart.timeScale().unsubscribeVisibleLogicalRangeChange(updateMarkers))
          const resize = new ResizeObserver(updateMarkers)
          resize.observe(chart.chartElement())
          markerCleanups.push(() => resize.disconnect())
        }
        if (entry.zero && (!zeroLine || chunkIndex !== lastPricedChunk)) {
          plotted.removePriceLine(entry.zero)
          delete entry.zero
        }

        if (zeroLine && !zeroPanes.has(pane) && chunkIndex === lastPricedChunk) {
          zeroPanes.add(pane)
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
        entry.markers?.detach()
        chart.removeSeries(entry.line)
        plottedRef.current.delete(key)
      }
    }

    if (chart.panes().length === 2) {
      chart.panes()[0].setStretchFactor(65)
      chart.panes()[1].setStretchFactor(35)
    }

    const disconnectSync = connectSync(
      chart,
      timeline,
      (date) => {
        const time = (tradeSequence ? Number(date) : chartTime(date, effectiveResolution)) as Time
        const logical = chart.timeScale().timeToIndex(time)
        if (logical === null) return null
        for (const plotted of seriesIndices.keys()) {
          const point = plotted.dataByIndex(logical)
          if (point && 'value' in point) return { time, value: point.value, series: plotted }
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

    const tap = chartTapGuard(chart.chartElement())
    const handleClick = (event: MouseEventParams<Time>) => {
      if (!tap.isTap()) return
      if (!event.time || event.seriesData.size === 0) return
      const day = formatChartTime(event.time)
      if (day && callbacks.current.onSeriesSelect && event.point) {
        for (const [line, point] of event.seriesData) {
          const index = seriesIndices.get(line)
          if (index == null || !('value' in point)) continue
          const y = line.priceToCoordinate(point.value)
          if (y != null && Math.abs(y - event.point.y) < 5 && series[index]?.id) {
            callbacks.current.onSeriesSelect(series[index].id!, day)
            return
          }
        }
      }
      if (day) callbacks.current.onPointSelect?.(day)
      if (day) callbacks.current.onDateSelect?.(day)
    }
    // 连续两次点击同一点时，图表库将第二次单独作为双击上报。
    const repeatSelection = (event: MouseEventParams<Time>) => {
      const day = formatChartTime(event.time)
      if (day && tap.isTap()) callbacks.current.onDateSelect?.(day)
    }
    chart.subscribeClick(handleClick)
    chart.subscribeDblClick(repeatSelection)
    let cleaned = false
    const disconnect = () => {
      if (cleaned) return
      cleaned = true
      disconnectSync()
      tap.dispose()
      markerCleanups.forEach((cleanup) => cleanup())
      chart.unsubscribeClick(handleClick)
      chart.unsubscribeDblClick(repeatSelection)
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
    timezone,
    resolvedTheme,
    series,
    hidden,
    showVisibleEndLabel,
    pointSelection,
    markers,
    marginTop,
    marginBottom,
    showCrosshairValues,
    hideTimeScale,
    fixLeftEdge,
    rightPriceScaleWidth,
    syncLeftPriceScaleWidth,
    syncTimeline,
    zeroLine,
    underwaterFill,
    fillHeight,
    connectSync,
    marketColorConvention,
  ])

  // 账户成交与价格无关。两行共用主图的时间坐标，同一交易日可同时出现买卖。
  useEffect(() => {
    const chart = chartRef.current
    const sells = sellRow.current
    const buys = buyRow.current
    if (!chart || !sells || !buys || !accountFills?.length) return
    const scale = chart.timeScale()
    const fills = accountFills.map(({ date, kind }) => ({
      time: chartTime(date, effectiveResolution) as Time,
      kind,
    }))
    const draw = () => {
      const right = chart.priceScale('right').width()
      const width = chart.chartElement().clientWidth - right
      const range = scale.getVisibleLogicalRange()
      if (!range || width <= 0) return
      const stroke = Math.max(1, Math.min(4, (0.6 * width) / (range.to - range.from)))
      let sellPath = ''
      let buyPath = ''
      for (const { time, kind } of fills) {
        const x = scale.timeToCoordinate(time)
        if (x == null || x < 0 || x >= width) continue
        const tick = 'M' + (Math.floor(x) + 0.5) + ' 3v8'
        if (kind === 'sell' || kind === 'both') sellPath += tick
        if (kind === 'buy' || kind === 'both') buyPath += tick
      }
      for (const path of [sells, buys]) {
        path.setAttribute('stroke-width', String(stroke))
        path.ownerSVGElement!.style.width = width + 'px'
      }
      sells.setAttribute('d', sellPath)
      buys.setAttribute('d', buyPath)
    }
    draw()
    scale.subscribeVisibleLogicalRangeChange(draw)
    // 收益子图隐藏时间轴，宽度改变时轴未必发出尺寸事件。
    const observer = new ResizeObserver(draw)
    observer.observe(chart.chartElement())
    scale.subscribeSizeChange(draw)
    return () => {
      observer.disconnect()
      scale.unsubscribeVisibleLogicalRangeChange(draw)
      scale.unsubscribeSizeChange(draw)
    }
  }, [accountFills, effectiveResolution, syncTimeline, rightPriceScaleWidth, series])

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
      {showScaleControl && allowsLog && (scaleMode === undefined || onScaleModeChange) && (
        <div className="mb-1 flex shrink-0 justify-end">
          <ScaleModeControl value={activeScaleMode} onChange={onScaleModeChange ?? setLocalScaleMode} />
        </div>
      )}
      {showLegend && (
        <div className="mb-1 flex flex-wrap gap-1 text-xs text-muted-foreground">
          {series.map((item, index) => (
            <ChartChoice
              selected={!hidden.includes(index)}
              onClick={() =>
                setHidden(
                  hidden.includes(index) ? hidden.filter((value) => value !== index) : [...hidden, index],
                )
              }
              key={item.id ?? index}
            >
              <span className="size-2 rounded-full" style={{ backgroundColor: item.color }} />
              {item.name}
              {hovered?.series === series && hovered.values[index] != null && (
                <span className="font-mono tabular-nums">
                  {formatNumber(hovered.values[index], item.precision ?? 4)}
                  {item.unit}
                </span>
              )}
            </ChartChoice>
          ))}
        </div>
      )}
      <ChartContextMenu
        chartRef={chartRef}
        className={fillHeight ? 'min-h-[var(--chart-min-height)] flex-1 xl:min-h-0' : undefined}
        style={
          fillHeight
            ? ({ '--chart-min-height': `${minHeight ?? height}px` } as React.CSSProperties)
            : { height }
        }
      >
        {/* 绘图区先由布局定高；画布脱离文档流，避免自动尺寸反过来撑高父容器。 */}
        <div
          ref={container}
          className={accountFills?.length ? 'absolute inset-x-0 inset-y-[14px]' : 'absolute inset-0'}
        />
        {!!accountFills?.length &&
          (['sell', 'buy'] as const).map((side) => (
            <div
              key={side}
              className={`pointer-events-none absolute inset-x-0 flex h-[14px] items-center gap-2 text-[11px] font-medium ${side === 'sell' ? 'top-0' : 'bottom-0'}`}
              style={{ color: tradeColor(side, resolvedTheme === 'dark') }}
            >
              <svg aria-hidden className="h-full shrink-0 overflow-hidden" width="0">
                <path ref={side === 'sell' ? sellRow : buyRow} stroke="currentColor" />
              </svg>
              {side === 'sell' ? msg('terms.sell') : msg('terms.buy')}
            </div>
          ))}
      </ChartContextMenu>
    </div>
  )
}
