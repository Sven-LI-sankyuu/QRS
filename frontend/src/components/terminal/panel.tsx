/** 一格行情的选择、加载、图层和可视区间。工具栏只展示当前格的操作。 */
import { createPortal } from 'react-dom'
import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Check, Copy, ChartNoAxesCombined, RefreshCw, X } from 'lucide-react'
import type { IChartApi, Time } from 'lightweight-charts'
import { msg, useLocale } from '@/lib/i18n'
import { monthsBefore } from '@/lib/chart-window'
import { options } from '@/lib/indicator-options'
import {
  useHistory,
  useLayers,
  read,
  layerId,
  intervals,
  type Layer,
  type Research,
  type Bar,
} from '@/lib/terminal'
import { ChartChoice } from '../chart-choice'
import { MarketProgress } from '../market-progress'
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover'
import { Input } from '../ui/input'
import { builtin, type Slot } from '@/lib/watch-layouts'
import { usePreviews } from '@/lib/watch-previews'
import { WatchChart } from './chart'
import type { Details } from './watchlist'

const periods = ['1D', '5D', '1M', '3M', '6M', 'YTD', '1Y', '5Y', 'All']
// 命名范围保留默认预热历史，只有范围超出默认窗口时才扩大请求。
function historyDays(pane: Slot) {
  const period = pane.range
  if (typeof period === 'number') return period
  if (!period || period === 'All') return 0
  const days = { '1D': 2, '5D': 6, '1M': 32, '3M': 93, '6M': 185, YTD: 366, '1Y': 367, '5Y': 1828 }[period]
  const step = ({ '1m': 1, '5m': 5, '15m': 15, '1h': 60, '4h': 240 } as Record<string, number>)[pane.interval]
  const depth =
    pane.interval === '1d'
      ? 1827
      : pane.interval === '1w'
        ? 3640
        : /^(spot|perp|mark):/.test(pane.key)
          ? (6000 * step) / 1440
          : pane.interval === '1m'
            ? 7
            : 30
  return days > depth ? days : 0
}
function rangeStart(period: string, time: number) {
  if (period === 'YTD') return Date.UTC(new Date(time * 1000).getUTCFullYear(), 0, 1) / 1000
  if (period.endsWith('D')) return time - parseInt(period) * 86400
  return monthsBefore(time, parseInt(period) * (period.endsWith('Y') ? 12 : 1))
}
function Clock({ zone }: { zone: string }) {
  const locale = useLocale()
  const [time, setTime] = useState(() => new Date())
  useEffect(() => {
    const timer = setInterval(() => setTime(new Date()), 1000)
    return () => clearInterval(timer)
  }, [])
  return (
    <span className="mx-2 hidden whitespace-nowrap font-mono text-[11px] tabular-nums @min-[620px]:inline">
      {time.toLocaleTimeString(locale, { timeZone: zone, hour12: false, timeZoneName: 'shortOffset' })}
    </span>
  )
}

type Factor = NonNullable<Research['factors']>[number]
const factorId = (f: Factor) => f.name + '@' + f.revision
function factorResult(bars: Bar[], factor: Factor) {
  let i = 0
  const values = bars.map((b, index) => {
    let value: number | null = null
    while (i < factor.values.length && factor.values[i][0] <= b.time) {
      const [at, v] = factor.values[i++]
      if (index || at === b.time) value = v
    }
    return value
  })
  return {
    kind: 'factor' as const,
    period: 0,
    name: factorId(factor),
    state: 'ready' as const,
    lines: [{ key: factor.revision, values }],
  }
}

function IndicatorMenu({
  limit,
  layers,
  change,
  factors,
  selected,
  toggle,
  edit,
  setEdit,
  volume,
  toggleVolume,
  failed,
}: {
  limit: number
  layers: Layer[]
  change: (next: Layer[]) => void
  factors: Factor[]
  selected: string[]
  toggle: (f: string) => void
  edit: string
  setEdit: (s: string) => void
  volume: boolean
  toggleVolume: () => void
  failed: boolean
}) {
  const [q, setQ] = useState('')
  const [period, setPeriod] = useState('')
  const kinds = Object.keys(options).filter((k) => k !== 'factor') as Layer['kind'][]
  return (
    <Popover
      open={!!edit}
      onOpenChange={(open) => {
        setEdit(open ? 'add' : '')
        setQ('')
        setPeriod('')
      }}
    >
      <PopoverTrigger render={<ChartChoice title={msg('review.referenceIndicator')} />}>
        <ChartNoAxesCombined />
        <span className="hidden xl:inline">{msg('review.indicator', { v0: layers.length || '' })}</span>
      </PopoverTrigger>
      <PopoverContent align="start" className="max-h-[70dvh] w-[min(21rem,92vw)] overflow-y-auto p-3 text-xs">
        <Input
          placeholder={msg('review.referenceIndicator')}
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <div className="flex items-center gap-2">
          {msg('review.period')}
          <Input
            className="h-7 w-20"
            aria-label={msg('review.indicatorPeriod')}
            type="number"
            min={2}
            max={500}
            placeholder={edit.split(':')[1] ?? '20'}
            value={period}
            onChange={(e) => setPeriod(e.target.value)}
          />
          <ChartChoice selected={volume} onClick={toggleVolume}>
            VOL
          </ChartChoice>
        </div>
        <div className="flex flex-wrap gap-1">
          {layers.map((l) => (
            <ChartChoice
              key={layerId(l)}
              selected={edit === layerId(l)}
              onClick={() => change(layers.filter((x) => x !== l))}
            >
              {l.kind} {l.period}
              <X />
            </ChartChoice>
          ))}
        </div>
        <div className="grid">
          {kinds
            .filter((k) => (k + options[k]).toUpperCase().includes(q.toUpperCase()))
            .map((kind) => {
              const n = Number(
                period || edit.split(':')[1] || (kind === 'MACD' ? 9 : kind === 'RSI' ? 14 : 20),
              )
              const next = { kind, period: n }
              return (
                <ChartChoice
                  key={kind}
                  className="h-8 justify-start"
                  disabled={
                    n < 2 ||
                    n > 500 ||
                    !Number.isInteger(n) ||
                    layers.some((l) => layerId(l) === layerId(next)) ||
                    (edit === 'add' && layers.length >= limit)
                  }
                  onClick={() => {
                    change(
                      edit === 'add'
                        ? [...layers, next]
                        : layers.map((l) => (layerId(l) === edit ? next : l)),
                    )
                    if (edit !== 'add') setEdit('')
                    setPeriod('')
                  }}
                >
                  <b className="w-20 text-left text-foreground">
                    {kind} {n}
                  </b>
                  {options[kind]}
                </ChartChoice>
              )
            })}
        </div>
        <div className="border-t pt-2 font-medium">{msg('review.publishedFactors')}</div>
        {failed && <span>{msg('terminal.rejected')}</span>}
        {!factors.length && <span>{msg('terminal.noFactors')}</span>}
        {factors.map((f) => (
          <ChartChoice
            key={factorId(f)}
            selected={selected.includes(factorId(f))}
            className="h-auto flex-col items-start whitespace-normal break-all text-left"
            onClick={() => toggle(factorId(f))}
          >
            {f.name} · {f.revision}
            <span className="text-[10px]">
              {f.input_version} · {f.parameters}
            </span>
            <span>
              {new Date(f.values[0][0] * 1000).toISOString().slice(0, 10)} –{' '}
              {new Date(f.values.at(-1)![0] * 1000).toISOString().slice(0, 10)}
            </span>
          </ChartChoice>
        ))}
      </PopoverContent>
    </Popover>
  )
}

export type Selection = { key: string; interval: string; days: number }
export function Panel({
  pane,
  changePane,
  sync,
  layoutId,
  revisions,
  original,
  select,
  tools,
  report,
  search,
}: {
  pane: Slot
  original?: Slot
  layoutId: string
  revisions: Record<string, string>
  sync: boolean
  changePane: (patch: Partial<Slot>) => void
  select: (selection: Selection) => void
  tools: HTMLDivElement | null
  report: (info: Details) => void
  search: () => void
}) {
  useLocale()
  const { key, interval, volume } = pane
  const days = historyDays(pane)
  const log = pane.scale === 'log'
  const declared = pane.layers ?? []
  const layers = declared.filter((l) => l.type === 'builtin')
  const change = (next: Layer[], showVolume = volume) => {
    const updated = next.map((l) => {
      const saved =
        layers.find((x) => layerId(l) === layerId(x)) ??
        (edit && edit !== 'add' ? layers.find((x) => layerId(x) === edit) : undefined)
      return saved ? { ...saved, ...l } : builtin(l)
    })
    changePane({
      volume: showVolume,
      layers: [...updated, ...declared.filter((l) => l.type === 'workspace_indicator')],
    })
  }
  const unsupported = (i: string) =>
    !/^(perp|spot|mark):/.test(key) && (['4h', '1w'].includes(i) || (i === '1m' && !key.startsWith('yahoo:')))
  const supported = !unsupported(interval)
  const data = useHistory(key, interval, days, supported)
  const { page, bars } = data
  const { lines, busy, failed } = useLayers(bars, layers, !data.busy && !data.error)
  const item = page?.item
  const chart = useRef<IChartApi | null>(null)
  const [auto, setAuto] = useState(true)
  const [hiddenFactors, setHiddenFactors] = useState<string[]>([])
  const previews = usePreviews(layoutId, pane, original, revisions, bars)
  const [factors, setFactors] = useState<string[]>([])
  const [edit, setEdit] = useState('')
  const [copied, setCopied] = useState('')
  const zone = item?.timezone ?? 'UTC'
  const workspace = useQuery({
    queryKey: ['watch-workspace', key, interval, page?.since, page?.end],
    queryFn: ({ signal }) =>
      read<Research>(
        'research',
        { key, interval, start: String(page!.since), end: String(page!.end) },
        signal,
      ),
    enabled: !!page,
    retry: false,
    staleTime: 60000,
  })
  const connection = {
    sync: msg('terminal.sync'),
    interrupted: msg('terminal.interrupted'),
    delayed: msg('terminal.delayed'),
    closed: msg('terminal.closed'),
    live: msg('terminal.live'),
  }[data.connection]
  useEffect(() => {
    if (tools && item) report({ item, bars, research: workspace.data, connection })
  }, [tools, item, bars, workspace.data, connection, report])
  const toggle = (a: string[], v: string) => (a.includes(v) ? a.filter((x) => x !== v) : [...a, v])
  const published = useMemo(
    () =>
      workspace.data?.factors
        ?.filter((f) => factors.includes(factorId(f)))
        .map((f) => factorResult(bars, f)) ?? [],
    [bars, workspace.data, factors],
  )
  const groups = [...layers.map(layerId), ...previews.map(layerId), ...published.map(layerId)]
  const labels = declared.map((l) => ({
    id: l.type === 'builtin' ? layerId(l) : 'preview:' + l.layer_id,
    setting: l,
  }))
  const settings = Object.fromEntries(labels.map((l) => [l.id, l.setting]))
  const hidden = [...hiddenFactors, ...labels.filter((l) => !l.setting.visible).map((l) => l.id)]
  const panes = [
    ...(volume ? ['volume'] : []),
    ...groups.filter(
      (k) =>
        /^(RSI|MACD|factor):/.test(k) ||
        previews.some((l) => l.kind === 'preview' && !l.overlay && l.lines.length && layerId(l) === k),
    ),
  ]
  const identity = (k: string) => settings[k]?.layer_id ?? k
  const restore = (id: string) => labels.find((l) => l.setting.layer_id === id)?.id ?? id
  const order = (pane.order ?? []).map(restore)
  const sorted = [...order.filter((k) => panes.includes(k)), ...panes.filter((k) => !order.includes(k))]
  const setLayer = (id: string, patch: { visible?: boolean; color?: string }) =>
    changePane({ layers: declared.map((l) => (l.layer_id === identity(id) ? { ...l, ...patch } : l)) })
  const move = (id: string, by: number) => {
    const i = sorted.indexOf(id)
    const next = [...sorted]
    next.splice(i, 1)
    next.splice(i + by, 0, id)
    changePane({ order: next.filter((k) => !k.startsWith('factor:')).map(identity) })
  }
  const remove = (id: string) => {
    if (id === 'volume') {
      change(
        layers.filter((l) => l.kind !== 'VOL'),
        false,
      )
    } else if (id.startsWith('factor:')) setFactors(factors.filter((f) => id !== 'factor:' + f))
    else changePane({ layers: declared.filter((l) => l.layer_id !== identity(id)) })
  }
  const copy = async () => {
    const range = chart.current?.timeScale().getVisibleRange()
    if (!range || !item) return
    const visible = bars.filter((b) => b.time >= Number(range.from) && b.time <= Number(range.to))
    const iso = (t: number) => new Date(t * 1000).toISOString()
    const context = {
      ...item,
      interval,
      from: iso(visible[0].time),
      untilExclusive: iso(visible.at(-1)!.end),
      forming: visible.filter((b) => !b.closed).map((b) => iso(b.time)),
      layers: declared,
      hidden,
      volume,
      connection,
      factors: workspace.data?.factors
        ?.filter((f) => factors.includes(factorId(f)))
        .map((f) => ({
          name: f.name,
          version: f.revision,
          input: f.input_version,
          parameters: f.parameters,
        })),
    }
    try {
      await navigator.clipboard.writeText(msg('terminal.prompt') + '\n' + JSON.stringify(context, null, 2))
      setCopied('ok')
    } catch {
      setCopied('error')
    }
    setTimeout(() => setCopied(''), 2500)
  }
  function applyRange() {
    const scale = chart.current?.timeScale()
    if (!scale || data.busy || !pane.range || !bars.length) return
    if (typeof pane.range === 'number' || pane.range === 'All') scale.fitContent()
    else {
      const last = bars.at(-1)!.time
      scale.setVisibleRange({
        from: Math.max(bars[0].time, rangeStart(pane.range, last)) as Time,
        to: last as Time,
      })
    }
  }
  const restoreRange = useEffectEvent(applyRange)
  useEffect(() => {
    restoreRange()
  }, [pane.range, data.busy])
  const loading = supported && (data.busy || busy)
  const status =
    data.error ??
    (failed
      ? msg('terminal.failure')
      : data.connection === 'interrupted'
        ? msg('terminal.interrupted')
        : undefined)
  const disabled = (i: string) => (item ? !item.intervals.includes(i) : unsupported(i))
  return (
    <div
      className="@container relative flex h-full min-h-0 flex-col overflow-hidden"
      data-bars={bars.length}
      data-pane={pane.pane_id}
      data-symbol={key}
      data-interval={interval}
      data-state={data.connection}
    >
      {tools &&
        createPortal(
          <>
            <select
              data-tour="mw-symbol-period"
              aria-label={msg('review.period')}
              className="h-7 bg-background text-xs sm:hidden"
              value={interval}
              onChange={(e) => select({ key, interval: e.target.value, days: 0 })}
            >
              {intervals.map((i) => (
                <option key={i} disabled={disabled(i)}>
                  {i}
                </option>
              ))}
            </select>
            <div data-tour="mw-symbol-period" className="hidden items-center border-x px-1 sm:flex">
              {intervals.map((i) => (
                <ChartChoice
                  key={i}
                  selected={interval === i}
                  disabled={disabled(i)}
                  onClick={() => select({ key, interval: i, days: 0 })}
                >
                  {i}
                </ChartChoice>
              ))}
            </div>
            <div data-tour="mw-indicators-agent" className="flex shrink-0 items-center gap-1">
              <IndicatorMenu
                layers={layers}
                limit={8 - previews.length}
                change={(next) => {
                  change(next, volume || next.some((l) => l.kind === 'VOL'))
                }}
                factors={workspace.data?.factors ?? []}
                selected={factors}
                toggle={(id) => setFactors(toggle(factors, id))}
                edit={edit}
                setEdit={setEdit}
                volume={volume}
                toggleVolume={() => (volume ? remove('volume') : changePane({ volume: true }))}
                failed={!!workspace.data?.rejected || workspace.isError}
              />
              <ChartChoice title={msg('terminal.agent')} disabled={!bars.length} onClick={copy}>
                {copied === 'ok' ? <Check /> : <Copy />}
                <span className="hidden 2xl:inline">{msg('terminal.agent')}</span>
                {copied === 'error' && msg('terminal.copyError')}
              </ChartChoice>
            </div>
          </>,
          tools,
        )}
      {loading && <MarketProgress busy message={msg('terminal.progress', { v0: bars.length })} />}
      {item && bars.length ? (
        <WatchChart
          bars={bars}
          item={item}
          interval={interval}
          connection={data.connection}
          statusLabel={connection}
          results={[...lines, ...previews, ...published]}
          settings={settings}
          sync={sync}
          ratios={pane.pane_ratios ?? {}}
          onRatios={(ratios) => changePane({ pane_ratios: { ...pane.pane_ratios, ...ratios } })}
          onColor={(id, color) => setLayer(id, { color })}
          groups={groups}
          hidden={hidden}
          onHide={(id) =>
            settings[id]
              ? setLayer(id, { visible: hidden.includes(id) })
              : setHiddenFactors(toggle(hiddenFactors, id))
          }
          onEdit={setEdit}
          onRemove={remove}
          onMove={move}
          order={sorted}
          log={log}
          auto={auto}
          chartRef={chart}
          volume={volume}
          busy={loading}
        />
      ) : (
        <div className="grid flex-1 place-items-center text-xs text-muted-foreground">
          <ChartChoice onClick={search}>
            {key.split(':')[1]} · {interval}{' '}
            {supported ? (data.error ?? msg('review.loading')) : msg('terminal.unsupported')}
          </ChartChoice>
        </div>
      )}
      {status && (
        <div className="absolute bottom-9 left-2 flex items-center gap-1 rounded bg-background/95 px-1 text-xs text-destructive">
          {status} {bars.length ? new Date(bars.at(-1)!.received).toLocaleTimeString() : ''}
          <ChartChoice title={msg('common.retry')} onClick={data.retry}>
            <RefreshCw />
          </ChartChoice>
        </div>
      )}
      <div className="flex h-7 shrink-0 items-center overflow-x-auto border-t px-1 text-xs">
        {periods.map((p) => (
          <ChartChoice
            className="px-1"
            key={p}
            onClick={() => {
              if (pane.range === p) applyRange()
              else changePane({ range: p as Slot['range'] })
            }}
            disabled={!bars.length}
          >
            {p}
          </ChartChoice>
        ))}
        {page && !!(page.limited || data.missing) && (
          <span title={new Date(page.since * 1000).toISOString()} className="shrink-0 text-amber-600">
            {page.limited
              ? msg('terminal.limit', { v0: bars.length })
              : msg('terminal.gapCount', { v0: data.missing })}
          </span>
        )}
        <span className="flex-1" />
        <Clock zone={zone} />
        <ChartChoice selected={log} onClick={() => changePane({ scale: log ? 'linear' : 'log' })}>
          log
        </ChartChoice>
        <ChartChoice selected={auto} onClick={() => setAuto(!auto)}>
          auto
        </ChartChoice>
      </div>
    </div>
  )
}
