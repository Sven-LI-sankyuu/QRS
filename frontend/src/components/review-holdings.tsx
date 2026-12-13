/** 从完整账户快照定位证券，目标只在已知后展示，保留生效和失效边界。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { formatPercent, formatNumber } from '@/lib/format'
import type { MarketReviewSource, PositionResult, PositionRow, Target } from '@/lib/market-review'
import { quantity, reviewTime } from '@/lib/review-comparison'
import { ChartChoice } from './chart-choice'
import { QueryError } from './domain'

function validTargets(targets: Target[], at: string) {
  const current = new Map<string, Target>(),
    pending = new Map<string, Target>()
  const time = Date.parse(at)
  if (!Number.isFinite(time)) return { current: [], pending: [] }
  for (const t of targets) {
    if (Date.parse(t.known) > time || Date.parse(t.expires) <= time) continue
    const group = Date.parse(t.effective) > time ? pending : current
    const previous = group.get(t.symbol)
    if (!previous || Date.parse(previous.known) < Date.parse(t.known)) group.set(t.symbol, t)
  }
  return { current: [...current.values()], pending: [...pending.values()] }
}

export function ReviewHoldings({
  source,
  data,
  row,
  date,
  zone,
  single,
  hasPosition,
  onFocus,
  highlight,
  enter,
}: {
  source: MarketReviewSource
  data: PositionResult
  row?: PositionRow
  date?: string
  zone: string
  single: boolean
  hasPosition: boolean
  onFocus: (s: string | null) => void
  highlight: string | null
  enter: (s: string) => void
}) {
  const [search, setSearch] = useState('')
  const [readAt, setReadAt] = useState('')
  const details = useQuery({
    queryKey: ['review-detail', source.key, readAt],
    queryFn: ({ signal }) => source.positions({ at: readAt }, signal),
    enabled: !!readAt,
    staleTime: Infinity,
  })
  const readingCurrent = !!readAt && readAt === row?.at
  const exact = readingCurrent ? details.data : undefined
  const list = exact?.detail ?? row?.weights ?? []
  const visible = list.filter((w) => w.symbol.toLowerCase().includes(search.toLowerCase()))
  const { current, pending } = validTargets(exact?.targets ?? data.targets ?? [], date ?? '')
  const prior = data.rows.filter((r) => date && Date.parse(r.at) <= Date.parse(date) && r.complete).at(-1)
  const lastTrade = data.rows
    .filter((r) => date && Date.parse(r.at) <= Date.parse(date) && r.turnover_ratio_percent)
    .at(-1)
  return (
    <>
      {!row?.complete && !hasPosition && (
        <div>
          {row?.reason ?? '该时点未记录实仓'}
          {prior && ' · 最近快照 ' + reviewTime(prior.at, zone)}
        </div>
      )}
      {data.blocked && <div>完整绘制超过预算，可检索标的或缩短区间</div>}
      {data.grouped && <div>区间平均绝对权重前 15 名 · 其余按多空汇总</div>}
      {!single && row?.complete && (
        <>
          <div className="flex flex-wrap justify-between gap-1">
            <span>
              {row.short < 0
                ? '多 ' +
                  formatPercent(row.long * 100) +
                  ' / 空 ' +
                  formatPercent(row.short * 100) +
                  ' / 净敞口 '
                : row.basis === 'notional_exposure'
                  ? '名义敞口 '
                  : '总仓位 '}
              {formatPercent(100 * (row.long + row.short))}
            </span>
            <span>持仓 {row.count}</span>
          </div>
          {(data.grouped || data.targets_on_demand) && !exact && (
            <ChartChoice onClick={() => setReadAt(row.at)}>读取完整持仓与目标</ChartChoice>
          )}
          {readingCurrent && details.error && <QueryError error={details.error} />}
          <div className="review-table">
            <input
              className="w-full border-b"
              value={search}
              onFocus={() => {
                if (data.grouped) setReadAt(row.at)
              }}
              onChange={(e) => setSearch(e.target.value)}
              aria-label="搜索实际持仓"
              placeholder="搜索标的"
            />
            <span>权重</span>
            <span>市值</span>
          </div>
          {visible.map((w) => (
            <div key={w.symbol} className="review-table">
              <button
                className={highlight === w.symbol ? 'font-bold text-blue-500' : 'text-left'}
                onClick={() => onFocus(highlight === w.symbol ? null : w.symbol)}
              >
                {w.symbol}
              </button>
              <span>{formatPercent(w.weight * 100)}</span>
              <button
                title={'净数量 ' + quantity(w.quantity) + ' · 进入 K 线'}
                onClick={() => enter(w.symbol)}
              >
                {formatNumber(w.market_value)}
              </button>
            </div>
          ))}
          {highlight && <ChartChoice onClick={() => enter(highlight)}>{highlight} · K 线</ChartChoice>}
        </>
      )}
      {pending.map((t) => (
        <div key={t.symbol}>
          待生效目标 {t.symbol} {formatPercent(t.weight * 100)} · {reviewTime(t.effective, zone)}
        </div>
      ))}
      <details>
        <summary>目标仓位与换手对照</summary>
        <div>
          最近成交日 {lastTrade?.date ?? '—'} · 双边换手 {formatPercent(row?.turnover_ratio_percent)}
        </div>
        {current.map((t) => {
          const w = list.find((v) => v.symbol === t.symbol)
          return (
            <div key={t.symbol}>
              {t.symbol} · 目标 {formatPercent(t.weight * 100)} · 偏离{' '}
              {formatPercent(w ? (w.weight - t.weight) * 100 : null)} · {reviewTime(t.effective, zone)} 至{' '}
              {reviewTime(t.expires, zone)}
            </div>
          )
        })}
        {date && !current.length && (!data.targets_on_demand || exact) && <div>未记录有效目标</div>}
      </details>
    </>
  )
}
