/** 本机浏览数据。每格只订阅已选身份，历史、尾部与计算结果各自校验。 */
import { useEffect, useRef, useState } from 'react'
import { businessFetch, confirmSession, sessionEnd } from './public-return'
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

class RequestFailure extends Error {
  constructor(message: string, readonly status: number, readonly retryAt: number) {
    super(message)
  }
}

export async function read<T>(
  path: string,
  args: Record<string, string>,
  signal: AbortSignal,
  body?: unknown,
): Promise<T> {
  const response = await businessFetch(url(path, args), {
    signal,
    ...(body
      ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
      : {}),
  })
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail
    const labels: Record<string, string> = {
      upstream_protocol: msg('terminal.protocol'),
      upstream_denied: msg('terminal.denied'),
      upstream_transport: msg('terminal.disconnect'),
      busy: msg('terminal.busy'),
      internal: msg('terminal.internal'),
    }
    throw new RequestFailure(
      Object.hasOwn(labels, detail) ? labels[detail] :
      response.status === 429
        ? msg('terminal.rate')
        : response.status === 504
          ? msg('terminal.timeout')
          : msg('terminal.failure'),
      response.status,
      Date.now() + (Number(response.headers.get('Retry-After')) || 0) * 1000,
    )
  }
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
    const signal = AbortSignal.any([controller.signal, sessionEnd])
    let current: Data = initial
    let stream: EventSource | undefined
    let timer = 0
    let reconnect = 1000
    let syncing = false
    let repairTimer = 0
    let repairAt = 0
    let repairDelay = 1000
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
      if (syncing || signal.aborted || !current.page || failed || document.hidden) return
      if (Date.now() < repairAt) {
        if (!repairTimer) {
          repairTimer = window.setTimeout(() => {
            repairTimer = 0
            void repair()
          }, repairAt - Date.now())
        }
        return
      }
      clearTimeout(repairTimer)
      repairTimer = 0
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
        repairAt = 0
        repairDelay = 1000
      } catch (error) {
        if (signal.aborted) return
        const failure = error instanceof RequestFailure ? error : undefined
        if (failed || (failure && [400, 401, 403, 404, 422].includes(failure.status))) {
          failed = true
          stream?.close()
          clearTimeout(timer)
          push({ connection: 'interrupted', error: failure?.message ?? msg('terminal.gaps') })
          return
        }
        // 限流窗口由本轮历史读取持有，流重连和标签页恢复不能提前结束等待。
        repairAt = Math.max(Date.now() + repairDelay, failure?.retryAt ?? 0)
        repairDelay = Math.min(30000, repairDelay * 2)
        push({ connection: 'interrupted' })
      } finally {
        syncing = false
        if (!failed && !signal.aborted && (repairAt > Date.now() || (epoch !== generation && pending.length))) {
          void repair()
        }
      }
    }
    const startStream = () => {
      if (signal.aborted || failed) return
      const active = new EventSource(url('stream', { key, interval }))
      stream = active
      const lost = () => {
        generation++
        pending = []
        push({ connection: 'interrupted' })
      }
      active.onerror = async () => {
        if (signal.aborted || failed || active !== stream) return
        active.close()
        stream = undefined
        lost()
        await confirmSession()
        if (signal.aborted || failed || stream) return
        clearTimeout(timer)
        timer = window.setTimeout(startStream, reconnect)
        reconnect = Math.min(30000, reconnect * 2)
      }
      active.onmessage = (e) => {
        if (signal.aborted || failed || active !== stream) return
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
          reconnect = 1000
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
    let polling = false
    const poll = async () => {
      if (signal.aborted || document.hidden || polling || failed) return
      polling = true
      let delay = 30000
      try {
        const page = await load()
        push({
          bars: mergeBars(current.bars, page.bars),
          connection: page.status === 'closed' ? 'closed' : 'delayed',
        })
      } catch (error) {
        push({ connection: 'interrupted' })
        if (error instanceof RequestFailure) {
          if ([400, 403, 422].includes(error.status)) failed = true
          delay = Math.max(delay, error.retryAt - Date.now())
        }
      } finally {
        polling = false
      }
      if (!signal.aborted && !failed) timer = window.setTimeout(poll, delay)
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
        if (!liveKey(key)) timer = window.setTimeout(poll, 30000)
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
        failed = failed || !current.page
        if (failed) stream?.close()
        push({ busy: false, error: e instanceof Error ? e.message : msg('terminal.failure') })
      }
    }
    const visible = () => {
      if (document.hidden || !current.page) return
      if (liveKey(key)) void repair()
      else {
        clearTimeout(timer)
        void poll()
      }
    }
    signal.addEventListener('abort', () => {
      stream?.close()
      clearTimeout(timer)
      clearTimeout(repairTimer)
    }, { once: true })
    document.addEventListener('visibilitychange', visible, { signal })
    if (!signal.aborted) void run()
    return () => controller.abort()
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
    const signal = AbortSignal.any([controller.signal, sessionEnd])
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
  const retry = useRef<(key: string) => void>(() => {})
  useEffect(() => {
    const controller = new AbortController()
    const signal = AbortSignal.any([controller.signal, sessionEnd])
    const list = keys.split(',').filter(Boolean)
    const batches = quoteBatches(list)
    const timers = new Set<number>()
    const blocked = new Map<string, number>()
    const latest = new Map<string, number>()
    let order = 0
    async function request(keys: string[], manual = false) {
      const group = keys.filter((k) => {
        const until = blocked.get(k) ?? 0
        return until <= Date.now() || (manual && until === Infinity)
      })
      if (!group.length || signal.aborted) return
      const id = ++order
      group.forEach((k) => latest.set(k, id))
      const fresh = (key: string) => latest.get(key) === id
      try {
        const rows = await read<Quote[]>('quotes', { keys: group.join(',') }, signal)
        if (signal.aborted) return
        if (rows.some((r) => !group.includes(r.key))) throw Error(msg('terminal.failure'))
        group.filter(fresh).forEach((k) => blocked.delete(k))
        const updates = rows.filter((r) => fresh(r.key))
        setPrices((prev) => ({ ...prev, ...Object.fromEntries(updates.map((r) => [r.key, r])) }))
        setErrors((prev) => ({
          ...prev,
          ...Object.fromEntries(
            group.filter(fresh).map((k) => [k, rows.some((r) => r.key === k) ? '' : msg('terminal.empty')]),
          ),
        }))
      } catch (e) {
        if (e instanceof RequestFailure) {
          const until = [400, 403, 422].includes(e.status) ? Infinity : e.retryAt
          group.filter(fresh).forEach((k) => blocked.set(k, until))
        }
        if (!signal.aborted)
          setErrors((prev) => ({
            ...prev,
            ...Object.fromEntries(
              group.filter(fresh).map((k) => [k, e instanceof Error ? e.message : msg('terminal.failure')]),
            ),
          }))
      }
    }
    const active = new Set<string[][]>()
    const work = quoteSources(batches)
    const cycle = async (groups: string[][]) => {
      if (active.has(groups)) return
      active.add(groups)
      for (const batch of groups) {
        if (signal.aborted || document.hidden) break
        await request(batch)
      }
      active.delete(groups)
      if (!signal.aborted && !document.hidden) {
        const timer = window.setTimeout(() => {
          timers.delete(timer)
          void cycle(groups)
        }, 45000)
        timers.add(timer)
      }
    }
    const refresh = () => {
      timers.forEach(clearTimeout)
      timers.clear()
      if (!signal.aborted && !document.hidden) work.forEach((groups) => void cycle(groups))
    }
    retry.current = (key) => {
      if (list.includes(key)) void request([key], true)
    }
    signal.addEventListener('abort', refresh, { once: true })
    document.addEventListener('visibilitychange', refresh, { signal })
    refresh()
    return () => controller.abort()
  }, [keys])
  return { prices, errors, retry: (key: string) => retry.current(key) }
}
