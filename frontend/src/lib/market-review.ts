/** 策略复盘直接使用后端生成类型，所有来源都绑定固定运行或观察代。 */
import type { components } from '@/lib/api-types.generated'

export type ReviewCapabilities = components['schemas']['ReviewCapabilities']
export type CandleBar = components['schemas']['CandleBar']
export type ReviewCandles = components['schemas']['ReviewCandles']
export type ReviewEquity = components['schemas']['ReviewEquity']
export type CandleRequest = {
  instrument_id?: string
  interval: string
  start?: string
  end?: string
  direction?: 'backward' | 'forward'
  limit?: number
}
export type EquityRequest = {
  resolution: 'day' | 'intraday'
  interval?: string
  start?: string
  end?: string
  limit?: number
}
export type PriceBatch = {
  paths: Record<string, import('./review-comparison').PricePath>
  errors: Record<string, string>
}
export type MarketReviewSource = {
  priceBatch?: (
    filters: CandleRequest & { instruments: string; trades: boolean; base?: string },
    signal: AbortSignal,
  ) => Promise<PriceBatch>
  key: string
  indicators: (filters: IndicatorRequest, signal: AbortSignal) => Promise<IndicatorResult>
  prices: (
    filters: CandleRequest & { trades?: boolean; base?: string },
    signal: AbortSignal,
  ) => Promise<import('./review-comparison').PricePath>
  positions: (filters: PositionRequest, signal: AbortSignal) => Promise<PositionResult>
  capabilities: (
    signal: AbortSignal,
    selection?: { instruments: string; interval: string; start?: string; end?: string },
  ) => Promise<ReviewCapabilities>
  candles: (filters: CandleRequest, signal: AbortSignal) => Promise<ReviewCandles>
  equity: (filters: EquityRequest, signal: AbortSignal) => Promise<ReviewEquity>
}

export type PositionRequest = {
  mode?: string
  interval?: string
  start?: string
  end?: string
  at?: string
  focus?: string
  search?: string
}
export type Holding = { symbol: string; weight: number; quantity?: number; market_value?: number }
export type PositionRow = Omit<import('./allocation').ObservedAllocation, 'weights'> & {
  weights: (Holding & { members?: Holding[]; group_side?: 'long' | 'short' })[]
  long: number
  short: number
  count: number
  basis?: string
}
export type Target = {
  symbol: string
  known: string
  effective: string
  expires: string
  weight: number
  quantity: number
}
export type PositionResult = {
  rows: PositionRow[]
  average: Holding[]
  latest: string[]
  turnover?: string[]
  latest_at?: string
  held: number
  blocked: boolean
  grouped: boolean
  detail?: Holding[]
  targets?: Target[]
  targets_on_demand?: boolean
}

export type IndicatorRequest = {
  instrument_id: string
  interval: string
  kind: string
  start: string
  end: string
  period?: number
}
export type IndicatorPoint = {
  at: string
  available_at: string
  used_at?: string
  decision_id?: string
  value: number | null
  release_id?: string
}
export type IndicatorLine = {
  key: string
  name: string
  pane: 'overlay' | 'subpane'
  unit: string
  points: IndicatorPoint[]
  version?: string
}
export type IndicatorResult = {
  kind: string
  interval: string
  revision: string
  input_version: string
  lines: IndicatorLine[]
}

/** 服务器钟面没有 UTC 偏移。只在图表内部借用零偏移坐标，查询与流水保留原始钟面。 */
export function clockAxis(time: string) {
  return time.length === 10 || /(?:Z|[+-]\d\d:\d\d)$/.test(time) ? time : time + 'Z'
}

export function serverClockSeries(source: MarketReviewSource): MarketReviewSource {
  const wall = (time?: string) => time?.replace(/Z$/, '')
  return {
    ...source,
    async candles(filters, signal) {
      const page = await source.candles(
        { ...filters, start: wall(filters.start), end: wall(filters.end) },
        signal,
      )
      return {
        ...page,
        window_start: clockAxis(page.window_start),
        window_end: clockAxis(page.window_end),
        gaps: page.gaps?.map(clockAxis),
        bars: page.bars.map((bar) => ({
          ...bar,
          open_at: clockAxis(bar.open_at),
          close_at: clockAxis(bar.close_at),
        })),
        activity: page.activity && {
          ...page.activity,
          points: page.activity.points?.map((p) => ({ ...p, date: clockAxis(p.date) })),
        },
      }
    },
    async equity(filters, signal) {
      const path = await source.equity(
        { ...filters, start: wall(filters.start), end: wall(filters.end) },
        signal,
      )
      return { ...path, points: path.points?.map((p) => ({ ...p, at: clockAxis(p.at) })) }
    },
    async positions(filters, signal) {
      const result = await source.positions({ ...filters, at: wall(filters.at) }, signal)
      return {
        ...result,
        latest_at: result.latest_at && clockAxis(result.latest_at),
        rows: result.rows.map((row) => ({ ...row, at: clockAxis(row.at) })),
      }
    },
  }
}
