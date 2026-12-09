/** 共用图表联动：同步真实时间区间与十字线，重建图表时保留当前视口。 */
import { useCallback, useEffect, useRef } from 'react'
import type {
  IChartApi,
  IRange,
  ISeriesApi,
  MouseEventParams,
  SeriesType,
  Time,
} from 'lightweight-charts'

export type ChartTimeRange = IRange<Time>

export type ChartSyncOptions = {
  visibleTimeRange?: ChartTimeRange | null
  onVisibleTimeRangeChange?: (range: ChartTimeRange | null) => void
  hoveredDate?: string | null
  onHoverDate?: (date: string | null) => void
  fitTrigger?: number
}

type HoverPoint = { time: Time; value: number; series: ISeriesApi<SeriesType> }
type Connection = {
  applyRange: (range: ChartTimeRange) => void
  applyHover: (date: string | null | undefined) => void
  fit: () => void
}

/** 统一日期格式；日内时序保留完整时刻，避免将同一天的不同观测合并。 */
export function formatChartTime(time: Time | undefined): string | null {
  if (time == null) return null
  if (typeof time === 'string') return time
  if (typeof time === 'number') return new Date(time * 1000).toISOString()
  return `${time.year}-${String(time.month).padStart(2, '0')}-${String(time.day).padStart(2, '0')}`
}

/** 按时间边界比较区间，阻止各图之间的重复回传。 */
function sameRange(a: ChartTimeRange | null, b: ChartTimeRange | null): boolean {
  return (
    a === b ||
    Boolean(
      a &&
      b &&
      formatChartTime(a.from) === formatChartTime(b.from) &&
      formatChartTime(a.to) === formatChartTime(b.to),
    )
  )
}

/** 将联动行为接到已填充数据的图表，清理函数须在 chart.remove() 前调用。 */
export function useChartSync(options: ChartSyncOptions) {
  const optionsRef = useRef(options)
  const connectionRef = useRef<Connection | null>(null)
  const savedRangeRef = useRef<ChartTimeRange | null>(null)

  useEffect(() => {
    optionsRef.current = options
  }, [options])

  const connect = useCallback(
    (
      chart: IChartApi,
      resolveHover: (date: string) => HoverPoint | null,
      onCrosshairMove?: (event: MouseEventParams<Time>) => void,
    ) => {
      let applyingRange = false
      let applyingHover = false
      let displayedHover: string | null = null
      let lastRange: ChartTimeRange | null = null
      let gestureUntil = 0
      const element = chart.chartElement()
      const markGesture = () => {
        gestureUntil = Date.now() + 1200
      }
      element.addEventListener('wheel', markGesture, { passive: true })
      element.addEventListener('pointerdown', markGesture)
      const applyRange = (range: ChartTimeRange) => {
        if (sameRange(lastRange, range) || !chart.timeScale().getVisibleRange()) return
        applyingRange = true
        try {
          chart.timeScale().setVisibleRange(range)
          lastRange = chart.timeScale().getVisibleRange()
        } finally {
          applyingRange = false
        }
      }
      const applyHover = (date: string | null | undefined) => {
        if (date === undefined || date === displayedHover) return
        applyingHover = true
        try {
          displayedHover = date
          const point = date ? resolveHover(date) : null
          if (point) chart.setCrosshairPosition(point.value, point.time, point.series)
          else chart.clearCrosshairPosition()
        } finally {
          applyingHover = false
        }
      }
      const fit = () => {
        applyingRange = true
        try {
          chart.timeScale().fitContent()
          lastRange = chart.timeScale().getVisibleRange()
          savedRangeRef.current = null
        } finally {
          applyingRange = false
        }
      }
      const connection = { applyRange, applyHover, fit }
      connectionRef.current = connection
      const initialRange =
        optionsRef.current.visibleTimeRange === undefined
          ? savedRangeRef.current
          : optionsRef.current.visibleTimeRange
      if (initialRange) applyRange(initialRange)
      else fit()
      applyHover(optionsRef.current.hoveredDate)

      const handleRange = (range: ChartTimeRange | null) => {
        if (applyingRange || sameRange(lastRange, range)) return
        lastRange = range
        if (Date.now() > gestureUntil) return
        savedRangeRef.current = range
        optionsRef.current.onVisibleTimeRangeChange?.(range)
      }
      const handleHover = (event: MouseEventParams<Time>) => {
        if (applyingHover) return
        displayedHover = formatChartTime(event.time)
        onCrosshairMove?.(event)
        optionsRef.current.onHoverDate?.(displayedHover)
      }
      chart.subscribeCrosshairMove(handleHover)
      const frame = requestAnimationFrame(() => {
        lastRange = chart.timeScale().getVisibleRange()
        chart.timeScale().subscribeVisibleTimeRangeChange(handleRange)
      })
      return () => {
        cancelAnimationFrame(frame)
        savedRangeRef.current = chart.timeScale().getVisibleRange()
        chart.timeScale().unsubscribeVisibleTimeRangeChange(handleRange)
        chart.unsubscribeCrosshairMove(handleHover)
        element.removeEventListener('wheel', markGesture)
        element.removeEventListener('pointerdown', markGesture)
        if (connectionRef.current === connection) connectionRef.current = null
      }
    },
    [],
  )

  useEffect(() => {
    if (options.visibleTimeRange) connectionRef.current?.applyRange(options.visibleTimeRange)
  }, [options.visibleTimeRange])

  useEffect(() => {
    connectionRef.current?.applyHover(options.hoveredDate)
  }, [options.hoveredDate])

  useEffect(() => {
    if (options.fitTrigger) connectionRef.current?.fit()
  }, [options.fitTrigger])

  return connect
}
