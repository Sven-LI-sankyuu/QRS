/** 本机浏览数据。每格只订阅已选身份，历史、尾部与计算结果各自校验。 */
import { useEffect, useRef, useState } from 'react'
import { z } from 'zod'
import type { components } from './api-types.generated'
import { msg } from './i18n'

type Schema = components['schemas']
export type Item = Schema['WatchSymbol']
export type Bar = Schema['WatchBar']
export type Quote = Schema['WatchQuote']
export type Research = Schema['WatchResearch']
export type Layer = Schema['Layer']
export type Result =
  | Schema['WatchLayer']
  | (Omit<Schema['WatchLayer'], 'kind'> & { kind: 'factor'; name: string })
  | {
      kind: 'preview'
      name: string
      id: string
      period: number
      overlay: boolean
      state: 'ready'
      status: string
      detail?: string
      lines: {
        key: string
        style?: 'line' | 'step' | 'signal' | 'histogram'
        color?: string
        values: (number | null)[]
      }[]
    }
type Page = Schema['WatchPage']
type Tick = Schema['WatchEvent']
export const intervals = ['1m', '5m', '15m', '1h', '4h', '1d', '1w']
export const layerId = (layer: Layer | Result) =>
  layer.kind === 'preview'
    ? 'preview:' + layer.id
    : layer.kind + ':' + (layer.kind === 'factor' ? layer.name : layer.period)
export const code = (key: string) => key.split(':')[1]
export const liveKey = (key: string) => /^(spot|perp):/.test(key)

export function source(key: string) {
  if (key.startsWith('yahoo:')) return 'Yahoo Finance'
  if (key.startsWith('spot:')) return 'Binance · ' + msg('terminal.spot')
  if (key.startsWith('perp:')) return 'Binance · ' + msg('terminal.perp')
  if (key.startsWith('mark:')) return 'Binance · ' + msg('terminal.mark')
  return msg('terminal.east')
}

function url(path: string, args: Record<string, string>) {
  return '/api/terminal/' + path + '?' + new URLSearchParams(args)
}

export async function read<T>(
  path: string,
  args: Record<string, string>,
  signal: AbortSignal,
  body?: unknown,
): Promise<T> {
  const response = await fetch(url(path, args), {
    signal,
    ...(body
      ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
      : {}),
  })
  if (!response.ok)
    throw Error(
      response.status === 429
        ? msg('terminal.rate')
        : response.status === 504
          ? msg('terminal.timeout')
          : msg('terminal.failure'),
    )
  return response.json()
}

const streamMessage: z.ZodType<Tick> = z.object({
  key: z.string(),
  interval: z.string(),
  state: z.enum(['sync', 'tick', 'interrupted']),
  bar: z
    .object({
      time: z.number().int(),
      end: z.number().int(),
      received: z.number(),
      event: z.number(),
      open: z.number(),
      high: z.number(),
      low: z.number(),
      close: z.number(),
      volume: z.number().nonnegative(),
      closed: z.boolean(),
      gap: z.boolean(),
    })
    .nullable(),
})

/** 同一柱按来源事件时间修订，已关闭不可重开，累计成交量不相加。 */
export function mergeBars(bars: Bar[], page: Bar[]) {
  if (!page.length) return bars
  if (!bars.length) return page
  const tail = bars.at(-1)!
  if (page.at(-1)!.time < bars[0].time) return [...page, ...bars].slice(-20000)
  const next = bars.slice()
  const first = page[0].time
  let i = first >= tail.time ? bars.length - 1 : next.findIndex((b) => b.time >= first)
  for (const bar of page) {
    while (i < next.length && next[i].time < bar.time) i++
    const old = next[i]
    if (!old || old.time > bar.time) next.splice(i, 0, bar)
    else if (
      !(old.closed && !bar.closed) &&
      ((bar.closed && !old.closed) ||
        (bar.event ?? -1) > (old.event ?? -1) ||
        (bar.event === null && old.event === null && bar.received > old.received))
    )
      next[i] = old.gap ? { ...bar, gap: true } : bar
    i++
  }
  return next.slice(-20000)
}

type Data = {
  bars: Bar[]
  page?: Page
  busy: boolean
  error?: string
  connection: 'sync' | 'live' | 'interrupted' | 'delayed' | 'closed'
  missing: number
}
const initial: Data = { bars: [], busy: true, connection: 'sync', missing: 0 }

export function useHistory(key: string, interval: string, days: number, enabled: boolean) {
  const [data, setData] = useState<Data>(initial)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    if (!enabled) return
    const controller = new AbortController()
    const { signal } = controller
    let current: Data = initial
    let stream: EventSource | undefined
    let timer = 0
    let syncing = false
    let generation = 0
    let pending: Bar[] = []
    let failed = false
    const push = (change: Partial<Data>) => {
      if (signal.aborted) return
      current = { ...current, ...change }
      setData(current)
    }
    const load = async (until?: number, repair = false) => {
      const page = await read<Page>(
        'history',
        {
          key,
          interval,
          days: String(days),
          ...(until ? { until: String(until), since: String(current.page!.since) } : {}),
          ...(repair ? { repair: 'true' } : {}),
        },
        signal,
      )
      if (
        page.item.key !== key ||
        page.interval !== interval ||
        page.start >= page.end ||
        (until && page.end !== until)
      )
        throw Error(msg('terminal.failure'))
      return page
    }
    const accept = (bar: Bar) => {
      const tail = current.bars.at(-1)
      if (!tail || bar.time > tail.end || (bar.time === tail.end && !tail.closed)) return false
      if (bar.time < tail.time) return true
      if (bar.event === null || bar.received - bar.event > 30000) return false
      push({ bars: mergeBars(current.bars, [bar]), connection: 'live' })
      return true
    }
    const repair = async () => {
      if (syncing || signal.aborted || !current.page || failed) return
      syncing = true
      const epoch = generation
      try {
        const page = await load(undefined, true)
        if (epoch !== generation || signal.aborted) return
        const tail = current.bars.at(-1)
        if (!page.bars.length || (tail && page.bars[0].time > tail.end)) {
          failed = true
          stream?.close()
          push({ error: msg('terminal.gaps') })
          throw Error(msg('terminal.gaps'))
        }
        const patched = mergeBars(current.bars, page.bars)
        if (tail && patched.some((b, i) => i && b.time >= tail.time && b.time !== patched[i - 1].end))
          throw Error(msg('terminal.gaps'))
        if (patched.some((b) => tail && b.time >= tail.time && b !== patched.at(-1) && !b.closed))
          throw Error(msg('terminal.gaps'))
        push({ bars: patched })
        const buffer = pending
        pending = []
        for (const bar of buffer) if (!accept(bar)) throw Error(msg('terminal.gaps'))
      } catch {
        if (epoch === generation) push({ connection: 'interrupted' })
      } finally {
        syncing = false
      }
    }
    const startStream = () => {
      stream = new EventSource(url('stream', { key, interval }))
      const lost = () => {
        generation++
        pending = []
        push({ connection: 'interrupted' })
      }
      stream.onerror = lost
      stream.onmessage = (e) => {
        if (signal.aborted) return
        try {
          const event = streamMessage.parse(JSON.parse(e.data))
          if (
            event.key !== key ||
            event.interval !== interval ||
            !event.bar ||
            event.state === 'interrupted'
          ) {
            lost()
            return
          }
          const bar = event.bar
          if (syncing || event.state === 'sync' || current.connection !== 'live' || !accept(bar)) {
            pending = mergeBars(pending, [bar]).slice(-8)
            if (!syncing) void repair()
          }
        } catch {
          lost()
        }
      }
    }
    const poll = async () => {
      try {
        const page = await load()
        push({
          bars: mergeBars(current.bars, page.bars),
          connection: page.status === 'closed' ? 'closed' : 'delayed',
        })
      } catch {
        push({ connection: 'interrupted' })
      }
      if (!signal.aborted) timer = window.setTimeout(poll, 30000)
    }
    const run = async () => {
      try {
        if (liveKey(key)) startStream()
        const page = await load()
        if (signal.aborted) return
        push({
          page,
          bars: page.bars,
          missing: page.missing,
          connection: liveKey(key) ? current.connection : page.status === 'closed' ? 'closed' : 'delayed',
        })
        if (pending.length) void repair()
        if (!stream) timer = window.setTimeout(poll, 30000)
        let cursor = page.start
        while (cursor > page.since && !signal.aborted && current.bars.length < 20000) {
          const older = await load(cursor)
          cursor = older.start
          const newer = current.bars
          const joined =
            older.trailing_gap && newer.length ? [{ ...newer[0], gap: true }, ...newer.slice(1)] : newer
          push({ bars: mergeBars(joined, older.bars), missing: current.missing + older.missing })
        }
        if (!current.bars.length) throw Error(msg('terminal.empty'))
        push({ busy: false })
      } catch (e) {
        failed = !current.page
        if (failed) stream?.close()
        push({ busy: false, error: e instanceof Error ? e.message : msg('terminal.failure') })
      }
    }
    void run()
    return () => {
      controller.abort()
      stream?.close()
      clearTimeout(timer)
    }
  }, [key, interval, days, attempt, enabled])
  return { ...data, retry: () => setAttempt((v) => v + 1) }
}

/** 递推指标只从固定起点计算，视窗、显隐、拖拽均不重新请求。 */
export function useLayers(bars: Bar[], layers: Layer[], ready: boolean) {
  const [result, setResult] = useState<{ lines: Result[]; busy: boolean; failed: boolean }>({
    lines: [],
    busy: false,
    failed: false,
  })
  const formula = JSON.stringify(layers.map(({ kind, period }) => ({ kind, period })))
  // 同一组参数最多一个在途计算和一个最新修订。新报价不会取消尚未完成的首批计算。
  const submit = useRef<(bars: Bar[]) => void>(() => {})
  useEffect(() => {
    const layers: Layer[] = JSON.parse(formula)
    if (!ready || !layers.length) return
    const controller = new AbortController()
    const { signal } = controller
    let last: { bars: Bar[]; lines: Result[] } | undefined
    let running = false
    let pending: Bar[] | undefined
    const compute = async (bars: Bar[]) => {
      running = true
      const offset =
        last &&
        last.bars.length > 1 &&
        last.bars.length <= bars.length &&
        last.bars[last.bars.length - 2] === bars[last.bars.length - 2]
          ? last.bars.length - 1
          : 0
      if (!last) setResult({ lines: [], busy: true, failed: false })
      const rows = bars.map((b) => [b.time, b.close, b.volume, b.gap])
      try {
        const lines = await read<Result[]>('indicators', {}, signal, { layers, rows, offset })
        if (signal.aborted) return
        if (offset && last)
          for (const [i, l] of lines.entries())
            for (const [j, line] of l.lines.entries()) {
              const prefix = last.lines[i].lines[j]?.values.slice(0, offset) ?? Array(offset).fill(null)
              line.values = prefix.concat(line.values)
            }
        last = { bars, lines }
        setResult({ lines, busy: false, failed: false })
      } catch {
        if (!signal.aborted) setResult({ lines: [], busy: false, failed: true })
      } finally {
        running = false
        if (pending && !signal.aborted) {
          const latest = pending
          pending = undefined
          void compute(latest)
        }
      }
    }
    submit.current = (bars) => {
      if (running) pending = bars
      else void compute(bars)
    }
    return () => {
      controller.abort()
      submit.current = () => {}
    }
  }, [formula, ready])
  useEffect(() => {
    if (ready && layers.length && bars.length) submit.current(bars)
  }, [bars, formula, layers.length, ready])
  return ready && layers.length ? result : { lines: [], busy: false, failed: false }
}

type Prices = Record<string, Quote | undefined>
/** 现货和东方财富允许同源批量读取，其他产品逐标的查询。 */
export function quoteBatches(keys: string[]) {
  const shared = [keys.filter((k) => k.startsWith('spot:')), keys.filter((k) => /^(sh|sz|hk):/.test(k))]
  return [
    ...shared.flatMap((group) =>
      Array.from({ length: Math.ceil(group.length / 16) }, (_, i) => group.slice(i * 16, (i + 1) * 16)),
    ),
    ...keys.filter((k) => !/^(spot|sh|sz|hk):/.test(k)).map((k) => [k]),
  ]
}

/** 同源批次串行，不同来源可独立响应，避免单个来源占满并发配额。 */
export function quoteSources(batches: string[][]) {
  const sources: string[][][] = []
  for (const kind of ['spot', 'east', 'yahoo', 'other']) {
    const work = batches.filter(
      ([k]) =>
        (k.startsWith('spot:')
          ? 'spot'
          : /^(sh|sz|hk):/.test(k)
            ? 'east'
            : k.startsWith('yahoo:')
              ? 'yahoo'
              : 'other') === kind,
    )
    if (work.length) sources.push(work)
  }
  return sources
}

export function usePrices(keys: string) {
  const [prices, setPrices] = useState<Prices>({})
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [again, setAgain] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    const list = keys.split(',').filter(Boolean)
    const batches = quoteBatches(list)
    const timers = new Set<number>()
    async function request(group: string[]) {
      try {
        const rows = await read<Quote[]>('quotes', { keys: group.join(',') }, signal)
        if (signal.aborted) return
        setPrices((prev) => ({ ...prev, ...Object.fromEntries(rows.map((r) => [r.key, r])) }))
        setErrors((prev) => ({
          ...prev,
          ...Object.fromEntries(
            group.map((k) => [k, rows.some((r) => r.key === k) ? '' : msg('terminal.empty')]),
          ),
        }))
      } catch (e) {
        if (!signal.aborted)
          setErrors((prev) => ({
            ...prev,
            ...Object.fromEntries(
              group.map((k) => [k, e instanceof Error ? e.message : msg('terminal.failure')]),
            ),
          }))
      }
    }
    const cycle = async (groups: string[][]) => {
      for (const batch of groups) {
        if (signal.aborted) return
        await request(batch)
      }
      if (!signal.aborted) {
        const timer = window.setTimeout(() => {
          timers.delete(timer)
          void cycle(groups)
        }, 45000)
        timers.add(timer)
      }
    }
    for (const work of quoteSources(batches)) void cycle(work)
    return () => {
      controller.abort()
      timers.forEach(clearTimeout)
    }
  }, [keys])
  useEffect(() => {
    if (!again) return
    const controller = new AbortController()
    void read<Quote[]>('quotes', { keys: again }, controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return
        if (!rows.length) throw Error(msg('terminal.empty'))
        setPrices((p) => ({ ...p, [again]: rows[0] }))
        setErrors((e) => ({ ...e, [again]: '' }))
      })
      .catch((e) => {
        if (!controller.signal.aborted)
          setErrors((p) => ({ ...p, [again]: e instanceof Error ? e.message : msg('terminal.failure') }))
      })
      .finally(() => {
        if (!controller.signal.aborted) setAgain('')
      })
    return () => controller.abort()
  }, [again])
  return { prices, errors, retry: setAgain }
}
