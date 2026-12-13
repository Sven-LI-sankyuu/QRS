/** 单资产复盘直接使用后端生成类型，所有来源都绑定固定运行或观察代。 */
import type { components } from '@/lib/api-types.generated'

export type ReviewCapabilities = components['schemas']['ReviewCapabilities']
export type CandleBar = components['schemas']['CandleBar']
export type ReviewCandles = components['schemas']['ReviewCandles']
export type ReviewEquity = components['schemas']['ReviewEquity']
export type CandleRequest = {
  interval: string
  start?: string
  end?: string
  direction?: 'backward' | 'forward'
  limit?: number
}
export type EquityRequest = {
  resolution: 'day' | 'intraday'
  start?: string
  end?: string
  limit?: number
}
export type MarketReviewSource = {
  key: string
  capabilities: (signal: AbortSignal) => Promise<ReviewCapabilities>
  candles: (filters: CandleRequest, signal: AbortSignal) => Promise<ReviewCandles>
  equity: (filters: EquityRequest, signal: AbortSignal) => Promise<ReviewEquity>
}
