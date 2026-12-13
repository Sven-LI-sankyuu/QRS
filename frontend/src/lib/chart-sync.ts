/** 共用图表联动：同步真实时间区间与十字线，重建图表时保留当前视口。 */
import { useCallback, useEffect, useRef } from 'react'
import type {
  IChartApi,
  IRange,
  ISeriesApi,
  LogicalRange,
  MouseEventParams,
  SeriesType,
  Time,
} from 'lightweight-charts'

export type ChartTimeRange = IRange<Time> & {
  logicalRange?: LogicalRange
  timelineKey?: string
}

/** 鼠标与触屏共用同一交互；纵向滚轮留给页面，拖动坐标轴缩放对应刻度。 */
export const UNIFIED_CHART_INTERACTION = {
  handleScroll: {
    mouseWheel: false,
    pressedMouseMove: true,
    horzTouchDrag: true,
    vertTouchDrag: false,
  },
  handleScale: {
    mouseWheel: false,
    pinch: true,
    axisPressedMouseMove: { time: true, price: true },
    axisDoubleClickReset: { time: true, price: true },
  },
  kineticScroll: { touch: false, mouse: false },
}

export const SYNC_LEFT_PRICE_SCALE_WIDTH = 58

/** 区分点击和拖动，触屏平移及双指操作不锁定日期。 */
export function chartTapGuard(element: HTMLElement) {
  let start: { x: number; y: number } | null = null
  let moved = false
  const down = (event: PointerEvent) => {
    moved = start !== null
    start = { x: event.clientX, y: event.clientY }
  }
  const move = (event: PointerEvent) => {
    if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 6) moved = true
  }
  const up = (event: PointerEvent) => {
    move(event)
    start = null
  }
  const cancel = () => {
    moved = true
    start = null
  }
  element.addEventListener('pointerdown', down, true)
  element.addEventListener('pointermove', move, true)
  element.addEventListener('pointerup', up, true)
  element.addEventListener('pointercancel', cancel, true)
  return {
    isTap: () => !moved,
    dispose: () => {
      element.removeEventListener('pointerdown', down, true)
      element.removeEventListener('pointermove', move, true)
      element.removeEventListener('pointerup', up, true)
      element.removeEventListener('pointercancel', cancel, true)
    },
  }
}

export type ChartSyncOptions = {
  visibleTimeRange?: ChartTimeRange | null
  onVisibleTimeRangeChange?: (range: ChartTimeRange | null) => void
  hoveredDate?: string | null
  onHoverDate?: (date: string | null) => void
  fitTrigger?: number
  syncTimeline?: readonly string[]
}

// 同一工作台复用同一个时间数组。以数组身份分组，避免相同日期的独立工作台互相影响。
type SyncGroup = { charts: Set<IChartApi>; driver?: IChartApi; moving?: boolean }
const groups = new WeakMap<readonly string[], SyncGroup>()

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

/** 联动图共用同一交易时区。每次切换时区或周期时创建格式器，避免逐个刻度重复初始化。 */
export function intradayTicks(timeZone?: string) {
  if (!timeZone) return undefined
  const day = new Intl.DateTimeFormat('zh-CN', { timeZone, month: '2-digit', day: '2-digit' })
  const clock = new Intl.DateTimeFormat('zh-CN', {
    timeZone,
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
  return (value: Time, type: number) =>
    typeof value === 'number'
      ? (type >= 3 ? clock : day).format(value * 1000)
      : (formatChartTime(value) ?? '')
}

/** 所有金融图表共用十字线日期格式；日内时刻使用已声明时区，未声明时按 UTC。 */
export function formatChartAxisTime(time: Time, timezone = 'UTC'): string {
  if (typeof time !== 'number') return formatChartTime(time) ?? ''
  return new Intl.DateTimeFormat('sv-SE', {
    timeZone: timezone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(new Date(time * 1000))
}

/** 按时间边界比较区间，阻止各图之间的重复回传。 */
function sameRange(a: ChartTimeRange | null, b: ChartTimeRange | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  if (a.timelineKey && a.timelineKey === b.timelineKey && a.logicalRange && b.logicalRange) {
    // 坐标换算会产生浮点尾差；同一像素内的尾差无需再次写回三个视口。
    return (
      Math.abs(a.logicalRange.from - b.logicalRange.from) < 1e-7 &&
      Math.abs(a.logicalRange.to - b.logicalRange.to) < 1e-7
    )
  }
  return (
    formatChartTime(a.from) === formatChartTime(b.from) && formatChartTime(a.to) === formatChartTime(b.to)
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
      let commitTimer = 0
      let pressing = false
      let pending: ChartTimeRange | null = null
      const timeline = optionsRef.current.syncTimeline
      const group: SyncGroup = (timeline && groups.get(timeline)) ?? { charts: new Set() }
      if (timeline?.length) groups.set(timeline, group)
      group.charts.add(chart)
      const element = chart.chartElement()
      const timelineKey = optionsRef.current.syncTimeline?.join('|')
      const readRange = (): ChartTimeRange | null => {
        const range = chart.timeScale().getVisibleRange()
        const logicalRange = chart.timeScale().getVisibleLogicalRange()
        return range && logicalRange && timelineKey ? { ...range, logicalRange, timelineKey } : range
      }
      const markGesture = () => {
        group.driver = chart
        gestureUntil = Date.now() + 1200
      }
      // 按住绘图区时四块画布一起接收同一个目标区间。轴拖动、触摸和单图仍由图表库处理。
      if (timelineKey) chart.applyOptions({ handleScroll: { pressedMouseMove: false } })
      let pan: { x: number; range: LogicalRange; width: number } | null = null
      const moveTogether = (from: number, to: number) => {
        for (const peer of group.charts) peer.timeScale().setVisibleLogicalRange({ from, to })
      }
      // 隐藏时间轴的收益子图会报告轴宽为零，统一从画布扣除左右价格轴。
      const plotWidth = () =>
        element.clientWidth - chart.priceScale('left').width() - chart.priceScale('right').width()
      const startPress = (event: PointerEvent) => {
        if (event.button !== 0) return
        const scale = chart.timeScale()
        const bounds = element.getBoundingClientRect()
        const left = bounds.left + chart.priceScale('left').width()
        const range = scale.getVisibleLogicalRange()
        if (
          timelineKey &&
          range &&
          event.pointerType !== 'touch' &&
          event.clientX >= left &&
          event.clientX < left + plotWidth() &&
          event.clientY < bounds.bottom - scale.height()
        ) {
          pan = { x: event.clientX, range, width: plotWidth() }
        }
        pressing = true
        markGesture()
        group.moving = true
        window.clearTimeout(commitTimer)
      }
      const commit = () => {
        window.clearTimeout(commitTimer)
        commitTimer = 0
        if (group.driver === chart) {
          group.moving = false
          if (pending) optionsRef.current.onVisibleTimeRangeChange?.(pending)
        }
        pending = null
      }
      const endPress = () => {
        if (!pressing) return
        pressing = false
        pan = null
        commit()
      }
      const markDrag = (event: PointerEvent) => {
        if (!pressing || !event.buttons) return
        markGesture()
        if (!pan) return
        const distance = event.clientX - pan.x
        if (Math.abs(distance) < 3 && !pending) return
        const { from, to } = pan.range
        const delta = (distance * (to - from)) / pan.width
        moveTogether(from - delta, to - delta)
      }
      const handleWheel = (event: WheelEvent) => {
        const scale = chart.timeScale()
        if (event.ctrlKey) {
          const range = scale.getVisibleLogicalRange()
          if (!range) return
          event.preventDefault()
          markGesture()
          const left = chart.priceScale('left').width()
          const width = plotWidth()
          if (width <= 0) return
          const ratio = Math.max(
            0,
            Math.min(1, (event.clientX - element.getBoundingClientRect().left - left) / width),
          )
          const anchor = range.from + (range.to - range.from) * ratio
          const zoomFactor = Math.exp(Math.max(-1, Math.min(1, event.deltaY * 0.005)))
          const span = (range.to - range.from) * zoomFactor
          moveTogether(anchor - span * ratio, anchor + span * (1 - ratio))
          return
        }
        if (Math.abs(event.deltaX) <= Math.abs(event.deltaY)) return
        event.preventDefault()
        markGesture()
        const pixels = event.deltaX * (event.deltaMode === 1 ? 16 : 1)
        // 浏览器的 deltaX 表示视窗滚动量。自然滚动下手指向左，视窗向右，图形向左。
        const range = scale.getVisibleLogicalRange()
        if (!range || plotWidth() <= 0) return
        const delta = (pixels * (range.to - range.from)) / plotWidth()
        moveTogether(range.from + delta, range.to + delta)
      }
      element.addEventListener('wheel', handleWheel, { passive: false })
      element.addEventListener('pointerdown', startPress, true)
      window.addEventListener('pointerup', endPress)
      window.addEventListener('pointercancel', endPress)
      window.addEventListener('blur', endPress)
      window.addEventListener('pointermove', markDrag)
      const applyRange = (range: ChartTimeRange) => {
        if (group.moving || sameRange(readRange(), range) || !chart.timeScale().getVisibleRange()) return
        applyingRange = true
        try {
          if (timelineKey && range.timelineKey === timelineKey && range.logicalRange) {
            chart.timeScale().setVisibleLogicalRange(range.logicalRange)
          } else {
            chart.timeScale().setVisibleRange(range)
          }
          lastRange = readRange()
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
          const count = optionsRef.current.syncTimeline?.length
          if (count && count > 1) chart.timeScale().setVisibleLogicalRange({ from: -0.5, to: count - 0.5 })
          else chart.timeScale().fitContent()
          lastRange = readRange()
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

      // 自动尺寸只改变画布宽度；重用当前视口，避免窄屏截掉原本可见的日期。
      let resizeFrame = 0
      let width = element.clientWidth
      let height = element.clientHeight
      const resizeObserver = new ResizeObserver(() => {
        if (width === element.clientWidth && height === element.clientHeight) return
        width = element.clientWidth
        height = element.clientHeight
        // 图表库会在当前帧末尾更新坐标系，下一帧再按新宽度恢复可见范围。
        cancelAnimationFrame(resizeFrame)
        resizeFrame = requestAnimationFrame(() => {
          const range = optionsRef.current.visibleTimeRange ?? savedRangeRef.current ?? lastRange
          if (optionsRef.current.visibleTimeRange === null) fit()
          else if (range) applyRange(range)
          displayedHover = null
          applyHover(optionsRef.current.hoveredDate)
        })
      })
      resizeObserver.observe(element)

      const handleRange = () => {
        const range = readRange()
        if (applyingRange || sameRange(lastRange, range)) return
        lastRange = range
        if (group.driver !== chart || (!pressing && Date.now() > gestureUntil)) return
        savedRangeRef.current = range
        if (!range?.logicalRange) {
          optionsRef.current.onVisibleTimeRangeChange?.(range)
          return
        }
        // 拖动时由手势所在图直接驱动其余图。页面只在停下后接收最终区间，
        // 避免每个像素都重算账户、持仓和价格序列，或把上一帧的区间写回主图。
        if (!pan)
          for (const peer of group.charts) {
            if (peer === chart) continue
            const scale = peer.timeScale()
            const current = scale.getVisibleLogicalRange()
            if (
              current &&
              Math.abs(current.from - range.logicalRange.from) < 1e-7 &&
              Math.abs(current.to - range.logicalRange.to) < 1e-7
            )
              continue
            scale.setVisibleLogicalRange(range.logicalRange)
          }
        pending = range
        group.moving = true
        if (!pressing) {
          window.clearTimeout(commitTimer)
          commitTimer = window.setTimeout(commit, 120)
        }
      }
      const handleReset = () => {
        group.driver = undefined
        group.moving = false
        fit()
        optionsRef.current.onVisibleTimeRangeChange?.(readRange())
      }
      element.addEventListener('qrs-chart-reset', handleReset)
      const handleHover = (event: MouseEventParams<Time>) => {
        if (applyingHover || group.moving) return
        displayedHover = formatChartTime(event.time)
        const locked = optionsRef.current.hoveredDate
        if (locked && optionsRef.current.onHoverDate === undefined) {
          applyHover(locked)
          return
        }
        onCrosshairMove?.(event)
        optionsRef.current.onHoverDate?.(displayedHover)
      }
      chart.subscribeCrosshairMove(handleHover)
      const frame = requestAnimationFrame(() => {
        lastRange = readRange()
        chart.timeScale().subscribeVisibleLogicalRangeChange(handleRange)
      })
      return () => {
        resizeObserver.disconnect()
        cancelAnimationFrame(resizeFrame)
        cancelAnimationFrame(frame)
        savedRangeRef.current = readRange()
        chart.timeScale().unsubscribeVisibleLogicalRangeChange(handleRange)
        chart.unsubscribeCrosshairMove(handleHover)
        element.removeEventListener('wheel', handleWheel)
        window.clearTimeout(commitTimer)
        group.charts.delete(chart)
        if (group.driver === chart) {
          group.driver = undefined
          group.moving = false
        }
        element.removeEventListener('pointerdown', startPress, true)
        window.removeEventListener('pointerup', endPress)
        window.removeEventListener('pointercancel', endPress)
        window.removeEventListener('blur', endPress)
        window.removeEventListener('pointermove', markDrag)
        element.removeEventListener('qrs-chart-reset', handleReset)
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
