/** 复盘接口类型来自后端合同；图表只使用主线真实观测点。 */
import type { components } from '@/lib/api-types.generated'
import type { ChartSeries } from '@/components/trading-chart'
import { toEpochSec, type TimeResolution } from '@/lib/chart-window'

export type ActivityResponse = components['schemas']['ActivityResponse']
export type ActivityItem = components['schemas']['ActivityItem']
export type ActivityDay = components['schemas']['ActivityDay']
export type ActivityRequest = {
  start?: string
  end?: string
  day?: string
  instrument_id?: string
  detail?: boolean
  fills_only?: boolean
  cursor?: number
  limit?: number
}
export type ActivitySource = {
  key: string
  read: (filters: ActivityRequest, signal: AbortSignal) => Promise<ActivityResponse>
}
export type AccountFill = {
  date: string
  kind: NonNullable<ActivityDay['account_marker']>
}
export type ActivityMarker = {
  date: string
  text: string
  kind: 'buy' | 'sell' | 'mixed' | 'portfolio'
}

/** 买卖配色独立于红绿涨跌约定，方向仍由箭头和文字表达。 */
export function tradeColor(kind: ActivityMarker['kind'], dark: boolean) {
  if (kind === 'buy') return dark ? '#60a5fa' : '#1d4ed8'
  if (kind === 'sell') return dark ? '#fbbf24' : '#b45309'
  return dark ? '#d4d4d8' : '#52525b'
}

/** 盘中交易日只读取后端归属，日频直接使用声明的日期索引。 */
export function activityDay(
  data: ActivityResponse | undefined,
  at: string | null,
  resolution: TimeResolution,
) {
  if (!at) return null
  if (resolution === 'day') return at.slice(0, 10)
  return data?.points?.find((point) => toEpochSec(point.date) === toEpochSec(at))?.session_date ?? null
}

/** 日频使用明确交易日；盘中只给有真实发生时刻且正好落于观测点的事件画点。 */
export function activityMarkers(
  activity: ActivityResponse | undefined,
  primary: ChartSeries | undefined,
  resolution: TimeResolution,
): ActivityMarker[] {
  if (!activity || !primary) return []
  const valid = new Map(
    primary.data.filter((point) => point.value != null).map((point) => [toEpochSec(point.date), point.date]),
  )
  const points =
    resolution === 'day'
      ? activity.days.map((day) => ({ ...day, date: day.session_date }))
      : (activity.points ?? [])
  return points.flatMap((day) => {
    const date = valid.get(toEpochSec(day.date))
    if (!date) return []
    if (activity.scope === 'single') {
      return tradeMarkers(date, day.buy_count, day.sell_count)
    }
    return day.preview.length || day.account_fill_count
      ? [
          {
            date,
            text: '',
            kind: 'portfolio',
          },
        ]
      : []
  })
}

/** 同柱分方向计数，组合活动点不参与买卖判断。 */
export function tradeMarkers(date: string, buys = 0, sells = 0): ActivityMarker[] {
  const text = [buys ? `B${buys > 1 ? buys : ''}` : '', sells ? `S${sells > 1 ? sells : ''}` : '']
    .filter(Boolean)
    .join(' / ')
  const kind = buys && sells ? 'mixed' : buys ? 'buy' : 'sell'
  return text ? [{ date, text, kind }] : []
}
