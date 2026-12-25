/** 共用图表联动：同步真实时间区间与十字线，重建图表时保留当前视口。 */
import { useCallback, useEffect, useRef } from 'react'
import type {
  IChartApi,
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesPrimitiveAxisView,
  IRange,
  ISeriesApi,
  LogicalRange,
  MouseEventParams,
  SeriesType,
  Time,
} from 'lightweight-charts'
import { resetPriceScales } from './chart-view'
import { chartTime } from '@/lib/chart-window'
import { zonedTime } from '@/lib/format'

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
export const REVIEW_AXIS_WIDTH = 84

/** 隐藏时间轴的收益子图会报告轴宽为零，按画布扣除左右价格轴。 */
function plotWidth(chart: IChartApi) {
  return (
    chart.chartElement().clientWidth - chart.priceScale('left').width() - chart.priceScale('right').width()
  )
}

/** 双指横滑平移，捏合以光标为中心缩放，普通纵向滚动交给页面。 */
export function bindChartWheel(
  chart: IChartApi,
  move: (from: number, to: number) => void = (from, to) =>
    chart.timeScale().setVisibleLogicalRange({ from, to }),
) {
  const element = chart.chartElement()
  const handleWheel = (event: WheelEvent) => {
    if (!event.ctrlKey && Math.abs(event.deltaX) <= Math.abs(event.deltaY)) return
    const range = chart.timeScale().getVisibleLogicalRange()
    const width = plotWidth(chart)
    if (!range || width <= 0) return
    event.preventDefault()
    const span = range.to - range.from
    if (event.ctrlKey) {
      const left = element.getBoundingClientRect().left + chart.priceScale('left').width()
      const ratio = Math.max(0, Math.min(1, (event.clientX - left) / width))
      const anchor = range.from + span * ratio
      const zoomed = span * Math.exp(Math.max(-1, Math.min(1, event.deltaY * 0.005)))
      move(anchor - zoomed * ratio, anchor + zoomed * (1 - ratio))
      return
    }
    // 自然滚动下手指向左，视窗向右，图形向左。
    const pixels = event.deltaX * (event.deltaMode === 1 ? 16 : 1)
    const delta = (pixels * span) / width
    move(range.from + delta, range.to + delta)
  }
  element.addEventListener('wheel', handleWheel, { passive: false })
  return () => element.removeEventListener('wheel', handleWheel)
}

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
type SyncGroup = {
  charts: Map<IChartApi, Connection>
  axisFrame?: number
  driver?: IChartApi
  moving?: boolean
  cursor?: string
}
const groups = new WeakMap<readonly string[], SyncGroup>()

// 较长的价格标签会挤窄单个绘图区。按同组实际刻度宽度对齐，保留库的自适应能力。
function alignGroupAxes(group: SyncGroup) {
  if (group.charts.size < 2 || group.axisFrame != null) return
  group.axisFrame = requestAnimationFrame(() => {
    group.axisFrame = undefined
    const scales = [...group.charts.keys()].map((peer) => peer.priceScale('right'))
    const widest = Math.max(...scales.map((scale) => scale.width()))
    for (const scale of scales) {
      if (scale.width() < widest && scale.options().minimumWidth < widest) {
        scale.applyOptions({ minimumWidth: widest })
      }
    }
  })
}

type HoverPoint = { time: Time; value: number; series: ISeriesApi<SeriesType> }
type Connection = {
  applyRange: (range: ChartTimeRange) => void
  applyHover: (date: string | null | undefined) => void
  reset: () => void
}

/** 统一日期格式；日内时序保留完整时刻，避免将同一天的不同观测合并。 */
export function formatChartTime(time: Time | undefined): string | null {
  if (time == null) return null
  if (typeof time === 'string') return time
  if (typeof time === 'number') return new Date(time * 1000).toISOString()
  return `${time.year}-${String(time.month).padStart(2, '0')}-${String(time.day).padStart(2, '0')}`
}

/** 联动图共用同一交易时区。每次切换时区或周期时创建格式器，避免逐个刻度重复初始化。 */
export function intradayTicks(timeZone = 'UTC') {
  return (value: Time, type: number) => {
    if (typeof value !== 'number') {
      const day = formatChartTime(value) ?? ''
      return type === 0 ? day.slice(0, 4) : type === 1 ? day.slice(0, 7) : day
    }
    const stamp = zonedTime(value * 1000, timeZone)
    return type >= 3 ? stamp.slice(11, type === 4 ? 19 : 16) : stamp.slice(0, 10)
  }
}

export function formatChartAxisTime(time: Time, timezone = 'UTC'): string {
  return typeof time === 'number' ? zonedTime(time * 1000, timezone) : (formatChartTime(time) ?? '')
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

/** 共享时间轴上有时刻、没有观测值时，只绘制竖线与时间标签。
 * 图表库的原生十字线需要价格锚点。此处使用同一画布的顶层，不向序列补价或吸附邻点。
 */
function timeGuide(chart: IChartApi, timeline: ISeriesApi<SeriesType>) {
  const scale = chart.timeScale()
  const {
    crosshair: { vertLine },
    localization,
  } = chart.options()
  let time: Time | null = null
  const coordinate = () => (time === null ? null : scale.timeToCoordinate(time))
  const renderer: IPrimitivePaneRenderer = {
    draw(target, utils) {
      const x = coordinate()
      if (x === null) return
      target.useBitmapCoordinateSpace(({ context, horizontalPixelRatio, bitmapSize }) => {
        context.lineWidth = Math.floor(vertLine.width * horizontalPixelRatio)
        context.strokeStyle = vertLine.color
        utils?.setLineStyle(context, vertLine.style)
        const pixel = Math.round(x * horizontalPixelRatio) + (context.lineWidth % 2) / 2
        context.beginPath()
        context.moveTo(pixel, 0)
        context.lineTo(pixel, bitmapSize.height)
        context.stroke()
      })
    },
  }
  const views: IPrimitivePaneView[] = [
    { zOrder: () => 'top', renderer: () => (time === null ? null : renderer) },
  ]
  const line = { paneViews: () => views }
  const label: ISeriesPrimitiveAxisView = {
    visible: () => {
      const x = coordinate()
      return x !== null && x >= 0 && x < scale.width()
    },
    coordinate: () => coordinate() ?? 0,
    text: () => (time === null ? '' : (localization.timeFormatter?.(time) ?? formatChartTime(time) ?? '')),
    textColor: () => '#fff',
    backColor: () => vertLine.labelBackgroundColor,
  }
  const labels = [label]
  const axis = { ...line, timeAxisViews: () => labels }
  const subplots = chart
    .panes()
    .slice(1)
    .flatMap((pane) => pane.getSeries().slice(0, 1))
  timeline.attachPrimitive(axis)
  for (const series of subplots) series.attachPrimitive(line)
  return {
    set(date: string | null) {
      time = date ? (chartTime(date, 'day') as Time) : null
    },
    dispose() {
      timeline.detachPrimitive(axis)
      for (const series of subplots) series.detachPrimitive(line)
    },
  }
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
      timelineSeries: ISeriesApi<SeriesType>,
      resolveHover: (date: string) => HoverPoint | null,
      onCrosshairMove?: (event: MouseEventParams<Time>) => void,
    ) => {
      let applyingRange = false
      let applyingHover = false
      let displayedHover: string | null = null
      let pointerX: number | null = null
      let lastRange: ChartTimeRange | null = null
      let gestureUntil = 0
      let commitTimer = 0
      let pressing = false
      let pending: ChartTimeRange | null = null
      const timeline = optionsRef.current.syncTimeline
      const guide = timeline?.length ? timeGuide(chart, timelineSeries) : null
      const group: SyncGroup = (timeline && groups.get(timeline)) ?? { charts: new Map() }
      if (timeline?.length) groups.set(timeline, group)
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
      // 图表库处理本面板的横向平移和手动纵轴拖动。组内仅传播时间范围，允许首尾留白。
      // 尺寸变化也会触发区间回调。让图表库保留区间，避免把缩窄误传为横滑。
      if (timelineKey) {
        chart.applyOptions({
          timeScale: { tickMarkMaxCharacterLength: 12, lockVisibleTimeRangeOnResize: true },
        })
      }
      const moveTogether = (from: number, to: number) => {
        for (const peer of group.charts.keys()) peer.timeScale().setVisibleLogicalRange({ from, to })
      }
      const startPress = (event: PointerEvent) => {
        if (event.button !== 0) return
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
          if (pending) {
            // 触控板横滑时鼠标可以完全静止。按新视口重新命中一次，留白处没有日期。
            if (timelineKey && pointerX !== null && optionsRef.current.onHoverDate) {
              const date = formatChartTime(chart.timeScale().coordinateToTime(pointerX) ?? undefined)
              syncHover(date, true)
            }
            optionsRef.current.onVisibleTimeRangeChange?.(pending)
          }
        }
        pending = null
      }
      const endPress = () => {
        if (!pressing) return
        pressing = false
        commit()
      }
      const unbindWheel = bindChartWheel(chart, (from, to) => {
        markGesture()
        moveTogether(from, to)
      })
      element.addEventListener('pointerdown', startPress, true)
      window.addEventListener('pointerup', endPress)
      window.addEventListener('pointercancel', endPress)
      window.addEventListener('blur', endPress)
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
      const applyHover = (requested: string | null | undefined) => {
        // 移动时优先使用本帧位置，避免较晚提交的页面状态把光标拉回上一帧。
        const date = optionsRef.current.onHoverDate ? (group.cursor ?? requested) : requested
        if (date === undefined || date === displayedHover) return
        applyingHover = true
        try {
          displayedHover = date
          const point = date ? resolveHover(date) : null
          guide?.set(point ? null : date)
          // 库会把屏外时点钳到首尾可见柱，不能让它显示成另一天的读数。
          const x = point && chart.timeScale().timeToCoordinate(point.time)
          if (point && x !== null && x >= 0 && x < plotWidth(chart))
            chart.setCrosshairPosition(point.value, point.time, point.series)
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
      const reset = () => {
        window.clearTimeout(commitTimer)
        pending = null
        pressing = false
        gestureUntil = 0
        resetPriceScales(chart)
        fit()
      }
      const connection = { applyRange, applyHover, reset }
      group.charts.set(chart, connection)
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
      const alignAxes = () => alignGroupAxes(group)
      chart.timeScale().subscribeSizeChange(alignAxes)
      alignAxes()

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
        for (const peer of group.charts.keys()) {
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
      const handleReset = (event: Event) => {
        event.preventDefault()
        group.driver = undefined
        group.moving = false
        for (const peer of group.charts.values()) peer.reset()
        // null 表示跟随完整区间，逐条到达的新曲线也会纳入视口。
        optionsRef.current.onVisibleTimeRangeChange?.(null)
      }
      element.addEventListener('qrs-chart-reset', handleReset)
      const syncHover = (date: string | null, includeSource: boolean) => {
        if (!optionsRef.current.onHoverDate) return
        group.cursor = date ?? undefined
        for (const [peer, connection] of group.charts) {
          if (includeSource || peer !== chart) connection.applyHover(date)
        }
        optionsRef.current.onHoverDate(date)
      }
      const handleHover = (event: MouseEventParams<Time>) => {
        if (applyingHover) return
        const { hoveredDate, onHoverDate } = optionsRef.current
        if (!event.point) {
          pointerX = null
          group.cursor = undefined
        } else if (event.sourceEvent) pointerX = event.point.x
        // 重排时图表库按旧像素重新命中。它只需复位到共享时刻，不能反向驱动其他图。
        if ((hoveredDate && !onHoverDate) || (timelineKey && event.point && !event.sourceEvent)) {
          displayedHover = formatChartTime(event.time)
          applyHover(hoveredDate)
          return
        }
        // 平移时由时间轴带动光标。滚轮缩放等待提交期间仍跟随鼠标。
        if (pressing) return
        guide?.set(null)
        displayedHover = formatChartTime(event.time)
        syncHover(displayedHover, false)
        onCrosshairMove?.(event)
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
        guide?.dispose()
        unbindWheel()
        window.clearTimeout(commitTimer)
        chart.timeScale().unsubscribeSizeChange(alignAxes)
        group.charts.delete(chart)
        if (!group.charts.size && group.axisFrame != null) {
          cancelAnimationFrame(group.axisFrame)
          group.axisFrame = undefined
        }
        if (group.driver === chart) {
          group.driver = undefined
          group.moving = false
        }
        element.removeEventListener('pointerdown', startPress, true)
        window.removeEventListener('pointerup', endPress)
        window.removeEventListener('pointercancel', endPress)
        window.removeEventListener('blur', endPress)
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
    if (options.fitTrigger) connectionRef.current?.reset()
  }, [options.fitTrigger])

  return connect
}
