/** 价格、成交量与指标共享原生多窗格。逐笔只更新尾部，结构变化才重排图层。 */
import { useEffect, useEffectEvent, useRef, useState, type RefObject } from 'react'
import {
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  LineType,
  type IChartApi,
  type ISeriesApi,
  type Time,
} from 'lightweight-charts'
import { ChevronDown, ChevronUp, Eye, EyeOff, Maximize2, Minimize2, Settings2, X } from 'lucide-react'
import { useAppearance } from '../themes/theme-provider'
import { ChartContextMenu } from '../chart-context-menu'
import { ChartChoice } from '../chart-choice'
import { candleCanvas, styleCandles } from '@/lib/candle-canvas'
import { bindChartWheel, chartTapGuard } from '@/lib/chart-sync'
import { marketChangeClass, readMarketPalette } from '@/lib/market-colors'
import { msg, useLocale } from '@/lib/i18n'
import { type Bar, type Item, type Result, layerId, source } from '@/lib/terminal'
import type { Setting } from '@/lib/watch-layouts'
import { colors } from '@/lib/indicator-options'

type Line = { style: string; id: string; group: string; color: string; values: (number | null)[] }
type Drawn = {
  series: ISeriesApi<'Line'> | ISeriesApi<'Histogram'>
  values: Line['values']
  visible?: boolean
  color?: string
}
type Pane = { name: string; top: number }
const stamp = (b: Bar) => b.time as Time
const settings = { priceLineVisible: false, lastValueVisible: false }
const number = (n: number | null | undefined) => (n == null ? '—' : Number(n.toPrecision(7)).toString())

export function WatchChart({
  settings: appearance,
  sync,
  ratios,
  onRatios,
  onColor,
  bars,
  item,
  interval,
  connection,
  statusLabel,
  results,
  groups,
  hidden,
  onRemove,
  onEdit,
  onHide,
  order,
  onMove,
  chartRef,
  log,
  auto,
  volume,
  busy,
}: {
  settings: Record<string, Setting>
  sync: boolean
  ratios: Record<string, number>
  onRatios: (ratios: Record<string, number>) => void
  onColor: (id: string, color: string) => void
  bars: Bar[]
  item: Item
  interval: string
  connection: string
  statusLabel: string
  results: Result[]
  groups: string[]
  hidden: string[]
  onRemove: (id: string) => void
  onEdit: (id: string) => void
  onHide: (id: string) => void
  onMove: (id: string, by: number) => void
  order: string[]
  chartRef: RefObject<IChartApi | null>
  log: boolean
  auto: boolean
  volume: boolean
  busy: boolean
}) {
  const locale = useLocale()
  const { resolvedTheme, marketColorConvention } = useAppearance()
  const node = useRef<HTMLDivElement>(null)
  const candle = useRef<ISeriesApi<'Candlestick'> | null>(null)
  const histogram = useRef<ISeriesApi<'Histogram'> | null>(null)
  const populated = useRef(false)
  const drawn = useRef(new Map<string, Drawn>())
  const previous = useRef<Bar[]>([])
  const [panes, setPanes] = useState<Pane[]>([])
  const [hover, setHover] = useState<number>()
  const [locked, setLocked] = useState<number>()
  const [max, setMax] = useState('')
  const countdown = useRef<HTMLSpanElement>(null)
  const layout = ['price', ...order].join('|')
  const overlay = (group: string) =>
    /^(MA|EMA|BOLL):/.test(group) ||
    results.some((l) => l.kind === 'preview' && (l.overlay || !l.lines.length) && layerId(l) === group)
  const lines: Line[] = results.flatMap((l, i) =>
    l.lines.map((line, j) => {
      const group = layerId(l)
      return {
        id: group + '/' + line.key,
        group,
        style: 'style' in line ? (line.style ?? 'line') : 'line',
        color:
          appearance[group]?.color ||
          ('color' in line ? line.color : undefined) ||
          colors[(i * 2 + j) % colors.length],
        values: line.values,
      }
    }),
  )
  const structure = JSON.stringify(
    lines.map((l) => [
      l.id,
      l.style,
      overlay(l.group) ? 'price' : l.group.startsWith('VOL:') ? 'volume' : l.group,
    ]),
  )
  const identities = JSON.stringify(['price', ...order].map((id) => appearance[id]?.layer_id ?? id))
  const weights = JSON.stringify(ratios)
  useEffect(() => {
    const chart = candleCanvas(node.current!, false)
    chartRef.current = chart
    candle.current = chart.addSeries(CandlestickSeries, { priceLineVisible: true })
    chart.panes()[0].setStretchFactor(4)
    chart.timeScale().applyOptions({ rightOffset: 5, barSpacing: 8 })
    const unbindWheel = bindChartWheel(chart)
    const tap = chartTapGuard(chart.chartElement())
    chart.subscribeCrosshairMove((e) => setHover(e.time ? Number(e.time) : undefined))
    chart.subscribeClick((e) => {
      if (tap.isTap() && e.time) setLocked((t) => (t === e.time ? undefined : Number(e.time)))
    })
    const store = drawn.current
    return () => {
      unbindWheel()
      tap.dispose()
      chart.remove()
      store.clear()
      previous.current = []
      chartRef.current = null
      candle.current = null
      histogram.current = null
    }
  }, [chartRef])

  useEffect(() => {
    const chart = chartRef.current!
    styleCandles(chart, candle.current!, resolvedTheme, ['1d', '1w'].includes(interval), item.timezone, log)
    chart.priceScale('right').applyOptions({ autoScale: auto })
  }, [chartRef, interval, item.timezone, locale, resolvedTheme, marketColorConvention, log, auto])

  useEffect(() => {
    const chart = chartRef.current!
    const root = node.current!.closest('.terminal')!
    if (!sync) return
    let syncing = false
    const send = (e: { time?: Time; sourceEvent?: unknown }) => {
      if (syncing || (!e.sourceEvent && e.time != null)) return
      root.dispatchEvent(new CustomEvent('watch-crosshair', { detail: { source: chart, time: e.time } }))
    }
    const receive = (event: Event) => {
      const { source, time } = (event as CustomEvent).detail
      if (source === chart) return
      const row = previous.current.find((b) => b.time === time)
      syncing = true
      if (row) chart.setCrosshairPosition(row.close, time, candle.current!)
      else chart.clearCrosshairPosition()
      syncing = false
      setHover(row?.time)
    }
    chart.subscribeCrosshairMove(send)
    root.addEventListener('watch-crosshair', receive)
    return () => {
      if (chartRef.current === chart) chart.unsubscribeCrosshairMove(send)
      root.removeEventListener('watch-crosshair', receive)
    }
  }, [chartRef, sync])

  useEffect(() => {
    const chart = chartRef.current!
    const keys = layout.split('|')
    const store = drawn.current
    const names: string[] = JSON.parse(identities)
    const factors = JSON.parse(weights)
    for (const line of store.values()) chart.removeSeries(line.series)
    store.clear()
    if (histogram.current) chart.removeSeries(histogram.current)
    // 成交量可排在其他副图之后。先按声明建齐窗格，避免异步返回的线落入同一格。
    for (let i = chart.panes().length - 1; i >= keys.length; i--) chart.removePane(i)
    for (let i = chart.panes().length; i < keys.length; i++) chart.addPane(true)
    populated.current = false
    histogram.current = volume
      ? chart.addSeries(
          HistogramSeries,
          { ...settings, priceFormat: { type: 'volume' } },
          keys.indexOf('volume'),
        )
      : null
    const specs: [string, string, string][] = JSON.parse(structure)
    for (const [id, style, pane] of specs.sort((a, b) => keys.indexOf(a[2]) - keys.indexOf(b[2]))) {
      const pos = keys.indexOf(pane)
      if (pos < 0) continue
      const series =
        style === 'histogram'
          ? chart.addSeries(HistogramSeries, settings, pos)
          : chart.addSeries(
              LineSeries,
              {
                ...settings,
                lineWidth: 1,
                lineType: style === 'step' ? LineType.WithSteps : LineType.Simple,
                lineVisible: style !== 'signal',
                pointMarkersVisible: style === 'signal',
                pointMarkersRadius: 4,
              },
              pos,
            )
      store.set(id, { series, values: [] })
    }
    const restore = names.map((name, i) => factors[name] ?? (i ? 1 : 4))
    chart
      .panes()
      .forEach((p, i) =>
        p.setStretchFactor(max && keys.includes(max) ? (keys[i] === max ? 100 : 0.01) : restore[i]),
      )
    const measure = () => {
      const parent = node.current
      if (!parent) return
      const top = parent.getBoundingClientRect().top
      setPanes(
        chart.panes().map((pane, i) => ({
          name: keys[i],
          top: (pane.getHTMLElement()?.getBoundingClientRect().top ?? top) - top,
        })),
      )
    }
    const observer = new ResizeObserver(measure)
    const frame = requestAnimationFrame(() => {
      measure()
      for (const pane of chart.panes()) {
        const element = pane.getHTMLElement()
        if (element) observer.observe(element)
      }
    })
    return () => {
      cancelAnimationFrame(frame)
      observer.disconnect()
      if (max && chartRef.current === chart) chart.panes().forEach((p, i) => p.setStretchFactor(restore[i]))
    }
  }, [chartRef, structure, layout, volume, max, identities, weights])

  const saveSizes = useEffectEvent(onRatios)
  useEffect(() => {
    if (max) return
    const chart = chartRef.current!
    const names: string[] = JSON.parse(identities)
    const element = chart.chartElement()
    const sizes = () => chart.panes().map((p) => p.getStretchFactor())
    let start: number[] | undefined
    const begin = () => {
      start = sizes()
    }
    const end = () => {
      if (!start) return
      const before = start
      start = undefined
      const after = sizes()
      if (
        after.length === names.length &&
        before.length === after.length &&
        after.some((v, i) => Math.abs(v - before[i]) > 0.0001)
      ) {
        saveSizes(
          Object.fromEntries(
            names.flatMap((name, i) => (name.startsWith('factor:') ? [] : [[name, after[i]]])),
          ),
        )
      }
    }
    element.addEventListener('pointerdown', begin, true)
    window.addEventListener('pointerup', end)
    return () => {
      element.removeEventListener('pointerdown', begin, true)
      window.removeEventListener('pointerup', end)
    }
  }, [chartRef, max, identities])

  useEffect(() => {
    const chart = chartRef.current!
    const series = candle.current!
    const prev = previous.current
    const scale = chart.timeScale()
    const range = scale.getVisibleLogicalRange()
    const tail =
      prev.length >= 2 &&
      bars.length >= prev.length &&
      bars.length <= prev.length + 1 &&
      prev[prev.length - 2] === bars[prev.length - 2]
    const price = (b: Bar) => ({ time: stamp(b), open: b.open, high: b.high, low: b.low, close: b.close })
    const palette = readMarketPalette()
    const qty = (b: Bar) =>
      b.volume == null
        ? { time: stamp(b) }
        : { time: stamp(b), value: b.volume, color: b.close >= b.open ? palette.up : palette.down }
    if (bars !== prev) {
      if (tail) for (const b of bars.slice(prev.length - 1)) series.update(price(b))
      else {
        const precision = bars.at(-1)!.close < 1 ? 6 : bars.at(-1)!.close < 100 ? 4 : 2
        series.applyOptions({ priceFormat: { type: 'price', precision, minMove: 10 ** -precision } })
        series.setData(bars.map(price))
        if (range && prev.length) {
          const change = bars.findIndex((b) => b.time === prev[0].time)
          if (change >= 0) scale.setVisibleLogicalRange({ from: range.from + change, to: range.to + change })
        }
      }
      previous.current = bars
    }
    const hist = histogram.current
    if (hist) {
      if (tail && bars !== prev && populated.current)
        for (const b of bars.slice(prev.length - 1)) hist.update(qty(b))
      else hist.setData(bars.map(qty))
      populated.current = true
    }
  }, [
    chartRef,
    bars,
    volume,
    layout,
    structure,
    max,
    resolvedTheme,
    marketColorConvention,
    identities,
    weights,
  ])

  useEffect(() => {
    for (const line of lines) {
      const record = drawn.current.get(line.id)
      if (!record) continue
      const { series, values } = record
      const visible = !hidden.includes(line.group)
      if (record.visible !== visible || record.color !== line.color) {
        series.applyOptions({ visible, color: line.color })
        record.visible = visible
        record.color = line.color
      }
      if (values === line.values || line.values.length !== bars.length) continue
      const point = (v: number | null, i: number) =>
        v == null || (line.style === 'signal' && v === 0)
          ? { time: stamp(bars[i]) }
          : { time: stamp(bars[i]), value: v }
      const length = values.length
      if (
        !line.group.startsWith('preview:') &&
        length > 1 &&
        length <= bars.length &&
        bars.length <= length + 1 &&
        values[length - 2] === line.values[length - 2]
      ) {
        for (let i = length - 1; i < bars.length; i++) series.update(point(line.values[i], i))
      } else series.setData(line.values.map(point))
      record.values = line.values
    }
  }, [bars, lines, hidden])

  const latest = bars.at(-1)!
  const countdownActive = connection === 'live' && !latest.closed && !['1d', '1w'].includes(interval)
  useEffect(() => {
    if (!countdownActive) return
    const update = () => {
      const el = countdown.current
      const y = candle.current?.priceToCoordinate(latest.close)
      if (!el || y == null) return
      const left = Math.max(0, latest.end - Math.floor(Date.now() / 1000))
      el.textContent = new Date(left * 1000).toISOString().slice(left >= 3600 ? 11 : 14, 19)
      el.style.top = y + 10 + 'px'
    }
    update()
    const timer = setInterval(update, 500)
    return () => clearInterval(timer)
  }, [countdownActive, latest])
  const cursor = locked ?? hover
  const active = cursor == null ? -1 : bars.findIndex((b) => b.time === cursor)
  const index = active < 0 ? bars.length - 1 : active
  const bar = bars[index]
  const change = bar.close - (bars[index - 1]?.close ?? bar.open)
  const controls = (id: string) => (
    <span className="inline-flex bg-background/60 opacity-0 group-hover:opacity-100 focus-within:opacity-100 [@media(hover:none)]:opacity-100">
      <ChartChoice title={msg('terminal.visible')} onClick={() => onHide(id)}>
        {hidden.includes(id) ? <EyeOff /> : <Eye />}
      </ChartChoice>
      {appearance[id] && (
        <input
          className="size-4 cursor-pointer bg-transparent"
          type="color"
          aria-label={msg('terminal.color')}
          value={appearance[id].color ?? lines.find((l) => l.group === id)?.color ?? '#148bff'}
          onChange={(e) => onColor(id, e.target.value)}
        />
      )}
      {appearance[id]?.type === 'builtin' && (
        <ChartChoice title={msg('review.indicatorPeriod')} onClick={() => onEdit(id)}>
          <Settings2 />
        </ChartChoice>
      )}
      <ChartChoice title={msg('review.remove')} onClick={() => onRemove(id)}>
        <X />
      </ChartChoice>
    </span>
  )
  const legend = (id: string) => {
    const layer = results.find((l) => layerId(l) === id)
    return (
      <div
        key={id}
        className="group pointer-events-auto flex w-fit max-w-full overflow-x-auto items-center gap-1 whitespace-nowrap tabular-nums @min-[540px]:gap-1.5 [&>span:not(:last-child)]:bg-background/35 [&>span:not(:last-child)]:leading-tight"
      >
        <span className={hidden.includes(id) ? 'opacity-50' : ''}>
          {layer?.kind === 'preview' ? (
            <span data-preview={layer.name} title={layer.detail}>
              {msg('terminal.preview')} · {layer.name} {layer.status}
            </span>
          ) : layer?.kind === 'factor' ? (
            msg('terminal.official') + ' · ' + layer.name
          ) : (
            id.replace(':', ' ')
          )}
        </span>
        {layer?.state === 'missing'
          ? msg('terminal.noVolume')
          : layer?.state === 'warming'
            ? msg('terminal.warming')
            : layer && layer.state !== 'ready'
              ? msg('terminal.failure')
              : !hidden.includes(id) &&
                lines
                  .filter((l) => l.group === id)
                  .map((l) => (
                    <span key={l.id} style={{ color: l.color }}>
                      {layer?.kind === 'preview' &&
                        (l.style === 'signal' ? msg('terminal.signal') + ' ' : '') + l.id.split('/')[1] + ' '}
                      {number(l.values[index])}
                    </span>
                  ))}
        {controls(id)}
      </div>
    )
  }
  return (
    <ChartContextMenu chartRef={chartRef} className="min-h-0 flex-1 overflow-hidden">
      <div
        ref={node}
        className="absolute inset-0 isolate"
        aria-label={msg('review.singleInstrumentCandlesticks')}
      />
      <div className="pointer-events-none absolute inset-0 overflow-hidden text-[11px] font-medium [text-shadow:0_0_2px_var(--background)]">
        {max !== 'price' && max && layout.split('|').includes(max) ? null : (
          <div className={'absolute top-1 right-16 ' + (busy ? 'left-7' : 'left-2')}>
            <div className="flex flex-wrap items-center gap-x-1.5">
              <span
                title={statusLabel}
                aria-label={statusLabel}
                className={
                  'pointer-events-auto size-2 shrink-0 rounded-full ' +
                  (connection === 'live'
                    ? 'bg-emerald-500'
                    : connection === 'interrupted'
                      ? 'bg-destructive'
                      : connection === 'closed'
                        ? 'bg-muted-foreground'
                        : 'bg-amber-500')
                }
              />
              <span className="bg-background/35 text-xs leading-tight font-semibold">
                {item.name} · {interval} · {source(item.key)}
              </span>
              <span className={'bg-background/35 font-mono leading-tight ' + marketChangeClass(change)}>
                O {bar.open} H {bar.high} L {bar.low} C {bar.close} {change > 0 ? '+' : ''}
                {number(change)}
              </span>
              {locked != null && (
                <ChartChoice className="pointer-events-auto" onClick={() => setLocked(undefined)}>
                  {new Date(locked * 1000).toLocaleString(locale, { timeZone: item.timezone })}
                  <X />
                </ChartChoice>
              )}
            </div>
            {groups.filter(overlay).map(legend)}
          </div>
        )}
        {panes.slice(1).map(
          ({ name, top }, i) =>
            name &&
            (!max || !layout.split('|').includes(max) || name === max) && (
              <div
                key={name}
                className="absolute right-[70px] left-2 flex items-start justify-between [&>div:first-child]:min-w-0 [&>div:first-child]:overflow-x-auto"
                style={{ top: top + 2 }}
              >
                <div>
                  {name === 'volume' ? (
                    <>
                      <span className="bg-background/35 leading-tight">
                        VOL{' '}
                        {bar.volume == null ? msg('terminal.noVolume') : bar.volume.toLocaleString(locale)}
                      </span>
                      {groups.filter((id) => id.startsWith('VOL:')).map(legend)}
                    </>
                  ) : (
                    legend(name)
                  )}
                </div>
                <div className="pointer-events-auto flex shrink-0 bg-background/90">
                  <ChartChoice disabled={!i} title={msg('terminal.up')} onClick={() => onMove(name, -1)}>
                    <ChevronUp />
                  </ChartChoice>
                  <ChartChoice
                    disabled={i === panes.length - 2}
                    title={msg('terminal.down')}
                    onClick={() => onMove(name, 1)}
                  >
                    <ChevronDown />
                  </ChartChoice>
                  <ChartChoice
                    title={msg('review.fullScreen')}
                    onClick={() => setMax(max === name ? '' : name)}
                  >
                    {max === name ? <Minimize2 /> : <Maximize2 />}
                  </ChartChoice>
                  <ChartChoice
                    title={msg('review.remove')}
                    onClick={() => {
                      setMax('')
                      onRemove(name)
                    }}
                  >
                    <X />
                  </ChartChoice>
                </div>
              </div>
            ),
        )}
        {countdownActive && (
          <span ref={countdown} className="absolute right-0 w-[68px] bg-background text-center font-mono" />
        )}
      </div>
    </ChartContextMenu>
  )
}
