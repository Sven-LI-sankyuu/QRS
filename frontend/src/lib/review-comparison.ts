import { msg } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
/** 首图只比较收盘价。默认共同起点由初始集合确定，临时加入的证券保留自己的起点。 */
import { toEpochSec } from './chart-window'

export type Quote = {
  date: string
  close: number | null
  at: string
  buy_count?: number
  sell_count?: number
}
export type PricePath = {
  symbol: string
  currency: string
  prices: Quote[]
  base_close?: number | null
  trade_reason?: string
}
export function comparePrices(paths: PricePath[], anchorSymbols: string[], fixedBase?: string | null) {
  const sets = paths.map(
    (p) => new Set(p.prices.filter((v) => v.close != null).map((v) => toEpochSec(v.date))),
  )
  const common = (names: string[]) => {
    const selected = paths.flatMap((p, i) => (names.includes(p.symbol) ? [i] : []))
    if (!selected.length) return undefined
    return paths[selected[0]].prices.find((q) => selected.every((i) => sets[i].has(toEpochSec(q.date))))?.date
  }
  const shared = common(paths.map((p) => p.symbol))
  const base = fixedBase === undefined ? common(anchorSymbols) : fixedBase
  const lines = paths.map((p) => {
    const anchor = base && p.prices.find((q) => toEpochSec(q.date) === toEpochSec(base) && q.close != null)
    const first = anchor || p.prices.find((q) => q.close != null)
    const reason = !first
      ? msg('review.noValidPrice')
      : first.close! <= 0
        ? msg('review.nonPositiveStartingPrice')
        : null
    const data = reason
      ? []
      : p.prices.map((q) => ({ ...q, value: q.close == null ? null : (q.close / first!.close! - 1) * 100 }))
    return { ...p, base: first?.date, own: !anchor, reason, data }
  })
  return { base, lines, shared }
}

export function shortSymbol(value: string | undefined | null, symbols: string[]) {
  if (!value) return msg('common.portfolio')
  if (symbols.includes(value)) return value
  const raw = value.replace(/\.(SMART|LOCAL)$/, '').replace(/^BINANCE:(spot|perpetual):/, '')
  return symbols.includes(raw) ? raw : value
}

export function quantity(value: number | undefined | null) {
  if (value == null || !Number.isFinite(value)) return '—'
  return value !== 0 && Math.abs(value) < 1e-12
    ? value.toExponential(4)
    : value.toLocaleString(localeTag(), { maximumFractionDigits: 16 })
}

export function reviewTime(value: string | undefined | null, zone: string, seconds = false) {
  if (!value) return '—'
  if (value.length === 10) return value
  return new Intl.DateTimeFormat('sv-SE', {
    timeZone: zone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    ...(seconds ? { second: '2-digit' } : {}),
  }).format(new Date(value))
}
