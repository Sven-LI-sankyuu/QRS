import { msg } from '@/lib/i18n'
/** 冻结图层只读原记录；参考图层由用户显式添加，按窗口和来源隔离缓存。 */
import { useState } from 'react'
import { useQueries } from '@tanstack/react-query'
import { ChevronDown, Plus, Trash2 } from 'lucide-react'
import { Button } from './ui/button'
import { Input } from './ui/input'
import { Checkbox } from './ui/checkbox'
import { Label } from './ui/label'
import { Popover, PopoverContent, PopoverTitle, PopoverTrigger } from './ui/popover'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './ui/select'
import { ChartChoice } from './chart-choice'
import type { MarketReviewSource, CandleBar, IndicatorLine } from '@/lib/market-review'
import { quantity, reviewTime } from '@/lib/review-comparison'

const options = {
  get MA() {
    return msg('review.movingAverage')
  },
  get EMA() {
    return msg('review.exponentialMovingAverage')
  },
  get BOLL() {
    return msg('review.bollingerBands')
  },
  get RSI() {
    return msg('review.relativeStrengthIndex')
  },
  get MACD() {
    return msg('review.movingAverageConvergenceDivergence')
  },
  get VOL() {
    return msg('review.volumeMovingAverage')
  },
  get factor() {
    return msg('review.publishedFactors')
  },
}
const colors = ['#8b5cf6', '#0891b2', '#ec4899', '#64748b', '#c084fc', '#0284c7']
export type PlotLine = IndicatorLine & { color: string; id: string; group: string }
export function useReviewLayers(
  source: MarketReviewSource | undefined,
  instrument: string | null | undefined,
  interval: string,
  bars: CandleBar[],
  active: CandleBar | undefined,
  zone: string,
  ready = true,
) {
  const [added, setAdded] = useState<string[]>([])
  const [hidden, setHidden] = useState<string[]>([])
  const [panes, setPanes] = useState(true)
  const [period, setPeriod] = useState('20')
  const [kind, setKind] = useState('MA')
  const start = bars[0]?.open_at,
    end = bars.at(-1)?.close_at
  const types = ['strategy', ...added]
  const results = useQueries({
    queries: types.map((type) => {
      const [kind, period] = type.split(':')
      const filter = {
        instrument_id: instrument!,
        interval,
        start,
        end: end!,
        kind,
        period: period ? Number(period) : undefined,
      }
      return {
        queryKey: ['review-indicators', source?.key, filter],
        queryFn: ({ signal }: { signal: AbortSignal }) => source!.indicators(filter, signal),
        enabled: ready && !!source && !!instrument && !!start && !!end,
        staleTime: Infinity,
        retry: false,
      }
    }),
  })
  const lines: PlotLine[] = results.flatMap(
    (r, i) =>
      r.data?.lines.map((line, j) => ({
        ...line,
        id: types[i] + ':' + line.key,
        group: types[i],
        color: colors[(i * 2 + j) % colors.length],
      })) ?? [],
  )
  const visible = lines.filter((l) => !hidden.includes(l.id) && (panes || l.pane === 'overlay'))
  const toggle = (id: string) =>
    setHidden(hidden.includes(id) ? hidden.filter((k) => k !== id) : [...hidden, id])
  const code = kind === 'factor' ? kind : kind + ':' + period
  const at = active && Date.parse(active.close_at)
  const current = (l: IndicatorLine) => l.points.filter((p) => at && Date.parse(p.at) === at)
  const valid =
    kind === 'factor' || (/^[1-9]\d*$/.test(period) && Number(period) >= 2 && Number(period) <= 500)
  const control = (
    <Popover>
      <PopoverTrigger render={<ChartChoice />}>
        {msg('review.indicator', { v0: visible.length || '' })}
        <ChevronDown className="size-3" />
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="max-h-[min(26rem,var(--available-height))] w-[min(19rem,90vw)] overflow-y-auto p-3 text-xs"
      >
        <div className="flex items-center justify-between">
          <PopoverTitle>{msg('review.usedByStrategy')}</PopoverTitle>
          <Label className="gap-1.5 text-xs">
            <Checkbox checked={panes} onCheckedChange={setPanes} />
            {msg('review.showSubplot')}
          </Label>
        </div>
        {types.map((t, i) => (
          <div key={t} className="space-y-1.5">
            {i > 0 && (
              <div className="flex items-center justify-between border-t pt-1 font-medium">
                {msg('review.temporaryReference', { v0: t.replace(':', ' ') })}
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={msg('review.remove') + t}
                  className="size-6 p-0"
                  onClick={() => setAdded(added.filter((a) => a !== t))}
                >
                  <Trash2 className="size-3.5" />
                </Button>
              </div>
            )}
            {results[i]?.isFetching && <div role="status">{msg('review.loading')}</div>}
            {results[i]?.data?.lines.length === 0 && (
              <div className="text-muted-foreground">
                {i ? msg('review.noReadingsForThisWindow') : msg('review.noFrozenIndicatorsInThisWindow')}
              </div>
            )}
            {results[i]?.error && <div role="status">{results[i].error.message}</div>}
            {lines
              .filter((l) => l.group === t)
              .map((l) => (
                <Label key={l.id} className="gap-2 py-0.5 text-xs font-normal">
                  <Checkbox checked={!hidden.includes(l.id)} onCheckedChange={() => toggle(l.id)} />
                  <i className="h-0.5 w-4 rounded" style={{ background: l.color }} />
                  {l.name}
                </Label>
              ))}
          </div>
        ))}
        <div className="border-t pt-2 font-medium">{msg('review.temporaryReference2')}</div>
        <Select
          value={kind}
          onValueChange={(v) => {
            if (!v) return
            setKind(v)
            setPeriod(v === 'MACD' ? '9' : v === 'RSI' ? '14' : '20')
          }}
        >
          <SelectTrigger size="sm" aria-label={msg('review.referenceIndicator')} className="w-full text-xs">
            <SelectValue>{options[kind as keyof typeof options]}</SelectValue>
          </SelectTrigger>
          <SelectContent alignItemWithTrigger={false}>
            {Object.entries(options).map(([k, v]) => (
              <SelectItem key={k} value={k}>
                {v}
                {k !== 'factor' && ' · ' + k}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <div className="flex items-center justify-between gap-2">
          {kind !== 'factor' && (
            <Label className="text-xs">
              {kind === 'MACD' ? msg('review.1226SignalPeriod') : msg('review.period')}
              <Input
                className="h-7 w-16 px-2"
                aria-label={msg('review.indicatorPeriod')}
                type="number"
                min={2}
                max={500}
                value={period}
                aria-invalid={!valid}
                onChange={(e) => setPeriod(e.target.value)}
              />
            </Label>
          )}
          <Button
            className="ml-auto h-7 text-xs"
            size="sm"
            disabled={added.includes(code) || added.length >= 5 || !valid}
            onClick={() => setAdded([...added, code])}
          >
            <Plus className="size-3" />
            {added.includes(code) ? msg('review.added') : msg('review.add')}
          </Button>
        </div>
        {!valid && <div role="alert">{msg('review.useAnIntegerFrom2To500')}</div>}
        {added.length >= 5 && <div role="status">{msg('review.limitOf5ReferenceSetsReached')}</div>}
      </PopoverContent>
    </Popover>
  )
  const details = (
    <>
      {results.some((r) => r.error) && (
        <div role="status" className="text-muted-foreground">
          {results
            .filter((r) => r.error)
            .map((r) => r.error!.message)
            .join(' · ')}
        </div>
      )}
      {visible.length > 0 && (
        <details>
          <summary>{msg('review.indicatorReadingsAndSources')}</summary>
          {visible.map((l) => (
            <div key={l.id}>
              <i className="mr-1 inline-block size-2 rounded-full" style={{ background: l.color }} />
              {l.group === 'strategy'
                ? msg('review.usedByStrategy')
                : msg('review.temporaryReference2')} · {l.name} {l.version}
              {current(l).map((p, i) => (
                <div key={i} className="font-mono">
                  {msg('review.available', {
                    v0: quantity(p.value),
                    v1: reviewTime(p.available_at, zone, true),
                    v2: ' ',
                    v3: p.used_at && msg('review.used') + reviewTime(p.used_at, zone, true),
                    v4: p.decision_id,
                    v5: p.release_id,
                  })}
                </div>
              ))}
            </div>
          ))}
        </details>
      )}
    </>
  )
  return { control, visible, details }
}
