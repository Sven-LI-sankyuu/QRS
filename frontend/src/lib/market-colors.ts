/** 涨跌合同来自后端；画布读取与 CSS 文字共用的当前颜色。 */
import type { RuntimeConfig } from '@/lib/runtime-config'

export type MarketColorConvention = RuntimeConfig['market_color_convention']

const directionalMetrics = new Set([
  'total_net_pnl', 'total_return', 'annual_return', 'max_ddpercent',
  'benchmark_total_return_percent', 'excess_total_return_percent',
  'mean_ic', 'mean_rank_ic', 'top_minus_bottom_return',
  'ic', 'rank_ic', 'mean_return', 'path_return',
  '累计收益率', '净资产变化率', '今日净资产变化', '净资产增减', '累计损益', '浮动损益',
  '未实现盈亏', '已实现盈亏', '未实现损益', '已实现损益', '毛损益', '净损益',
  '最近有效累计净损益', '最近有效累计收益率', '账户收益率',
  '累计收益率（手工估算）', '日频最大回撤（手工估算）',
  '最大回撤（已观测）', '当前回撤（已观测）',
  '日涨跌', '价格涨跌', '复权日收益',
])

/** 有限且非零的金融变化值使用方向色；缺失和零值保持中性。 */
export function marketChangeClass(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value) || value === 0) return ''
  return value > 0 ? 'text-market-up' : 'text-market-down'
}

/** 通用指标表只为收益、盈亏、回撤和有方向的信息系数着色。 */
export function marketMetricClass(key: string, value: unknown): string {
  if (!directionalMetrics.has(key.replace(/（[A-Z]{3}）$/, ''))) return ''
  if (typeof value === 'string') {
    const number = value.trim().match(
      /^([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s*%|\s+[A-Z]{3})?$/,
    )
    return number ? marketChangeClass(Number(number[1].replaceAll(',', ''))) : ''
  }
  return marketChangeClass(value)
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
