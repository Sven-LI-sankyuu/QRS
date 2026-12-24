import { msg, useLocale } from '@/lib/i18n'
/** 从完整账户快照定位证券，目标只在已知后展示，保留生效和失效边界。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { formatPercent, formatNumber } from '@/lib/format'
import { lastMatching } from '@/lib/chart-window'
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
  useLocale()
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
  const cutoff = Date.parse(date ?? '')
  const prior = !row?.complete && !hasPosition
    ? lastMatching(data.rows, (r) => r.complete && Date.parse(r.at) <= cutoff)
    : undefined
  const lastTrade = lastMatching(data.rows, (r) => !!r.turnover_ratio_percent && Date.parse(r.at) <= cutoff)
  return (
    <>
      {!row?.complete && !hasPosition && (
        <div>
          {row?.reason ?? msg('review.noRecordedPositionAtThisTime')}
          {prior && msg('review.lastSnapshot') + reviewTime(prior.at, zone)}
        </div>
      )}
      {data.blocked && <div>{msg('review.tooManyPointsSearchInstrumentsOrShorten')}</div>}
      {data.grouped && <div>{msg('review.top15ByMeanAbsoluteWeightRemaining')}</div>}
      {!single && row?.complete && (
        <>
          <div className="flex flex-wrap justify-between gap-1">
            <span>
              {row.short < 0
                ? msg('review.long3') +
                  formatPercent(row.long * 100) +
                  msg('review.short3') +
                  formatPercent(row.short * 100) +
                  msg('review.netExposure2')
                : row.basis === 'notional_exposure'
                  ? msg('review.notionalExposure2')
                  : msg('review.grossPosition')}
              {formatPercent(100 * (row.long + row.short))}
            </span>
            <span>{msg('review.positions2', { v0: row.count })}</span>
          </div>
          {(data.grouped || data.targets_on_demand) && !exact && (
            <ChartChoice onClick={() => setReadAt(row.at)}>
              {msg('review.loadAllPositionsAndTargets')}
            </ChartChoice>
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
              aria-label={msg('review.searchActualPositions')}
              placeholder={msg('review.searchInstruments')}
            />
            <span>{msg('common.weight')}</span>
            <span>{msg('review.marketValue')}</span>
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
                title={msg('review.netQuantity') + quantity(w.quantity) + msg('review.openCandles')}
                onClick={() => enter(w.symbol)}
              >
                {formatNumber(w.market_value)}
              </button>
            </div>
          ))}
          {highlight && (
            <ChartChoice onClick={() => enter(highlight)}>
              {msg('review.candles', { v0: highlight })}
            </ChartChoice>
          )}
        </>
      )}
      {pending.map((t) => (
        <div key={t.symbol}>
          {msg('review.pendingTarget', {
            v0: t.symbol,
            v1: formatPercent(t.weight * 100),
            v2: reviewTime(t.effective, zone),
          })}
        </div>
      ))}
      <details>
        <summary>{msg('review.targetPositionsAndTurnover')}</summary>
        <div>
          {msg('review.lastFillDateTwoWayTurnover', {
            v0: lastTrade?.date ?? '—',
            v1: formatPercent(row?.turnover_ratio_percent),
          })}
        </div>
        {current.map((t) => {
          const w = list.find((v) => v.symbol === t.symbol)
          return (
            <div key={t.symbol}>
              {msg('review.targetDeviationTo', {
                v0: t.symbol,
                v1: formatPercent(t.weight * 100),
                v2: ' ',
                v3: formatPercent(w ? (w.weight - t.weight) * 100 : null),
                v4: reviewTime(t.effective, zone),
                v5: ' ',
                v6: reviewTime(t.expires, zone),
              })}
            </div>
          )
        })}
        {date && !current.length && (!data.targets_on_demand || exact) && (
          <div>{msg('review.noValidTargetRecorded')}</div>
        )}
      </details>
    </>
  )
}
