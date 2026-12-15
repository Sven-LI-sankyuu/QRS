/** 自选只查快照，同一来源分批更新。详情读主图已有行情。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { ChevronDown, ChevronRight, FolderPlus, Plus, RefreshCw, Star, X } from 'lucide-react'
import { msg, useLocale, localeTag } from '@/lib/i18n'
import { marketChangeClass } from '@/lib/market-colors'
import { code, read, source, type Item, type Quote, type Research, type Bar } from '@/lib/terminal'
import { ChartChoice } from '../chart-choice'
import { Input } from '../ui/input'
import { Dialog, DialogContent, DialogTitle } from '../ui/dialog'
import { Command, CommandList, CommandInput, CommandItem, CommandGroup } from '../ui/command'

export type Group = { name: string; keys: string[] }
export type Details = { item: Item; bars: Bar[]; research?: Research; connection: string }
import type { usePrices } from '@/lib/terminal'
const format = (n: number | null | undefined) =>
  n == null ? '—' : n.toLocaleString(localeTag(), { maximumFractionDigits: n < 1 ? 6 : 4 })
function latestPrice(latest?: Bar, quote?: Quote) {
  return latest && (!quote || (latest.received > quote.at * 1000 && latest.end >= quote.at))
    ? latest.close
    : quote?.price
}
function change(price?: number, previous?: number | null) {
  const delta = price != null && previous != null ? price - previous : null
  const sign = delta != null && delta > 0 ? '+' : ''
  return {
    amount: delta == null ? '—' : sign + delta.toFixed(2),
    pct: delta != null && previous ? sign + ((delta / previous) * 100).toFixed(2) + '%' : '—',
    color: marketChangeClass(delta),
  }
}

export function SymbolSearch({ pick, close }: { pick: (item: Item) => void; close: () => void }) {
  const [q, setQ] = useState('')
  const results = useQuery({
    queryKey: ['terminal-search', q],
    queryFn: ({ signal }) => read<Item[]>('symbols', { q }, signal),
    staleTime: 60000,
    retry: false,
  })
  const matches = results.data ?? []
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close()
      }}
    >
      <DialogContent className="overflow-hidden p-2">
        <DialogTitle className="px-3 pt-2">{msg('review.searchInstruments')}</DialogTitle>
        <Command shouldFilter={false} loop>
          <CommandInput autoFocus placeholder={msg('terminal.search')} value={q} onValueChange={setQ} />
          <CommandList className="max-h-[55dvh]">
            {results.isLoading
              ? msg('review.loading')
              : results.isError
                ? msg('terminal.failure')
                : !matches.length && msg('terminal.empty')}
            {[...new Set(matches.map((m) => m.market))].map((market) => (
              <CommandGroup heading={market} key={market}>
                {matches
                  .filter((m) => m.market === market)
                  .map((m) => (
                    <CommandItem key={m.key} value={m.key} onSelect={() => pick(m)}>
                      <b className="w-24">{m.code}</b>
                      <span className="truncate">{m.name}</span>
                      <span className="ml-auto shrink-0 text-xs text-muted-foreground">{source(m.key)}</span>
                    </CommandItem>
                  ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
      </DialogContent>
    </Dialog>
  )
}

function DetailsCard({ current, info, quote }: { current: string; info?: Details; quote?: Quote }) {
  const bars = info?.bars ?? []
  const latest = bars.at(-1)
  const price = latestPrice(latest, quote)
  const diff = change(price, quote?.previous)
  const history = bars.slice(-21, -1)
  const average =
    history.length === 20 && history.every((b) => b.volume != null)
      ? history.reduce((n, b) => n + b.volume!, 0) / 20
      : null
  const research = info?.research
  return (
    <div className="space-y-3 px-3 pb-4 text-xs">
      <div className="text-muted-foreground">
        {info?.item.name} · {source(current)}
      </div>
      <div className="tabular-nums">
        <strong className="text-2xl font-semibold tracking-tight">{format(price)}</strong>{' '}
        {info?.item.currency}
        <div className={'text-sm ' + diff.color}>
          {diff.amount} {diff.pct}{' '}
          <span className="text-xs text-muted-foreground">
            {quote?.basis === '24h' ? '24h' : quote?.basis === 'previous' ? msg('common.previousClose') : ''}
          </span>
        </div>
      </div>
      <div className="flex justify-between text-muted-foreground">
        <span>
          {info?.item.market} · {info && productLabel(info.item.product)}
        </span>
        <span>{info?.connection}</span>
      </div>
      {quote?.low != null && quote.high != null && quote.high > quote.low && price != null && (
        <div>
          <div className="flex justify-between tabular-nums">
            <span>{format(quote.low)}</span>
            <span>{quote.basis === '24h' ? '24h' : msg('terminal.dayRange')}</span>
            <span>{format(quote.high)}</span>
          </div>
          <div className="relative mt-2 h-1 rounded bg-muted">
            <i
              className="absolute -top-1 h-3 w-1 rounded bg-primary"
              style={{
                left:
                  Math.max(0, Math.min(100, ((price - quote.low) / (quote.high - quote.low)) * 100)) + '%',
              }}
            />
          </div>
        </div>
      )}
      {latest?.volume != null && average != null && average > 0 && (
        <div>
          <div className="flex justify-between">
            <span>VOL {format(latest.volume)}</span>
            <span>MA20 {format(average)}</span>
          </div>
          <div className="mt-2 h-1 bg-muted">
            <div
              className="h-full bg-sky-500"
              style={{ width: (100 * latest.volume) / (latest.volume + average) + '%' }}
            />
          </div>
        </div>
      )}
      {research?.experiments?.length ? (
        <div className="flex flex-col gap-1 border-t pt-2">
          {msg('terminal.tests')} · {research.experiments.length}
          {research.experiments.map((id) => (
            <Link
              key={id}
              className="truncate underline"
              to="/experiments/$experimentId"
              params={{ experimentId: id }}
            >
              {id}
            </Link>
          ))}
        </div>
      ) : null}
      {Object.entries(research?.paper ?? {}).map(([id, n]) => (
        <Link
          key={id}
          className="block truncate underline"
          to="/deployments/$deploymentId"
          params={{ deploymentId: id }}
        >
          {msg('terminal.paper')} {format(n)} · {id}
        </Link>
      ))}
    </div>
  )
}

function productLabel(product: string) {
  const labels: Record<string, string> = {
    equity: msg('terminal.equity'),
    spot: msg('terminal.spot'),
    usdt_perpetual: msg('terminal.perp'),
    index: msg('terminal.index'),
    yield: msg('terminal.yield'),
    fx: msg('terminal.fx'),
    continuous_future: msg('terminal.future'),
  }
  return labels[product] ?? product.toUpperCase()
}

export function Watchlist({
  groups,
  update,
  current,
  pick,
  info,
  openSearch,
  quotes,
  closed,
  setClosed,
}: {
  groups: Group[]
  update: (groups: Group[]) => void
  current: string
  pick: (key: string) => void
  info?: Details
  closed: boolean
  setClosed: (v: boolean) => void
  openSearch: (group: number) => void
  quotes: ReturnType<typeof usePrices>
}) {
  useLocale()
  const [folded, setFolded] = useState<number[]>([])
  const [split, setSplit] = useState(55)
  const [name, setName] = useState<string | null>(null)
  const names = [msg('terminal.crypto'), msg('terminal.us'), msg('terminal.indices'), msg('terminal.china')]
  return (
    <div className="flex h-full min-h-0 flex-col text-xs">
      <div className="flex h-9 shrink-0 items-center border-b px-2">
        <b className="mr-auto">{msg('terminal.watchlist')}</b>
        <ChartChoice title={msg('terminal.group')} onClick={() => setName('')}>
          <FolderPlus />
        </ChartChoice>
        <ChartChoice title={msg('review.add')} onClick={() => openSearch(-2)}>
          <Plus />
        </ChartChoice>
      </div>
      {name !== null && (
        <form
          className="flex items-center px-2"
          onSubmit={(event) => {
            event.preventDefault()
            if (name.trim()) update([...groups, { name: name.trim(), keys: [] }])
            setName(null)
          }}
        >
          <Input
            autoFocus
            placeholder={msg('terminal.group')}
            maxLength={30}
            className="h-7 text-xs"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          <ChartChoice type="submit">
            <Plus />
          </ChartChoice>
          <ChartChoice onClick={() => setName(null)}>
            <X />
          </ChartChoice>
        </form>
      )}
      <div className="@container overflow-y-auto" style={{ height: closed ? '100%' : split + '%' }}>
        <div className="watch-row sticky top-0 z-10 border-b bg-background py-1 text-muted-foreground">
          <span className="pl-2 text-left">{msg('terminal.symbol')}</span>
          <span>{msg('terminal.last')}</span>
          <span className="watch-delta">Δ</span>
          <span>Δ %</span>
        </div>
        {groups.map((g, i) => (
          <div key={i}>
            <div className="flex h-6 items-center border-b bg-muted/40">
              <ChartChoice
                className="min-w-0 flex-1 justify-start truncate"
                onClick={() => setFolded((v) => (v.includes(i) ? v.filter((n) => n !== i) : [...v, i]))}
              >
                {folded.includes(i) ? <ChevronRight /> : <ChevronDown />}
                {g.name || names[i]}
              </ChartChoice>
              {i >= 4 && !g.keys.length && (
                <ChartChoice onClick={() => update(groups.filter((_, j) => i !== j))}>
                  <X />
                </ChartChoice>
              )}
              <ChartChoice title={msg('review.add')} onClick={() => openSearch(i)}>
                <Plus />
              </ChartChoice>
            </div>
            {!folded.includes(i) &&
              g.keys.map((key) => {
                const q = quotes.prices[key]
                const latest = key === current ? info?.bars.at(-1) : undefined
                const price = latestPrice(latest, q)
                const error = quotes.errors[key],
                  d = change(price, q?.previous)
                const title = [
                  source(key),
                  q?.basis === 'previous' ? msg('common.previousClose') : q?.basis,
                  q && new Date(q.at * 1000).toLocaleString(),
                  error,
                ]
                  .filter(Boolean)
                  .join(' · ')
                return (
                  <div
                    className={
                      'watch-row group h-7 cursor-pointer border-b border-border/50 font-mono tabular-nums hover:bg-muted ' +
                      (key === current ? 'bg-accent' : '')
                    }
                    key={key}
                    title={title}
                  >
                    <button
                      type="button"
                      className="absolute inset-0"
                      aria-label={code(key) + ' ' + source(key)}
                      onClick={() => pick(key)}
                    />
                    <span className="truncate text-left font-sans font-semibold">
                      {code(key)}
                      <sup className="ml-0.5 text-muted-foreground">
                        {key.startsWith('perp:')
                          ? 'P'
                          : key.startsWith('mark:')
                            ? 'M'
                            : !key.startsWith('spot:')
                              ? 'D'
                              : ''}
                      </sup>
                    </span>
                    <span>
                      {format(price)}
                      {q && key.endsWith('^TNX') ? '%' : ''}
                    </span>
                    <span className={'watch-delta ' + d.color}>{d.amount}</span>
                    <span className={d.color}>{d.pct}</span>
                    {error && (
                      <ChartChoice
                        className="relative size-5 p-0"
                        title={msg('common.retry')}
                        onClick={() => quotes.retry(key)}
                      >
                        <RefreshCw className="size-3" />
                      </ChartChoice>
                    )}
                    <ChartChoice
                      className={
                        'absolute hidden bg-background group-hover:flex focus:flex ' +
                        (error ? 'right-5' : 'right-0')
                      }
                      title={msg('review.remove')}
                      onClick={() =>
                        update(
                          groups.map((x, j) =>
                            j === i ? { ...x, keys: x.keys.filter((k) => k !== key) } : x,
                          ),
                        )
                      }
                    >
                      <Star className="size-3 fill-current" />
                    </ChartChoice>
                  </div>
                )
              })}
          </div>
        ))}
      </div>
      <div
        className="relative h-px before:absolute before:inset-x-0 before:-inset-y-1 shrink-0 cursor-row-resize touch-none bg-border ring-2 ring-transparent hover:bg-primary"
        onPointerDown={(e) => e.currentTarget.setPointerCapture(e.pointerId)}
        onPointerMove={(e) => {
          if (e.currentTarget.hasPointerCapture(e.pointerId)) {
            const rect = e.currentTarget.parentElement!.getBoundingClientRect()
            setSplit(Math.min(82, Math.max(18, ((e.clientY - rect.top - 36) / rect.height) * 100)))
          }
        }}
      />
      <div className={'min-h-0 overflow-y-auto ' + (closed ? 'shrink-0' : 'flex-1')}>
        <ChartChoice
          className="h-9 w-full justify-start px-3 text-base text-foreground"
          onClick={() => setClosed(!closed)}
        >
          {closed ? <ChevronRight /> : <ChevronDown />}
          {code(current)}
        </ChartChoice>
        {!closed && <DetailsCard current={current} info={info} quote={quotes.prices[current]} />}
      </div>
    </div>
  )
}
