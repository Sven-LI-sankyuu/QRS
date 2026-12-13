/** 涨跌合同来自后端；画布读取与 CSS 文字共用的当前颜色。 */
import type { RuntimeConfig } from '@/lib/runtime-config'

export type MarketColorConvention = RuntimeConfig['market_color_convention']

const directionalMetrics = new Set([
  'total_net_pnl',
  'total_return',
  'annual_return',
  'max_ddpercent',
  'benchmark_total_return_percent',
  'excess_total_return_percent',
  'mean_ic',
  'mean_rank_ic',
  'top_minus_bottom_return',
  'ic',
  'rank_ic',
  'mean_return',
  'path_return',
  'unrealized_pnl',
  'current_drawdown',
])

/** 有限且非零的金融变化值使用方向色；缺失和零值保持中性。 */
export function marketChangeClass(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value === 0) return ''
  return value > 0 ? 'text-market-up' : 'text-market-down'
}

/** 通用指标表只为收益、盈亏、回撤和有方向的信息系数着色。 */
export function marketMetricClass(key: string, value: unknown): string {
  return directionalMetrics.has(key) ? marketChangeClass(value) : ''
}

/** 返回当前计算后的颜色值，供不接受 CSS 变量的画布 API 使用。 */
export function readMarketPalette() {
  const style = getComputedStyle(document.documentElement)
  return {
    up: style.getPropertyValue('--market-up').trim(),
    down: style.getPropertyValue('--market-down').trim(),
    downAreaTop: style.getPropertyValue('--market-down-area-top').trim(),
    downAreaBottom: style.getPropertyValue('--market-down-area-bottom').trim(),
  }
}
