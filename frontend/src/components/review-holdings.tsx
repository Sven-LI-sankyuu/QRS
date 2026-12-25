import { msg, useLocale } from '@/lib/i18n'
/** 从完整账户快照定位证券，目标只在已知后展示，保留生效和失效边界。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { formatPercent, formatNumber } from '@/lib/format'
import { allocationColor, observedSymbols } from '@/lib/allocation'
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
  slots,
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
  slots: Map<string, number> | null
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
  const weights = row?.weights ?? []
  const list = exact?.detail ?? weights.flatMap((w) => w.members ?? [w])
  const bands = useMemo(
    () => slots ?? new Map(observedSymbols(data.rows).map((symbol, index) => [symbol, index])),
    [data.rows, slots],
  )
  const groups = new Map(weights.filter((w) => w.group_side).map((w) => [w.group_side, w.symbol]))
  const needsDetail = weights.some((w) => w.group_side && !w.members)
  const visible = list
    .filter((w) => (w.weight || w.quantity) && w.symbol.toLowerCase().includes(search.toLowerCase()))
    .sort((a, b) => Math.abs(b.weight) - Math.abs(a.weight) || a.symbol.localeCompare(b.symbol))
  const { current, pending } = validTargets(exact?.targets ?? data.targets ?? [], date ?? '')
  const cutoff = Date.parse(date ?? '')
  const prior =
    !row?.complete && !hasPosition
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
          <div className="review-table">
            <input
              className="w-full border-b"
              value={search}
              onFocus={() => {
                if (needsDetail) setReadAt(row.at)
              }}
              onChange={(e) => setSearch(e.target.value)}
              aria-label={msg('review.searchActualPositions')}
              placeholder={msg('review.searchInstruments')}
            />
            <span>{msg('common.weight')}</span>
            <span>{msg('review.marketValue')}</span>
          </div>
          {visible.map((w) => {
            const band = bands.has(w.symbol) ? w.symbol : groups.get(w.weight > 0 ? 'long' : 'short')
            const index = band == null ? undefined : bands.get(band)
            return (
              <div key={w.symbol} className="review-table">
                <button
                  className="flex min-w-0 items-center gap-1.5 aria-pressed:font-semibold"
                  aria-pressed={highlight === w.symbol}
                  onClick={() => onFocus(highlight === w.symbol ? null : w.symbol)}
                >
                  <span
                    aria-hidden
                    className="size-2 shrink-0 rounded-sm"
                    title={band === w.symbol ? undefined : band}
                    style={{
                      backgroundColor: index == null ? undefined : allocationColor(index, highlight === band),
                    }}
                  />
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
            )
          })}
          {(needsDetail || data.targets_on_demand) && !exact && (
            <ChartChoice onClick={() => setReadAt(row.at)}>
              {msg('review.loadAllPositionsAndTargets')}
            </ChartChoice>
          )}
          {readingCurrent && details.error && <QueryError error={details.error} />}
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
