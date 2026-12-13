import { msg } from '@/lib/i18n'
/** 按目标变化事件重建权重状态，保留当日最后一次决策和真实资金比例。 */
import { toEpochSec } from '@/lib/chart-window'

export type AllocationPoint = {
  datetime: string
  symbol: string
  weight: number
  sizingBasis?: string | null
}
export type AllocationAccountDay = { date: string; turnover_ratio_percent: number | null }

/** 持仓数量和主要仓位表忽略小于 0.0001% 的求解残差，敞口仍保留原值。 */
export const activeWeightThreshold = 1e-6

/** 校验事件主键，向前延续未变化权重，并按交易日期保留最后状态。 */
export function prepareAllocation(points: AllocationPoint[]) {
  const changes = new Map<string, Map<string, number>>()
  const bases = new Set<string>()
  for (const point of points) {
    if (!Number.isFinite(point.weight) || !Number.isFinite(Date.parse(point.datetime)))
      throw new Error(msg('common.invalidTargetWeightTimeOrValue'))
    if (point.sizingBasis) bases.add(point.sizingBasis)
    const values = changes.get(point.datetime) ?? new Map<string, number>()
    if (values.has(point.symbol))
      throw new Error(msg('common.duplicateTargetWeightKey', { v0: point.datetime, v1: point.symbol }))
    values.set(point.symbol, point.weight)
    changes.set(point.datetime, values)
  }
  if (bases.size > 1) throw new Error(msg('common.targetWeightsUseDifferentCapitalBasesAnd'))
  const byDate = new Map<string, Map<string, number>>()
  const current = new Map<string, number>()
  for (const [datetime, values] of [...changes].sort(([a], [b]) => Date.parse(a) - Date.parse(b))) {
    for (const [symbol, weight] of values) current.set(symbol, weight)
    byDate.set(datetime.slice(0, 10), new Map(current))
  }
  const symbols = [...new Set(points.map((point) => point.symbol))].sort()
  const data = [...byDate]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([date, weights]) => {
      const values = symbols.map((symbol) => weights.get(symbol) ?? 0)
      const long = values.reduce((sum, value) => sum + Math.max(0, value), 0)
      const short = values.reduce((sum, value) => sum + Math.max(0, -value), 0)
      return { date, targetDate: date, values, long, short, net: long - short, gross: long + short }
    })
  const signed = data.some((point) => point.short > 0 || point.gross > 1 + 1e-6)
  return { data, symbols, signed, basis: [...bases][0] }
}

/** 按账户交易日延续最近仓位状态；首次变化前明确为空仓。 */
export function allocationHistory(
  prepared: ReturnType<typeof prepareAllocation>,
  account: AllocationAccountDay[],
) {
  if (!account.length) throw new Error(msg('common.actualTurnoverRequiresAccountHistory'))
  let previousDate = ''
  let targetIndex = -1
  const empty = {
    targetDate: null as string | null,
    values: prepared.symbols.map(() => 0),
    long: 0,
    short: 0,
    net: 0,
    gross: 0,
  }
  const data = account.map((day) => {
    const date = day.date.slice(0, 10)
    if (!Number.isFinite(Date.parse(date)) || date <= previousDate)
      throw new Error(msg('common.tradingDatesAreInvalidDuplicatedOrUnordered'))
    if (
      day.turnover_ratio_percent !== null &&
      (!Number.isFinite(day.turnover_ratio_percent) || day.turnover_ratio_percent < 0)
    )
      throw new Error(msg('common.invalidActualTwoWayTurnover', { v0: date }))
    const dailyTurnover = day.turnover_ratio_percent == null ? null : day.turnover_ratio_percent / 100
    previousDate = date
    while (targetIndex + 1 < prepared.data.length && prepared.data[targetIndex + 1].date <= date)
      targetIndex++
    return {
      ...(targetIndex < 0 ? empty : prepared.data[targetIndex]),
      date,
      dailyTurnover: dailyTurnover as number | null,
      complete: true,
      reason: null as string | null,
    }
  })
  if (
    prepared.data.length &&
    (account[0].date.slice(0, 10) > prepared.data[0].date || previousDate < prepared.data.at(-1)!.date)
  )
    throw new Error(msg('common.accountHistoryDoesNotCoverAllPosition'))
  if (prepared.data.some((target) => !account.some((day) => day.date.slice(0, 10) === target.date)))
    throw new Error(msg('common.accountRecordsMissingOnTargetChangeDate'))
  return { ...prepared, data }
}

/** 按绝对权重排序形成当日仓位表，集中度使用前十项绝对权重除以总敞口。 */
export function allocationSnapshot(prepared: ReturnType<typeof allocationHistory>, date?: string | null) {
  const point = date
    ? prepared.data.find((item) => toEpochSec(item.date) === toEpochSec(date))
    : prepared.data.at(-1)
  if (!point) return null
  const rows = prepared.symbols
    .map((symbol, index) => ({ symbol, index, weight: point.values[index] }))
    .sort((a, b) => Math.abs(b.weight) - Math.abs(a.weight) || a.symbol.localeCompare(b.symbol))
  const longs = rows.filter((row) => row.weight >= activeWeightThreshold)
  const shorts = rows.filter((row) => row.weight <= -activeWeightThreshold)
  const topTenShare =
    point.gross > 0
      ? rows.slice(0, 10).reduce((sum, row) => sum + Math.abs(row.weight), 0) / point.gross
      : null
  return { ...point, rows, longs, shorts, topTenShare }
}

export type ObservedAllocation = {
  date: string
  at: string
  complete: boolean
  reason: string | null
  weights: Array<{ symbol: string; weight: number }>
  turnover_ratio_percent: number | null
}

/** 按原始分辨率读取完整仓位；仅使用后端声明的交易日与缺失节点。 */
export function prepareObservedAllocation(
  snapshots: ObservedAllocation[],
): ReturnType<typeof allocationHistory> {
  const ordered = [...snapshots].sort((a, b) => toEpochSec(a.date) - toEpochSec(b.date))
  const days = new Map<number, ObservedAllocation>()
  for (const snapshot of ordered) {
    const time = toEpochSec(snapshot.date)
    if (days.has(time)) throw new Error(msg('common.duplicatePositionDate', { v0: snapshot.date }))
    if (
      snapshot.turnover_ratio_percent !== null &&
      (!Number.isFinite(snapshot.turnover_ratio_percent) || snapshot.turnover_ratio_percent < 0)
    )
      throw new Error(msg('common.invalidActualTurnover'))
    if (
      new Set(snapshot.weights.map((item) => item.symbol)).size !== snapshot.weights.length ||
      snapshot.weights.some((item) => !Number.isFinite(item.weight))
    )
      throw new Error(msg('common.duplicateInstrumentOrInvalidPositionWeight'))
    if (!snapshot.complete && snapshot.weights.length)
      throw new Error(msg('common.cannotComputeCompleteWeightsFromPartialPositions'))
    days.set(time, snapshot)
  }
  const symbols = [
    ...new Set(ordered.flatMap((snapshot) => snapshot.weights.map((item) => item.symbol))),
  ].sort()
  const data: ReturnType<typeof allocationHistory>['data'] = []
  const dates = ordered.map((point) => point.date)
  for (const date of dates) {
    const snapshot = days.get(toEpochSec(date))
    const weights = new Map(snapshot?.weights.map((item) => [item.symbol, item.weight]))
    const values = symbols.map((symbol) => weights.get(symbol) ?? 0)
    const long = values.reduce((sum, value) => sum + Math.max(0, value), 0)
    const short = values.reduce((sum, value) => sum + Math.max(0, -value), 0)
    data.push({
      date,
      targetDate: snapshot ? date : null,
      values,
      long,
      short,
      net: long - short,
      gross: long + short,
      dailyTurnover: snapshot?.turnover_ratio_percent == null ? null : snapshot.turnover_ratio_percent / 100,
      complete: snapshot?.complete ?? false,
      reason: snapshot?.reason ?? (snapshot ? null : msg('common.noStrategyPositionSnapshotSavedForThis')),
    })
  }
  return {
    symbols,
    data,
    signed: data.some((point) => point.short > 0 || point.gross > 1 + 1e-6),
    basis: 'observed_equity',
  }
}

/** 按多空分别累计的区间定位鼠标指向的股票，颜色重复时仍可准确读取身份。 */
export function allocationBandAt(values: number[], weight: number) {
  if (!Number.isFinite(weight) || weight === 0) return null
  let boundary = 0
  for (let index = 0; index < values.length; index++) {
    const value = values[index]
    if (weight > 0 && value > 0) {
      if (weight > boundary && weight <= boundary + value) return index
      boundary += value
    } else if (weight < 0 && value < 0) {
      if (weight < boundary && weight >= boundary + value) return index
      boundary += value
    }
  }
  return null
}
