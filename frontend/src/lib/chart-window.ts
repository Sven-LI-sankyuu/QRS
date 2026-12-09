/** 统一图表时间语义、窗口切片与重定基；仅计算已观测点，保留缺口和真实分辨率。 */
export type TimeResolution = 'second' | 'minute' | 'day'
export type ChartWindow = {
  preset: string
  startSec: number
  endSec: number
  resolution: TimeResolution
}
export type RangeContext = 'market' | 'deployment' | 'research'
export type RangeMode = 'live_anchored' | 'data_anchored'
export type TimeValue = { date: string; value: number | null }
export type WindowSeries = {
  id: string
  data: TimeValue[]
  valueKind: 'level' | 'return_percent' | 'additive'
  resolution?: TimeResolution
  initialBase?: number
}
export type RangePreset = {
  id: string
  label: string
  startSec: number
  endSec: number
  disabled: boolean
}

/** 反向寻找有效事实，兼容项目现有的 ES2022 浏览器目标。 */
function lastMatching<T>(values: readonly T[], predicate: (value: T) => boolean): T | undefined {
  for (let index = values.length - 1; index >= 0; index--) {
    if (predicate(values[index])) return values[index]
  }
  return undefined
}

/** 日期按 UTC 零点解释，日内时间必须显式携带时区；数字已经是 Unix 秒。 */
export function toEpochSec(value: string | number): number {
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new Error('图表时间必须为有限秒数')
    return value
  }
  const daily = /^\d{4}-\d{2}-\d{2}$/.test(value)
  if (!daily && !/(?:Z|[+-]\d{2}:\d{2})$/.test(value)) {
    throw new Error(`图表时刻缺少时区：${value}`)
  }
  const result = Date.parse(daily ? value + 'T00:00:00Z' : value) / 1000
  if (
    !Number.isFinite(result) ||
    (daily && new Date(result * 1000).toISOString().slice(0, 10) !== value)
  ) {
    throw new Error(`图表日期无效：${value}`)
  }
  return result
}

/** 使用最小相邻观测间隔，区分日、分钟与秒；单点由调用方显式声明或保持日频。 */
export function inferResolution(
  dates: readonly string[],
  declared?: TimeResolution,
): TimeResolution {
  if (declared) return declared
  let interval = Infinity
  for (let index = 1; index < dates.length; index++) {
    const difference = toEpochSec(dates[index]) - toEpochSec(dates[index - 1])
    if (difference <= 0) throw new Error('图表时间必须严格递增且无重复')
    interval = Math.min(interval, difference)
  }
  return interval < 60 ? 'second' : interval < 86400 ? 'minute' : 'day'
}

/** 保留日期索引和实际时刻的区别，日频时间戳同样保留其真实时刻。 */
export function chartTime(value: string, resolution: TimeResolution): string | number {
  return resolution === 'day' && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : toEpochSec(value)
}

/** 空序列没有区间；所有非空序列的时间、数值与顺序均在计算前核验。 */
export function seriesBounds(dates: readonly string[]) {
  if (!dates.length) return null
  const values = dates.map(toEpochSec)
  if (values.some((value, index) => index > 0 && value <= values[index - 1])) {
    throw new Error('图表时间必须严格递增且无重复')
  }
  return { startSec: values[0], endSec: values.at(-1)! }
}

/** 全部窗口随数据增长，预设随锚点推进，自定义窗口保留读者明确指定的绝对时刻。 */
export function resolveChartWindow(
  selected: ChartWindow | null,
  dates: readonly string[],
  context: RangeContext,
  mode: RangeMode,
  resolution: TimeResolution,
  nowSec = Date.now() / 1000,
): ChartWindow | null {
  const bounds = seriesBounds(dates)
  if (!bounds) return null
  if (selected?.preset === 'custom') return { ...selected, resolution }
  const options = rangePresets(bounds, context, mode, resolution, nowSec)
  const preset = options.find((item) => item.id === (selected?.preset ?? 'all'))
  if (!preset) throw new Error('所选图表时间预设不存在')
  return { preset: preset.id, startSec: preset.startSec, endSec: preset.endSec, resolution }
}

/** 仅裁剪已有点，不生成边界报价；也供仓位和因子明细复用同一秒级边界。 */
export function inChartWindow(date: string, window: ChartWindow | null): boolean {
  const time = toEpochSec(date)
  return !window || (time >= window.startSec && time <= window.endSec)
}

/** 空白边界只固定各图的时间跨度，不生成报价、收益或仓位事实。 */
export function withWindowBounds(
  data: readonly TimeValue[],
  window?: ChartWindow | null,
): TimeValue[] {
  if (!window) return [...data]
  const boundary = (second: number) =>
    new Date(second * 1000).toISOString().slice(0, window.resolution === 'day' ? 10 : undefined)
  const start = boundary(window.startSec)
  const end = boundary(window.endSec)
  const result = [...data]
  if (!result.length || toEpochSec(result[0].date) > toEpochSec(start))
    result.unshift({ date: start, value: null })
  if (toEpochSec(result.at(-1)!.date) < toEpochSec(end)) result.push({ date: end, value: null })
  return result
}

/** 按既有净值重算区间收益与区间峰值回撤；可选冻结基点仅用于恢复全部原始期间。 */
export function sliceAndRebaseSeries(inputs: readonly WindowSeries[], window: ChartWindow) {
  if (
    !Number.isFinite(window.startSec) ||
    !Number.isFinite(window.endSec) ||
    window.endSec < window.startSec
  ) {
    throw new Error('图表起止区间无效')
  }
  if (new Set(inputs.map((input) => input.id)).size !== inputs.length)
    throw new Error('图表序列身份重复')
  const series = inputs.map((input) => {
    const bounds = seriesBounds(input.data.map((point) => point.date))
    const resolution = inferResolution(
      input.data.map((point) => point.date),
      input.resolution,
    )
    const points = input.data.map((point) => {
      if (point.value !== null && !Number.isFinite(point.value))
        throw new Error('图表数值必须有限或明确缺失')
      const value =
        point.value === null
          ? null
          : input.valueKind === 'return_percent'
            ? 1 + point.value / 100
            : point.value
      if (value !== null && input.valueKind !== 'additive' && value < 0)
        throw new Error('净值不可为负')
      return { ...point, epochSec: toEpochSec(point.date), value }
    })
    const visible = points.filter(
      (point) => point.epochSec >= window.startSec && point.epochSec <= window.endSec,
    )
    const previous = lastMatching(
      points,
      (point) => point.epochSec < window.startSec && point.value !== null,
    )
    const first = visible.find((point) => point.value !== null)
    const frozenBase =
      input.initialBase !== undefined && bounds !== null && window.startSec <= bounds.startSec
    const base = frozenBase ? input.initialBase! : (previous?.value ?? first?.value ?? null)
    if (base !== null && !Number.isFinite(base)) throw new Error('区间基点必须为有限数值')
    if (base !== null && input.valueKind !== 'additive' && base <= 0)
      throw new Error('区间基点净值必须为正')
    let peak = frozenBase && input.valueKind !== 'additive' ? base! : -Infinity
    let maximumDrawdown: number | null = null
    const drawdowns: TimeValue[] = []
    const data = visible.map((point) => {
      const value = point.value
      if (value === null || base === null) {
        drawdowns.push({ date: point.date, value: null })
        return { date: point.date, value: null }
      }
      if (input.valueKind !== 'additive') {
        peak = Math.max(peak, value)
        const drawdown = peak > 0 ? (value / peak - 1) * 100 : null
        if (drawdown !== null) maximumDrawdown = Math.min(maximumDrawdown ?? 0, drawdown)
        drawdowns.push({ date: point.date, value: drawdown })
      } else drawdowns.push({ date: point.date, value: null })
      return {
        date: point.date,
        value: input.valueKind === 'additive' ? value - base : (value / base - 1) * 100,
      }
    })
    return {
      id: input.id,
      resolution,
      valueKind: input.valueKind,
      bounds,
      data,
      drawdowns,
      totalReturnPercent:
        input.valueKind === 'additive'
          ? null
          : (lastMatching(data, (point) => point.value !== null)?.value ?? null),
      maxDrawdownPercent: maximumDrawdown,
    }
  })
  const primary = series[0]
  const excess = primary
    ? series.slice(1).map((benchmark) => {
        const lookup = new Map(benchmark.data.map((point) => [toEpochSec(point.date), point]))
        const data = primary.data.map((point) => {
          const other = lookup.get(toEpochSec(point.date))
          const ambiguousDay =
            primary.resolution !== benchmark.resolution &&
            ((benchmark.resolution === 'day' && other && /^\d{4}-\d{2}-\d{2}$/.test(other.date)) ||
              (primary.resolution === 'day' && /^\d{4}-\d{2}-\d{2}$/.test(point.date)))
          return {
            date: point.date,
            value:
              point.value == null ||
              other?.value == null ||
              ambiguousDay ||
              primary.valueKind === 'additive' ||
              benchmark.valueKind === 'additive'
                ? null
                : point.value - other.value,
          }
        })
        const endpoint = lastMatching(primary.data, (point) => point.value !== null)
        return {
          id: benchmark.id,
          data,
          totalReturnPercent: endpoint
            ? (data.find((point) => toEpochSec(point.date) === toEpochSec(endpoint.date))?.value ??
              null)
            : null,
        }
      })
    : []
  return { series, excess }
}

/** 日历月向前平移并限制月末，避免 3 月 31 日减一月落回 3 月。 */
function monthsBefore(second: number, months: number) {
  const value = new Date(second * 1000)
  const day = value.getUTCDate()
  value.setUTCDate(1)
  value.setUTCMonth(value.getUTCMonth() - months)
  const lastDay = new Date(
    Date.UTC(value.getUTCFullYear(), value.getUTCMonth() + 1, 0),
  ).getUTCDate()
  value.setUTCDate(Math.min(day, lastDay))
  return value.getTime() / 1000
}

/** 预设以实际跨度决定可用性；自然年只选择该年已有记录，全部始终恢复实际数据范围。 */
export function rangePresets(
  bounds: { startSec: number; endSec: number },
  context: RangeContext,
  mode: RangeMode,
  resolution: TimeResolution,
  nowSec = Date.now() / 1000,
): RangePreset[] {
  const anchor = mode === 'live_anchored' ? nowSec : bounds.endSec
  const day = Math.floor(anchor / 86400) * 86400
  const endSec = resolution === 'day' ? day + 86399 : anchor
  const date = new Date(anchor * 1000)
  const year = date.getUTCFullYear()
  const month = date.getUTCMonth()
  const startOfYear = Date.UTC(year, 0, 1) / 1000
  const startOfMonth = Date.UTC(year, month, 1) / 1000
  const startOfWeek = day - ((date.getUTCDay() + 6) % 7) * 86400
  const earliest =
    resolution === 'day' ? Math.floor(bounds.startSec / 86400) * 86400 : bounds.startSec
  const result: RangePreset[] = []
  const add = (id: string, label: string, startSec: number, end = endSec) => {
    result.push({
      id,
      label,
      startSec,
      endSec: end,
      disabled: startSec < earliest || startSec > bounds.endSec || end < bounds.startSec,
    })
  }
  if (resolution !== 'day' && context === 'research') {
    add('15m', '近15分', anchor - 900)
    add('1h', '近1小时', anchor - 3600)
    add('day', '当日', day)
    add('5d', '近5日', day - 4 * 86400)
  } else if (context === 'research') {
    for (const months of [1, 3, 6, 12]) {
      add(`${months}mo`, months === 12 ? '末1年' : `末${months}月`, monthsBefore(day, months))
    }
    const firstYear = new Date(bounds.startSec * 1000).getUTCFullYear()
    const lastYear = new Date(bounds.endSec * 1000).getUTCFullYear()
    if (firstYear !== lastYear) {
      for (let current = firstYear; current <= lastYear; current++) {
        add(
          `year-${current}`,
          String(current),
          Math.max(bounds.startSec, Date.UTC(current, 0, 1) / 1000),
          Math.min(bounds.endSec, Date.UTC(current + 1, 0, 1) / 1000 - 1),
        )
      }
    }
  } else {
    if (context === 'deployment') {
      if (resolution !== 'day') {
        add('1h', '近1小时', anchor - 3600)
        add('day', '当日', day)
      }
      add('week', '本周', startOfWeek)
      add('month', '本月', startOfMonth)
    } else add('1w', '近1周', day - 6 * 86400)
    add('1mo', '近1月', monthsBefore(day, 1))
    add('3mo', '近3月', monthsBefore(day, 3))
    add('ytd', '今年以来', startOfYear)
    if (context === 'market') add('1y', '近1年', monthsBefore(day, 12))
  }
  result.push({ id: 'all', label: '全部', ...bounds, disabled: false })
  return result
}

/** 日期输入按 UTC 日边界，时刻输入按明确标注的 UTC 秒解释，拒绝越界或倒置区间。 */
export function customChartWindow(
  start: string,
  end: string,
  resolution: TimeResolution,
  bounds: { startSec: number; endSec: number },
): ChartWindow {
  const startSec = toEpochSec(resolution === 'day' ? start : start + 'Z')
  const endSec =
    toEpochSec(resolution === 'day' ? end : end + 'Z') + (resolution === 'day' ? 86399 : 0)
  const minimum =
    resolution === 'day' ? Math.floor(bounds.startSec / 86400) * 86400 : bounds.startSec
  const maximum =
    resolution === 'day' ? Math.floor(bounds.endSec / 86400) * 86400 + 86399 : bounds.endSec
  if (endSec < startSec) throw new Error('结束时间不能早于开始时间')
  if (startSec < minimum || endSec > maximum) throw new Error('自定义时间超出已有数据范围')
  return { preset: 'custom', startSec, endSec, resolution }
}
