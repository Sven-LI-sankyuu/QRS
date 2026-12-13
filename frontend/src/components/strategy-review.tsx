/** 回测和部署共用市场、账户和实仓。只在首图切换对比或单标的 K 线。 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useInfiniteQuery, useQueries, useQuery } from '@tanstack/react-query'
import { Skeleton } from './ui/skeleton'
import { Tooltip, TooltipTrigger, TooltipContent } from './ui/tooltip'
import { LoaderCircle, Info, Plus, X, ChevronDown, ChevronLeft, ChevronRight } from 'lucide-react'
import { Button } from './ui/button'
import { Input } from './ui/input'
import { Checkbox } from './ui/checkbox'
import { Tabs, TabsList, TabsTrigger } from './ui/tabs'
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover'
import { Command, CommandInput, CommandList, CommandGroup, CommandEmpty, CommandItem } from './ui/command'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './ui/select'
import type { Time } from 'lightweight-charts'
import { CandleChart } from '@/components/candle-chart'
import { ActivitySnapshot } from '@/components/activity-review'
import { EmptyState, QueryError } from '@/components/domain'
import { ChartChoice } from '@/components/chart-choice'
import { TradingChart, type ChartSeries } from '@/components/trading-chart'
import { activityMarkers, tradeMarkers, type ActivityResponse } from '@/lib/activity'
import { toEpochSec, type ChartWindow, type TimeResolution, sliceAndRebaseSeries } from '@/lib/chart-window'
import type { ChartTimeRange } from '@/lib/chart-sync'
import type { CandleRequest, MarketReviewSource, ReviewCapabilities } from '@/lib/market-review'
import { formatNumber, formatPercent } from '@/lib/format'
import type { MetricSummary } from '@/lib/schemas'
import type { ChartScaleMode } from '@/components/time-range-bar'
import type { AllocationPaneConfig, ChartSyncContext } from './strategy-performance'
import { comparePrices, quantity, reviewTime, shortSymbol } from '@/lib/review-comparison'
import { marketChangeClass } from '@/lib/market-colors'
import { useReviewLayers } from './review-layers'
import { useReviewLayout } from './review-layout'
import { ReviewHoldings } from './review-holdings'
import { LazyAllocationChart as AllocationChart } from './result-section'

/** 图层只在时间序列或事件内容变化时重连，悬停不会触发画布重绘。 */
function useChartInputs(timeKey: string, markerKey: string) {
  const timeline = useMemo(() => (timeKey ? timeKey.split('|') : []), [timeKey])
  const markers = useMemo(() => JSON.parse(markerKey) as ReturnType<typeof activityMarkers>, [markerKey])
  return { timeline, markers }
}

/** 同一复盘最多两条走势并行，保留选择顺序，切换时丢弃已取消的排队请求。 */
function priceQueue() {
  const waiting: Array<() => void> = []
  let running = 0
  return async function load<T>(signal: AbortSignal, read: () => Promise<T>) {
    if (running >= 2) await new Promise<void>((resolve) => waiting.push(resolve))
    running++
    try {
      signal.throwIfAborted()
      return await read()
    } finally {
      running--
      waiting.shift()?.()
    }
  }
}

const PAGE_SIZE = 600
const MAX_CANDLES = 20_000

/** 用图表已有空间表达进度，悬停或聚焦时才展开详细信息。 */
function MarketProgress({ message, busy }: { message: string; busy: boolean }) {
  const icon = useRef<HTMLButtonElement>(null)
  const [hover, setHover] = useState(false)
  const [focus, setFocus] = useState(false)
  useEffect(() => {
    const node = icon.current
    const chart = node?.parentElement
    if (!chart || !node) return
    // 图标自身不参与命中测试，左轴缩放与图表拖动仍交给原生画布。
    const move = (event: PointerEvent) => {
      const rect = node.getBoundingClientRect()
      setHover(
        event.clientX >= rect.left &&
          event.clientX <= rect.right &&
          event.clientY >= rect.top &&
          event.clientY <= rect.bottom,
      )
    }
    const leave = () => setHover(false)
    chart.addEventListener('pointermove', move, true)
    chart.addEventListener('pointerleave', leave)
    return () => {
      chart.removeEventListener('pointermove', move, true)
      chart.removeEventListener('pointerleave', leave)
    }
  }, [])
  return (
    <Tooltip open={hover || focus}>
      <TooltipTrigger
        ref={icon}
        onFocus={() => setFocus(true)}
        onBlur={() => setFocus(false)}
        aria-label={message}
        className="pointer-events-none absolute left-1.5 top-1.5 z-10 rounded-sm text-muted-foreground/70 focus-visible:ring-1"
      >
        {busy ? <LoaderCircle className="size-3.5 animate-spin" /> : <Info className="size-3.5" />}
      </TooltipTrigger>
      <TooltipContent className="pointer-events-none" side="right">
        {message}
      </TooltipContent>
    </Tooltip>
  )
}

function pageSize(pages: { bars: unknown[]; gaps?: string[] }[]) {
  const room = MAX_CANDLES - pages.reduce((n, p) => n + p.bars.length + (p.gaps?.length ?? 0), 0)
  return room > 0 ? Math.min(room, PAGE_SIZE) : PAGE_SIZE
}

const PERIODS = ['1m', '5m', '10m', '15m', '1h', '4h', '1d']
const colors = ['#3b82f6', '#d97706', '#8b5cf6', '#0d9488', '#db2777', '#64748b']
const empty: ReviewCapabilities = {
  account_only: false,
  available: false,
  source_id: '',
  revision: '',
  scope: 'unknown',
  has_intraday_equity: false,
}
/** 互斥的首图视图沿用 Tabs 的键盘和选中语义，同时支持横向拖动。 */
function MarketMode({
  compare,
  disabled,
  change,
}: {
  compare: boolean
  disabled: boolean
  change: (compare: boolean) => void
}) {
  const drag = useRef<number | null>(null)
  const moved = useRef(false)
  return (
    <Tabs
      value={compare ? 'compare' : 'candle'}
      onValueChange={(v) => change(v === 'compare')}
      className="shrink-0"
    >
      <TabsList
        aria-label="市场视图"
        className="review-mode relative touch-pan-y select-none"
        onPointerDown={(e) => {
          if (e.button !== 0 || disabled) return
          moved.current = false
          drag.current = e.clientX
          const target = e.target as HTMLElement
          target.setPointerCapture(e.pointerId)
        }}
        onPointerCancel={() => {
          drag.current = null
        }}
        onPointerUp={(e) => {
          if (drag.current === null) return
          const delta = e.clientX - drag.current
          drag.current = null
          if (Math.abs(delta) < 10) return
          moved.current = true
          change(delta < 0)
        }}
        onClickCapture={(e) => {
          if (moved.current && e.detail) {
            e.preventDefault()
            e.stopPropagation()
          }
          moved.current = false
        }}
      >
        <span
          aria-hidden
          className={
            'pointer-events-none absolute inset-y-0.5 left-0.5 w-[calc(50%-2px)] rounded-md bg-background shadow-sm motion-safe:transition-transform dark:bg-accent ' +
            (compare ? '' : 'translate-x-full')
          }
        />
        <TabsTrigger value="compare">走势</TabsTrigger>
        <TabsTrigger value="candle" disabled={disabled}>
          K 线
        </TabsTrigger>
      </TabsList>
    </Tabs>
  )
}

/** 已打开的 K 线可直接切换。新标的在当前运行的交易范围内检索，独立于走势选线。 */
function CandlePicker({
  symbols,
  opened,
  active,
  select,
  close,
}: {
  symbols: string[]
  opened: string[]
  active: string
  select: (symbol: string) => void
  close: (symbol: string) => void
}) {
  const [open, setOpen] = useState(false)
  const current = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    const item = current.current
    if (!item || !item.parentElement) return
    const list = item.parentElement.parentElement!
    const left = item.getBoundingClientRect().left - list.getBoundingClientRect().left
    if (left < 0 || left + item.offsetWidth > list.clientWidth)
      list.scrollLeft += left - (list.clientWidth - item.offsetWidth) / 2
  }, [active, opened.length])
  return (
    <div className="flex min-w-48 flex-1 items-center gap-1">
      <div className="flex min-w-0 gap-1 overflow-x-auto [scrollbar-width:none]">
        {opened.map((s) => (
          <div
            key={s}
            className={'flex shrink-0 items-center rounded-sm ' + (s === active ? 'bg-accent' : '')}
          >
            <ChartChoice
              ref={s === active ? current : null}
              selected={s === active}
              onClick={() => select(s)}
            >
              {s}
            </ChartChoice>
            {opened.length > 1 && (
              <ChartChoice aria-label={'关闭 ' + s + ' K 线'} className="size-5 p-0" onClick={() => close(s)}>
                <X className="size-3" />
              </ChartChoice>
            )}
          </div>
        ))}
      </div>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger
          render={<Button variant="outline" size="sm" className="h-6 shrink-0 gap-1 px-1.5 text-xs" />}
        >
          <Plus className="size-3" />
          添加 K 线
        </PopoverTrigger>
        <PopoverContent align="start" className="w-64 p-0" aria-label="添加或切换 K 线">
          <Command>
            <CommandInput placeholder="搜索交易标的" />
            <CommandList>
              <CommandEmpty>没有匹配的交易标的</CommandEmpty>
              {[opened, symbols.filter((s) => !opened.includes(s))].map(
                (group, i) =>
                  group.length > 0 && (
                    <CommandGroup key={i} heading={i ? '可添加' : '已打开'}>
                      {group.map((s) => (
                        <CommandItem
                          key={s}
                          value={s}
                          data-checked={s === active}
                          onSelect={() => {
                            select(s)
                            setOpen(false)
                          }}
                        >
                          {s}
                        </CommandItem>
                      ))}
                    </CommandGroup>
                  ),
              )}
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>
    </div>
  )
}

export function StrategyReview({
  identity,
  detailsOpen,
  sidebarRef,
  toolbarRef,
  source,
  capabilities = empty,
  returns,
  drawdowns,
  metrics,
  window,
  visibleTimeRange,
  onVisibleTimeRangeChange,
  hoveredDate,
  locked,
  onHoverDate,
  onDateSelect,
  lockDate,
  fitTrigger,
  showMarkers,
  toggleMarkers,
  openDetails,
  scaleMode,
  controls,
  activitySummary,
  activityError,
  deployment,
  focusRequest,
  legacyAllocation,
  sync,
  costDetails,
  loading,
  accountError,
  accountLoading,
  percentage,
  returnLabel,
}: {
  identity?: string
  detailsOpen: boolean
  sidebarRef: (el: HTMLDivElement | null) => void
  toolbarRef: (el: HTMLDivElement | null) => void
  source?: MarketReviewSource
  capabilities?: ReviewCapabilities
  returns: ChartSeries[]
  drawdowns: ChartSeries[]
  metrics?: MetricSummary | null
  window: ChartWindow | null
  visibleTimeRange: ChartTimeRange | null
  onVisibleTimeRangeChange: (range: ChartTimeRange | null) => void
  hoveredDate: string | null
  locked: boolean
  onHoverDate: (date: string | null) => void
  onDateSelect: (date: string) => void
  lockDate: (date: string | null) => void
  fitTrigger: number
  showMarkers: boolean
  toggleMarkers: () => void
  openDetails: (day: string | null) => void
  scaleMode: ChartScaleMode
  controls?: ReactNode
  activitySummary?: ActivityResponse
  activityError: Error | null
  deployment: boolean
  focusRequest: { symbol: string; date: string } | null
  legacyAllocation?: AllocationPaneConfig
  sync: ChartSyncContext
  costDetails: ReactNode
  loading: boolean
  accountError?: Error | null
  accountLoading: boolean
  percentage: boolean
  returnLabel: string
}) {
  const symbols = capabilities.symbols ?? []
  const single = capabilities.scope === 'single'
  const zone = capabilities.timezone ?? 'UTC'
  const [period, setInterval] = useState('')
  const interval = period || capabilities.default_interval || '1d'
  const [focus, setFocus] = useState<string | null>(null)
  const closeOnly =
    capabilities.available &&
    !capabilities.feed_id &&
    !capabilities.input_versions?.length &&
    capabilities.native_interval === '1d'
  const instrument = closeOnly ? null : single ? capabilities.instrument_id : focus
  const compare = !instrument
  const [highlight, setHighlight] = useState<string | null>(null)
  const [basis, setBasis] = useState(deployment ? 'latest' : 'average')
  const [picked, setPicked] = useState<string[] | null>(null)
  const [hidden, setHidden] = useState<string[]>([])
  const [anchor, setAnchor] = useState<{ scope: string; value?: string | null }>()
  const [mode, setMode] = useState('auto')
  const [toolbar, setToolbar] = useState<HTMLDivElement | null>(null)
  const [requested, setRequested] = useState<'day' | 'intraday'>()
  const equityResolution = requested ?? (capabilities.has_intraday_equity ? 'intraday' : 'day')
  const [showDecisions, setShowDecisions] = useState(false)
  const [showDrawdown, setShowDrawdown] = useState(true)
  const [showPosition, setShowPosition] = useState(true)
  const [showActivity, setShowActivity] = useState(true)
  const [jumping, setJumping] = useState(false)
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  const daily = capabilities.native_interval
    ? capabilities.native_interval === '1d' && !deployment
    : sync.resolution === 'day'
  const resolution: TimeResolution = daily ? 'day' : 'second'
  const partial = window && window.preset !== 'all'
  const start = partial ? new Date(window.startSec * 1000).toISOString() : undefined
  const end = partial
    ? new Date(
        (window.endSec + (window.resolution === 'day' && window.endSec % 86400 === 0 ? 86400 : 1)) * 1000,
      ).toISOString()
    : undefined
  const positionFilter = {
    mode,
    start: start?.slice(0, 10),
    end: end ? new Date(Date.parse(end) - 1).toISOString().slice(0, 10) : undefined,
    focus: highlight ?? undefined,
  }
  const positions = useQuery({
    queryKey: ['review-positions', source?.key, positionFilter],
    queryFn: ({ signal }) => source!.positions(positionFilter, signal),
    enabled: !!source && (deployment || loading || !!capabilities.calendar),
    staleTime: Infinity,
  })
  const defaults =
    symbols.length <= 5 && basis !== 'turnover'
      ? symbols
      : basis === 'turnover'
        ? (positions.data?.turnover ?? [])
        : ((basis === 'latest'
            ? positions.data?.latest
            : positions.data?.average.map((r) => r.symbol)
          )?.filter((s) => symbols.includes(s)) ?? [])
  const selected = picked ?? defaults
  const [opened, setOpened] = useState<string[]>([])
  // 同一条走势只读取一次。买卖笔数随价格一起返回，开关仅控制图层与快照。
  const [showTrades, setShowTrades] = useState(true)
  const basisScope = JSON.stringify([source?.key, capabilities.revision, interval, start, end])
  const fixed = anchor?.scope === basisScope ? anchor.value : undefined
  const setBase = (value?: string | null) => setAnchor({ scope: basisScope, value })
  const selection = JSON.stringify(selected)
  const canCompare = !!source && compare && capabilities.available && selected.length > 0
  const basisQuery = useQuery({
    queryKey: ['review-basis', basisScope, selection],
    enabled: canCompare,
    staleTime: Infinity,
    retry: false,
    queryFn: async ({ signal }) => {
      const result = await source!.capabilities(signal, { instruments: selection, interval, start, end })
      if (result.revision !== capabilities.revision) throw new Error('行情观察版本已变化，请刷新页面')
      return result
    },
  })
  const basisInfo = basisQuery.data
  const base = fixed === undefined ? (basisInfo?.common_observation ?? null) : fixed
  const queue = useMemo(() => priceQueue(), [])
  const { paths, errors, pending } = useQueries({
    queries: (canCompare ? selected : []).map((symbol) => ({
      // 原价和成交与归零方式无关，重新对齐只在本机计算。
      queryKey: ['review-prices', basisScope, symbol],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        queue(signal, async () => {
          const data = await source!.prices(
            { instrument_id: symbol, interval, start, end, trades: true, base: base ?? undefined },
            signal,
          )
          if (data.symbol !== symbol) throw new Error('行情标的与请求不符')
          if (base) {
            const at = toEpochSec(base)
            const price = data.prices.find((q) => toEpochSec(daily ? q.date : q.at) === at)?.close ?? null
            if (price !== data.base_close) throw new Error('共同基点与行情不一致')
          }
          return data
        }),
      enabled: !!basisInfo && !basisInfo.comparison_errors?.[symbol],
      retry: false,
      staleTime: Infinity,
    })),
    combine: (results) => ({
      paths: results.flatMap((q) => (q.data ? [q.data] : [])),
      pending: results.some((q) => q.isFetching),
      errors: results.map((q) => q.error),
    }),
  })
  const drawablePaths = useMemo(
    () => paths.filter((p) => !basisInfo?.comparison_errors?.[p.symbol]),
    [paths, basisInfo],
  )
  const comparison = useMemo(
    () =>
      comparePrices(
        drawablePaths.map((p) => ({
          ...p,
          prices: p.prices.map((v) => ({ ...v, date: daily ? v.date : v.at })),
        })),
        drawablePaths.map((p) => p.symbol),
        base,
      ),
    [drawablePaths, daily, base],
  )
  const marketTimeline = useMemo(
    () =>
      (compare ? (basisInfo?.comparison_timeline ?? []) : []).map((t) =>
        daily && t % 86400 === 0
          ? new Date(t * 1000).toISOString().slice(0, 10)
          : new Date(t * 1000).toISOString(),
      ),
    [basisInfo, daily, compare],
  )
  const saved = useRef<{
    range: ChartTimeRange | null
    date: string | null
    period: string
    highlight: string | null
  } | null>(null)
  const [jumpAt, setJumpAt] = useState<string>()
  const [quoteAt, setQuoteAt] = useState<string>()
  const windowAt = quoteAt ?? jumpAt
  function enter(symbol: string, date?: string) {
    if (closeOnly || !symbols.includes(symbol)) return
    if (compare)
      saved.current = { range: visibleTimeRange, date: locked ? hoveredDate : null, period, highlight }
    if (!single)
      setOpened((prev) => [
        ...new Set([...(prev.length ? prev : selected.filter((s) => !hidden.includes(s))), symbol]),
      ])
    setFocus(symbol)
    setHighlight(symbol)
    setQuoteAt(undefined)
    setJumpAt(date)
    if (date) lockDate(date)
  }
  function closeCandle(symbol: string) {
    if (opened.length <= 1) return
    const next = opened.filter((s) => s !== symbol)
    if (instrument === symbol) enter(next[Math.min(opened.indexOf(symbol), next.length - 1)])
    setOpened(next)
  }
  function back() {
    setFocus(null)
    setQuoteAt(undefined)
    setJumpAt(undefined)
    if (saved.current) {
      setInterval(saved.current.period)
      setHighlight(saved.current.highlight)
      onVisibleTimeRangeChange(saved.current.range)
      lockDate(saved.current.date)
      onHoverDate(null)
    }
  }
  const handled = useRef<typeof focusRequest>(null)
  useEffect(() => {
    if (!focusRequest || handled.current === focusRequest || !symbols.length) return
    handled.current = focusRequest
    enter(shortSymbol(focusRequest.symbol, symbols), focusRequest.date)
  })
  const pageKey = JSON.stringify([basisScope, instrument])
  const jumpKey = JSON.stringify([pageKey, windowAt])
  const currentJump = useRef(jumpKey)
  useEffect(() => {
    currentJump.current = jumpKey
  }, [jumpKey])
  const pageEnd =
    end && capabilities.end && Date.parse(end) > Date.parse(capabilities.end)
      ? capabilities.end
      : (end ?? capabilities.end ?? undefined)
  const requestedEnd = windowAt
    ? new Date(
        Math.min(
          Date.parse(windowAt) + (windowAt.length === 10 ? 86400000 : quoteAt ? 0 : 1),
          pageEnd ? Date.parse(pageEnd) : Infinity,
        ),
      ).toISOString()
    : pageEnd
  const enabled = !!source && !!instrument && capabilities.available
  const candles = useInfiniteQuery({
    queryKey: ['review-candles', pageKey],
    enabled,
    initialPageParam: { end: requestedEnd, direction: 'backward' } as Omit<CandleRequest, 'interval'>,
    queryFn: async ({ pageParam, signal }) => {
      const result = await source!.candles(
        {
          ...pageParam,
          instrument_id: instrument!,
          interval,
          limit: pageParam.limit ?? PAGE_SIZE,
          start: pageParam.start ?? start,
        },
        signal,
      )
      if (result.revision !== capabilities.revision || result.interval !== interval)
        throw new Error('行情观察版本或周期已变化，请刷新页面')
      return result
    },
    getNextPageParam: (page, pages, param): Omit<CandleRequest, 'interval'> | undefined => {
      const first = start ?? capabilities.start
      const split =
        param.direction === 'forward' && param.start && first && Date.parse(param.start) > Date.parse(first)
      const before = page.bars[0]?.open_at ?? page.window_start
      return (page.has_more_before || split) && (!first || Date.parse(before) > Date.parse(first))
        ? { end: before, direction: 'backward', limit: pageSize(pages) }
        : undefined
    },
    getPreviousPageParam: (page, pages, param): Omit<CandleRequest, 'interval'> | undefined => {
      // 从指定成交向前查出的首批，仍须从该批之后补到固定观察截止。
      const split =
        param.direction === 'backward' && param.end && pageEnd && Date.parse(param.end) < Date.parse(pageEnd)
      const next = page.bars.at(-1)?.close_at ?? page.window_end
      return (page.has_more_after || split) && (!pageEnd || Date.parse(next) < Date.parse(pageEnd))
        ? { start: next, end: pageEnd, direction: 'forward', limit: pageSize(pages) }
        : undefined
    },
    staleTime: Infinity,
    retry: false,
    maxPages: Math.ceil(MAX_CANDLES / PAGE_SIZE),
  })
  const pages = candles.data?.pages ?? []
  const pageCount = pages.length
  const loadedCount = pages.reduce((n, p) => n + p.bars.length + (p.gaps?.length ?? 0), 0)
  const more = candles.hasNextPage || candles.hasPreviousPage
  const onDemand = more && (loadedCount >= MAX_CANDLES || pageCount >= Math.ceil(MAX_CANDLES / PAGE_SIZE))
  const auto = enabled && !!pageCount && more && !onDemand && !jumping && !candles.isError
  useEffect(() => {
    if (!auto || candles.isFetching) return
    const load =
      candles.hasNextPage && (!candles.hasPreviousPage || pageCount % 2 === 1)
        ? candles.fetchNextPage
        : candles.fetchPreviousPage
    const frame = requestAnimationFrame(() => void load({ cancelRefetch: false }))
    return () => cancelAnimationFrame(frame)
  }, [
    auto,
    candles.isFetching,
    candles.hasNextPage,
    candles.hasPreviousPage,
    candles.fetchNextPage,
    candles.fetchPreviousPage,
    pageCount,
  ])
  const bars = useMemo(
    () =>
      [
        ...new Map((candles.data?.pages ?? []).flatMap((p) => p.bars).map((b) => [b.open_at, b])).values(),
      ].sort((a, b) => toEpochSec(a.open_at) - toEpochSec(b.open_at)),
    [candles.data],
  )
  const keyForBar = (bar: (typeof bars)[number]) => (daily ? bar.session_date : bar.close_at)
  const active = hoveredDate
    ? bars.find((b) => toEpochSec(keyForBar(b)) === toEpochSec(hoveredDate))
    : bars.at(-1)
  const waitingForBar =
    !active &&
    hoveredDate &&
    (!bars.length
      ? candles.isFetching
      : (candles.hasNextPage && toEpochSec(hoveredDate) < toEpochSec(keyForBar(bars[0]))) ||
        (candles.hasPreviousPage && toEpochSec(hoveredDate) > toEpochSec(keyForBar(bars.at(-1)!))))
  const equity = useQuery({
    queryKey: ['review-equity', source?.key, equityResolution, start, end],
    queryFn: ({ signal }) => source!.equity({ resolution: equityResolution, start, end }, signal),
    enabled: !!source && (deployment || !!capabilities.calendar),
    staleTime: Infinity,
  })
  const intraday = useQuery({
    queryKey: ['review-equity', source?.key, 'intraday', start, end],
    queryFn: ({ signal }) => source!.equity({ resolution: 'intraday', start, end }, signal),
    enabled: !!source && capabilities.has_intraday_equity,
    staleTime: Infinity,
  })
  const points = equity.data?.points ?? []
  const indexDate = (p: { at: string; session_date?: string | null }) =>
    daily ? (p.session_date ?? p.at.slice(0, 10)) : p.at
  const latestPoint = points.at(-1)
  const selectedDate =
    hoveredDate ??
    (compare ? comparison.lines[0]?.data.at(-1)?.date : active && keyForBar(active)) ??
    (latestPoint && indexDate(latestPoint)) ??
    returns[0]?.data.at(-1)?.date
  const matches = (value: string) => !!selectedDate && toEpochSec(value) === toEpochSec(selectedDate)
  const selectedEquity =
    points.find((p) => matches(indexDate(p))) ?? (!hoveredDate && deployment ? latestPoint : undefined)
  const asOf = daily ? (active?.close_at ?? selectedEquity?.at) : selectedDate
  const day = active?.session_date ?? selectedEquity?.session_date ?? selectedDate?.slice(0, 10) ?? null
  const activity = useMemo(() => {
    const pages = candles.data?.pages ?? []
    const head = pages.find((p) => p.activity)?.activity
    if (!head) return undefined
    return {
      ...head,
      days: [
        ...new Map(pages.flatMap((p) => p.activity?.days ?? []).map((d) => [d.session_date, d])).values(),
      ],
      points: [...new Map(pages.flatMap((p) => p.activity?.points ?? []).map((v) => [v.date, v])).values()],
    }
  }, [candles.data])
  const markerPoints = useMemo(() => {
    const anchor = new Map(bars.map((b) => [b.open_at, daily ? b.session_date : b.close_at]))
    const data = bars.map((b) => ({ date: b.open_at, value: b.close }))
    const result = showMarkers ? activityMarkers(activity, { name: '价格', color: '', data }, 'minute') : []
    if (showDecisions)
      for (const p of activity?.points ?? [])
        if (p.decision_count && !p.buy_count && !p.sell_count)
          result.push({ date: p.date, text: 'D', kind: 'portfolio' })
    return result
      .map((m) => ({ ...m, date: anchor.get(m.date) ?? m.date }))
      .sort((a, b) => toEpochSec(a.date) - toEpochSec(b.date))
  }, [bars, daily, activity, showMarkers, showDecisions])
  const transactions = (activity?.points ?? [])
    .filter((point) => point.buy_count + point.sell_count > 0)
    .map((point) => bars.find((bar) => bar.open_at === point.date))
    .filter((bar): bar is (typeof bars)[number] => Boolean(bar))
    .sort((a, b) => toEpochSec(a.open_at) - toEpochSec(b.open_at))
  const prior = active
    ? transactions.filter((bar) => toEpochSec(bar.open_at) < toEpochSec(active.open_at)).at(-1)
    : undefined
  const next = active
    ? transactions.find((bar) => toEpochSec(bar.open_at) > toEpochSec(active.open_at))
    : undefined
  /** 跳到真实成交柱；到达已加载边界时继续按页读取，保持当前放大比例。 */
  async function jumpTrade(direction: 'previous' | 'next') {
    if (!active || jumping || candles.isFetching) return
    setJumping(true)
    try {
      let target = direction === 'previous' ? prior : next
      let hasMore = direction === 'previous' ? candles.hasNextPage : candles.hasPreviousPage
      while (!target && hasMore && mounted.current) {
        const result =
          direction === 'previous' ? await candles.fetchNextPage() : await candles.fetchPreviousPage()
        if (!mounted.current || currentJump.current !== jumpKey || result.isError) return
        const pages = result.data?.pages ?? []
        const fillTimes = new Set(
          pages
            .flatMap((page) => page.activity?.points ?? [])
            .filter((point) => point.buy_count + point.sell_count > 0)
            .map((point) => toEpochSec(point.date)),
        )
        const candidates = pages
          .flatMap((page) => page.bars)
          .filter((bar) => fillTimes.has(toEpochSec(bar.open_at)))
          .sort((a, b) => toEpochSec(a.open_at) - toEpochSec(b.open_at))
        target =
          direction === 'previous'
            ? candidates.filter((bar) => toEpochSec(bar.open_at) < toEpochSec(active.open_at)).at(-1)
            : candidates.find((bar) => toEpochSec(bar.open_at) > toEpochSec(active.open_at))
        hasMore = direction === 'previous' ? result.hasNextPage : result.hasPreviousPage
      }
      if (!target || !mounted.current) return
      lockDate(keyForBar(target))
      if (visibleTimeRange) {
        const at = toEpochSec(keyForBar(target))
        const boundary = (value: Time) =>
          toEpochSec(
            typeof value === 'object'
              ? `${value.year}-${String(value.month).padStart(2, '0')}-${String(value.day).padStart(2, '0')}`
              : typeof value === 'number'
                ? new Date(value * 1000).toISOString()
                : value,
          )
        const from = boundary(visibleTimeRange.from),
          to = boundary(visibleTimeRange.to)
        if (at < from || at > to)
          onVisibleTimeRangeChange({
            from: (at - (to - from) / 2) as Time,
            to: (at + (to - from) / 2) as Time,
          })
      }
    } finally {
      if (mounted.current) setJumping(false)
    }
  }
  /** 平移仅改变视口；接近已加载两侧时才读取另一页。 */
  function changeRange(range: ChartTimeRange | null) {
    onVisibleTimeRangeChange(range)
    if (!onDemand || compare || !range || !bars.length || candles.isFetching || candles.isError) return
    const first = toEpochSec(keyForBar(bars[0]))
    const last = toEpochSec(keyForBar(bars.at(-1)!))
    const from =
      typeof range.from === 'number'
        ? range.from
        : toEpochSec(
            typeof range.from === 'string'
              ? range.from
              : `${range.from.year}-${String(range.from.month).padStart(2, '0')}-${String(range.from.day).padStart(2, '0')}`,
          )
    const to =
      typeof range.to === 'number'
        ? range.to
        : toEpochSec(
            typeof range.to === 'string'
              ? range.to
              : `${range.to.year}-${String(range.to.month).padStart(2, '0')}-${String(range.to.day).padStart(2, '0')}`,
          )
    const margin = Math.max(60, ((last - first) / Math.max(1, bars.length)) * 15)
    if (from < first + margin && candles.hasNextPage) void candles.fetchNextPage()
    else if (to > last - margin && candles.hasPreviousPage) void candles.fetchPreviousPage()
  }

  const jumpDone = useRef('')
  useEffect(() => {
    if (!jumpAt || !bars.length || jumpDone.current === jumpKey) return
    const target = bars.find((b) =>
      daily
        ? b.session_date === jumpAt.slice(0, 10)
        : Date.parse(b.open_at) <= Date.parse(jumpAt) &&
          (Date.parse(jumpAt) < Date.parse(b.close_at) ||
            (b.session_close && Date.parse(jumpAt) === Date.parse(b.close_at))),
    )
    if (target) {
      jumpDone.current = jumpKey
      lockDate(keyForBar(target))
    }
  })
  const rebase =
    partial && !daily && points.length
      ? sliceAndRebaseSeries(
          [
            {
              id: 'account',
              valueKind: 'return_percent',
              initialBase: 1,
              resolution,
              data: points.map((p) => ({ date: indexDate(p), value: p.return_pct })),
            },
          ],
          { ...window, resolution, endSec: toEpochSec(end!) },
        ).series[0]
      : null
  const useObserved = !!points.length && !daily
  const dayIndex = new Map(points.flatMap((p) => (p.session_date ? [[p.session_date, p.at] as const] : [])))
  const timed = (lines: ChartSeries[]) =>
    lines.map((l) => ({
      ...l,
      data: l.data.flatMap((p) => {
        if (p.date.length !== 10) return [p]
        const at = dayIndex.get(p.date)
        return at ? [{ ...p, date: at }] : []
      }),
    }))
  const curve = useObserved
    ? [
        {
          name: '账户收益',
          color: '#2563eb',
          data: rebase?.data ?? points.map((p) => ({ date: indexDate(p), value: p.return_pct })),
        },
        ...timed(returns.slice(1)),
      ]
    : returns
  const risk: ChartSeries[] = useObserved
    ? [
        {
          name: '水下回撤',
          color: 'var(--market-down)',
          data: rebase?.drawdowns ?? points.map((p) => ({ date: indexDate(p), value: p.drawdown_pct })),
        },
      ]
    : drawdowns.map((l, i) => (i ? l : { ...l, color: 'var(--market-down)' }))
  const positionRows = useMemo(
    () => positions.data?.rows.map((r) => ({ ...r, date: daily ? r.date : r.at })) ?? [],
    [positions.data, daily],
  )
  const quantityLine = points.some((p) => p.net_position != null)
    ? points.map((p) => ({ date: indexDate(p), value: p.net_position ?? null }))
    : positionRows.map((r) => ({ date: r.date, value: r.complete ? (r.weights[0]?.quantity ?? 0) : null }))
  const dates = [
    ...marketTimeline,
    ...bars.map(keyForBar),
    ...comparison.lines.flatMap((l) => l.data.map((p) => p.date)),
    ...curve.flatMap((l) => l.data.map((p) => p.date)),
    ...positionRows.map((r) => r.date),
    ...quantityLine.map((p) => p.date),
    ...(candles.data?.pages ?? [])
      .flatMap((p) => p.gaps ?? [])
      .map((d) => (daily ? reviewTime(d, zone).slice(0, 10) : d)),
  ]
  const timeKey = [...new Map(dates.map((d) => [toEpochSec(d), d])).values()]
    .sort((a, b) => toEpochSec(a) - toEpochSec(b))
    .join('|')
  const activeDays = activitySummary?.days ?? []

  const dayAnchors = new Map<string, string>()
  for (const p of points)
    if (p.session_date) {
      if (p.return_pct != null) dayAnchors.set(p.session_date, indexDate(p))
      else dayAnchors.delete(p.session_date)
    }
  // 活动汇总只在完整日的最后一次账户观测处显示，不把稍后的委托带到早盘。
  const dayEnd = day && dayAnchors.get(day)
  const eventDay =
    daily || (dayEnd && matches(dayEnd)) ? activeDays.find((d) => d.session_date === day) : undefined
  const accountDates = new Set(curve[0]?.data.flatMap((p) => (p.value == null ? [] : [toEpochSec(p.date)])))
  const markerKey = JSON.stringify(
    showActivity
      ? activeDays.flatMap((event) => {
          const date = daily ? event.session_date : dayAnchors.get(event.session_date)
          if (!event.account_marker || !date || !accountDates.has(toEpochSec(date))) return []
          return [
            { date, text: '', kind: event.account_marker === 'neutral' ? 'portfolio' : event.account_marker },
          ]
        })
      : [],
  )
  const { timeline, markers } = useChartInputs(timeKey, markerKey)
  const shared = {
    fillHeight: true,
    timezone: zone,
    showLegend: false,
    hideTimeScale: false,
    rightPriceScaleWidth: 84,
    syncLeftPriceScaleWidth: 58,
    syncTimeline: timeline,
    visibleTimeRange,
    onVisibleTimeRangeChange: changeRange,
    fitTrigger,
    hoveredDate,
    onHoverDate: locked ? undefined : onHoverDate,
    onDateSelect,
    resolution,
    showScaleControl: false,
  }
  const section = (title: ReactNode, chart: ReactNode, header: ReactNode, body: ReactNode) => (
    <div className="review-row grid min-h-0 min-w-0 xl:divide-x xl:divide-border">
      <div className="flex min-h-0 min-w-0 flex-col">
        <div className="cockpit-pane-header text-xs font-medium">{title}</div>
        {chart}
      </div>
      <div className="review-side flex min-h-0 min-w-0 flex-col border-t border-border xl:border-t-0">
        <div className="cockpit-pane-header text-xs font-semibold">{header}</div>
        <div className="min-h-0 flex-1 space-y-1 px-3 py-1 text-xs tabular-nums xl:overflow-y-auto">
          {body}
        </div>
      </div>
    </div>
  )
  const commonCurrency =
    capabilities.price_currency ??
    (paths.length === selected.length && paths.length && paths.every((p) => p.currency === paths[0].currency)
      ? paths[0].currency
      : null)
  const lineColors = new Map(selected.map((s, i) => [s, colors[i % colors.length]]))
  const marketLines = comparison.lines
    .filter((l) => !hidden.includes(l.symbol))
    .map((l) => ({
      id: l.symbol,
      name: l.symbol,
      sparse: true,
      color:
        lineColors.get(l.symbol)! +
        (highlight && selected.includes(highlight) && !hidden.includes(highlight) && highlight !== l.symbol
          ? '70'
          : ''),
      data: l.data.map(({ date, value }) => ({ date, value })),
      markers: showTrades
        ? l.data.flatMap((q) => (q.value == null ? [] : tradeMarkers(q.date, q.buy_count, q.sell_count)))
        : undefined,
    }))
  const previousDay = activeDays.filter((d) => day && d.session_date < day).at(-1)
  const nextDay = activeDays.find((d) => day && d.session_date > day)
  function jumpDay(d: string) {
    const target = dayAnchors.get(d)
    if (target) lockDate(target)
    else openDetails(d)
  }
  const valueAt = (line?: ChartSeries) =>
    line?.data.find((p) => matches(p.date))?.value ??
    (!hoveredDate && deployment ? line?.data.at(-1)?.value : undefined)
  const ret = valueAt(curve[0]),
    dd = valueAt(risk[0])
  const benchmark = valueAt(curve.slice(1).find((l) => l.id !== 'strategy-gross'))
  const currency = capabilities.currency ?? metrics?.currency
  const suffix = currency && (
    <span className="text-[11px] font-normal text-muted-foreground"> · {currency}</span>
  )
  const stamp = (at?: string | null) => (
    <span className="font-mono text-[11px] font-medium">
      {reviewTime(at, zone, !daily)}
      {at && !daily ? ' ' + zone : ''}
    </span>
  )
  const priorBar = active ? bars[bars.indexOf(active) - 1] : undefined
  const move = priorBar && active && priorBar.close > 0 ? (active.close / priorBar.close - 1) * 100 : null
  const displayLine = (label: string, v: ReactNode) => (
    <div className="flex min-h-6 items-center justify-between gap-2">
      <span className="text-muted-foreground">{label}</span>
      <span className="font-mono font-medium">{v}</span>
    </div>
  )
  const periodPicker = !single ? (
    <Select
      value={interval}
      onValueChange={(value) => {
        if (value) {
          setInterval(value)
        }
      }}
    >
      <SelectTrigger size="sm" className="shrink-0 text-xs" aria-label="行情周期">
        <SelectValue />
      </SelectTrigger>
      <SelectContent alignItemWithTrigger={false}>
        {capabilities.intervals?.map((v) => (
          <SelectItem key={v} value={v}>
            {v}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  ) : (
    <div className="flex min-w-0 items-center overflow-x-auto">
      {[...new Set([...PERIODS, ...(capabilities.intervals ?? [])])].map((v) => (
        <ChartChoice
          key={v}
          selected={v === interval}
          disabled={!capabilities.intervals?.includes(v)}
          onClick={() => {
            setInterval(v)
          }}
        >
          {v}
        </ChartChoice>
      ))}
    </div>
  )
  const [search, setSearch] = useState('')
  function togglePick(s: string) {
    if (basisInfo && selected.length) setBase(comparison.base)
    setPicked(selected.includes(s) ? selected.filter((v) => v !== s) : [...selected, s])
    setHidden(hidden.filter((v) => v !== s))
  }
  const label =
    capabilities.price_adjustment === 'total_return'
      ? '总回报复权'
      : capabilities.price_adjustment === 'none'
        ? '原价'
        : capabilities.price_adjustment === 'split'
          ? '拆股复权'
          : capabilities.price_adjustment
  const layers = useReviewLayers(source, instrument, interval, bars, active, zone, !auto)
  const marketControls = (
    <>
      {!single && (
        <MarketMode
          compare={compare}
          disabled={closeOnly || !symbols.length}
          change={(toCompare) => {
            if (toCompare === compare) return
            if (toCompare) back()
            else enter(highlight ?? opened[0] ?? selected.find((s) => !hidden.includes(s)) ?? symbols[0])
          }}
        />
      )}
      {compare ? (
        <>
          <Popover>
            <PopoverTrigger
              render={<Button variant="ghost" size="sm" className="h-6 shrink-0 gap-1 px-1.5 text-xs" />}
            >
              标的 {selected.length}/{symbols.length} <ChevronDown className="size-3" />
            </PopoverTrigger>
            <PopoverContent align="start" className="w-72 text-xs" aria-label="选择走势标的">
              <Input
                className="h-8"
                aria-label="搜索标的"
                placeholder="搜索标的"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
              <div className="flex flex-wrap gap-1">
                {(['average', 'latest'] as const).map((v) => (
                  <ChartChoice
                    key={v}
                    selected={!picked && v === basis}
                    onClick={() => {
                      setPicked(null)
                      setHidden([])
                      setBasis(v)
                      setBase(undefined)
                    }}
                  >
                    {v === 'latest' ? '最新实仓' : '平均绝对权重'}
                  </ChartChoice>
                ))}
                <ChartChoice
                  selected={!picked && basis === 'turnover'}
                  disabled={!positions.data?.turnover?.length}
                  title={
                    positions.data?.turnover?.length ? '同币种已核对成交额' : '缺少可核对的同币种完整成交额'
                  }
                  onClick={() => {
                    setPicked(null)
                    setHidden([])
                    setBasis('turnover')
                    setBase(undefined)
                  }}
                >
                  成交额
                </ChartChoice>
              </div>
              <div className="max-h-56 overflow-y-auto">
                {symbols
                  .filter((s) => s.toLowerCase().includes(search.toLowerCase()))
                  .map((s) => (
                    <label
                      className="flex cursor-pointer items-center gap-2 rounded px-1 py-1.5 hover:bg-muted"
                      key={s}
                    >
                      <Checkbox checked={selected.includes(s)} onCheckedChange={() => togglePick(s)} />
                      {s}
                    </label>
                  ))}
              </div>
            </PopoverContent>
          </Popover>
          <div className="flex min-w-28 flex-1 items-center overflow-x-auto [scrollbar-width:none]">
            {selected.map((symbol) => {
              const l = comparison.lines.find((line) => line.symbol === symbol)
              return (
                <ChartChoice
                  key={symbol}
                  selected={!hidden.includes(symbol)}
                  onClick={() =>
                    setHidden(
                      hidden.includes(symbol) ? hidden.filter((s) => s !== symbol) : [...hidden, symbol],
                    )
                  }
                >
                  <i className="size-2 rounded-full" style={{ background: lineColors.get(symbol)! }} />
                  {symbol}
                  {!commonCurrency && l && ' · ' + l.currency}
                  {l?.own && ' 自 ' + reviewTime(l.base, zone) + ' 起归零'}
                </ChartChoice>
              )
            })}
          </div>
          {commonCurrency && <span className="text-muted-foreground">{commonCurrency}</span>}
          {comparison.lines.some((l) => l.own) && (
            <ChartChoice
              disabled={!comparison.shared || paths.length !== selected.length}
              onClick={() => setBase(comparison.shared)}
            >
              对齐共同起点
            </ChartChoice>
          )}
          <ChartChoice selected={showTrades} onClick={() => setShowTrades(!showTrades)}>
            买卖标记
          </ChartChoice>
          {periodPicker}
        </>
      ) : (
        <>
          {single ? (
            <span className="shrink-0">
              {instrument} · K 线 {capabilities.price_currency}
            </span>
          ) : (
            <CandlePicker
              symbols={symbols}
              opened={opened}
              active={instrument!}
              select={(s) => enter(s)}
              close={closeCandle}
            />
          )}
          {layers.control}
          {periodPicker}
          <div className="flex shrink-0">
            <ChartChoice
              aria-label="上一笔"
              title="上一笔"
              className={single ? undefined : 'size-6 p-0'}
              disabled={jumping || (!prior && !candles.hasNextPage)}
              onClick={() => void jumpTrade('previous')}
            >
              {single ? '上一笔' : <ChevronLeft className="size-4" />}
            </ChartChoice>
            <ChartChoice
              aria-label="下一笔"
              title="下一笔"
              className={single ? undefined : 'size-6 p-0'}
              disabled={jumping || (!next && !candles.hasPreviousPage)}
              onClick={() => void jumpTrade('next')}
            >
              {single ? '下一笔' : <ChevronRight className="size-4" />}
            </ChartChoice>
            <ChartChoice selected={showMarkers} onClick={toggleMarkers}>
              交易标记
            </ChartChoice>
            <ChartChoice selected={showDecisions} onClick={() => setShowDecisions(!showDecisions)}>
              决策点
            </ChartChoice>
          </div>
        </>
      )}
    </>
  )
  const snapshot = compare ? (
    <>
      <div className="text-[11px] text-muted-foreground">
        {picked
          ? '手选'
          : basis === 'turnover'
            ? '成交额'
            : symbols.length <= 5
              ? '全部交易标的'
              : basis === 'latest'
                ? '最新实仓'
                : deployment
                  ? '观测平均绝对权重'
                  : '日终平均绝对权重'}{' '}
        · 截至 {reviewTime(positions.data?.latest_at, zone)} · {label} ·{' '}
        {comparison.base
          ? reviewTime(comparison.base, zone) + ' 归零'
          : basisQuery.isFetching
            ? '核对基点…'
            : '无共同基点'}
      </div>
      <div className="review-table">
        <span>标的</span>
        <span>区间涨跌</span>
        <span>当时价格</span>
      </div>
      {comparison.lines.map((l) => {
        const p = l.data.find((v) => matches(v.date))
        return (
          <button key={l.symbol} className="review-table hover:bg-muted" onClick={() => enter(l.symbol)}>
            <span>
              {l.symbol} · {l.currency}
            </span>
            <span className={marketChangeClass(p?.value)}>{l.reason ?? formatPercent(p?.value)}</span>
            <span>{formatNumber(p?.close)}</span>
            {showTrades &&
              p &&
              tradeMarkers(p.date, p.buy_count, p.sell_count).map((m) => (
                <span key={m.date} className="col-span-3 text-left font-medium">
                  {p.buy_count ? (
                    <span className="mr-2 text-blue-600 dark:text-blue-400">买入 {p.buy_count} 笔</span>
                  ) : null}
                  {p.sell_count ? (
                    <span className="text-amber-700 dark:text-amber-400">卖出 {p.sell_count} 笔</span>
                  ) : null}
                </span>
              ))}
          </button>
        )
      })}
      {new Set(paths.map((p) => p.currency)).size > 1 && <div>各自计价币涨跌，不含汇兑</div>}
      {basisQuery.error && <QueryError error={basisQuery.error} label="共同基点核验失败" />}
      {selected.map((symbol, i) =>
        errors[i] ? (
          <QueryError key={symbol} error={errors[i]} label={symbol + ' · ' + errors[i]?.message} />
        ) : basisInfo?.comparison_errors?.[symbol] ? (
          <div key={symbol}>
            {symbol} · {basisInfo.comparison_errors[symbol]}
            <ChartChoice disabled={basisQuery.isFetching} onClick={() => void basisQuery.refetch()}>
              重新核验
            </ChartChoice>
          </div>
        ) : null,
      )}
      {showTrades &&
        paths.map(
          (p) =>
            p.trade_reason && (
              <div key={p.symbol} role="status">
                {p.symbol} · {p.trade_reason}
              </div>
            ),
        )}
      {eventDay && (
        <ChartChoice onClick={() => openDetails(day)}>
          成交 {eventDay.fill_count ?? '—'} · 决策 {eventDay.decision_count ?? '—'} · 当日流水
        </ChartChoice>
      )}
      {activityError && <QueryError error={activityError} />}
    </>
  ) : (
    <>
      {candles.error && (
        <div role="alert">
          {instrument} ·{' '}
          {candles.isFetchNextPageError
            ? '较早时段'
            : candles.isFetchPreviousPageError
              ? '较晚时段'
              : '首批行情'}{' '}
          · {candles.error.message}
          <ChartChoice
            onClick={() =>
              void (candles.isFetchNextPageError
                ? candles.fetchNextPage()
                : candles.isFetchPreviousPageError
                  ? candles.fetchPreviousPage()
                  : candles.refetch())
            }
          >
            重试
          </ChartChoice>
        </div>
      )}
      {active && (
        <>
          <div className="flex items-center gap-4 font-mono text-sm font-semibold">
            <span>{formatNumber(active.close)}</span>
            <span className={marketChangeClass(move)}>{formatPercent(move)}</span>
          </div>
          <div className="grid grid-cols-4 gap-1 font-mono">
            {['开', '高', '低', '量'].map((k, i) => (
              <span key={k}>
                <small className="block text-muted-foreground">{k}</small>
                {i === 3
                  ? new Intl.NumberFormat('zh-CN', { notation: 'compact', maximumFractionDigits: 2 }).format(
                      active.volume,
                    )
                  : formatNumber([active.open, active.high, active.low][i])}
              </span>
            ))}
          </div>
        </>
      )}
      {layers.details}
      {waitingForBar && !candles.error && (
        <div className="text-muted-foreground">{onDemand ? '该时段尚未读取' : '该时段待加载'}</div>
      )}
      {!waitingForBar && (!candles.error || bars.length > 0) && (
        <ActivitySnapshot
          data={activity}
          day={active?.open_at ?? null}
          error={null}
          loading={candles.isFetching && !bars.length}
          locked={locked}
          open={openDetails}
          symbols={symbols}
        />
      )}
      {active && (
        <details>
          <summary>时间与技术口径</summary>
          {active.open_at} 至 {active.close_at} · 成交量 {quantity(active.volume)} · {label} ·{' '}
          {active.input_version
            ? [active.release_id, active.input_version].join(' · ')
            : capabilities.feed_id
              ? capabilities.feed_id + '@' + capabilities.feed_revision
              : capabilities.source_id}
        </details>
      )}
      {onDemand && <div className="text-muted-foreground">拖动到边界按需继续读取</div>}
      {candles.data?.pages.some((p) => p.incomplete_buckets > 0) && <div>行情缺口保留为空白</div>}
    </>
  )
  const holding =
    positionRows.find((r) => matches(r.date)) ??
    (!hoveredDate && deployment ? positionRows.at(-1) : undefined)
  const prevPosition = quantityLine[quantityLine.findIndex((p) => matches(p.date)) - 1]?.value
  const qty = quantityLine.find((p) => matches(p.date))?.value
  const mv = selectedEquity?.market_value ?? holding?.weights[0]?.market_value
  const positionAt = daily ? holding?.date : (holding?.at ?? (qty != null ? selectedEquity?.at : null))
  const fallback = !source || (!deployment && !capabilities.calendar)
  const layout = useReviewLayout(
    [
      identity ?? capabilities.source_id,
      instrument ?? selected.slice(0, 5).join(' / '),
      '截至 ' + reviewTime(capabilities.through ?? points.at(-1)?.at ?? selectedDate, zone) + ' ' + zone,
      locked ? '锁定 ' + reviewTime(hoveredDate, zone) : '',
      capabilities.reason,
      accountError?.message,
      positions.error?.message,
      equity.error?.message,
      candles.error?.message,
    ]
      .filter(Boolean)
      .join(' · '),
    detailsOpen,
    capabilities.account_only,
  )
  const rendered = compare ? marketLines.some((l) => l.data.length) : bars.length > 0
  const busy = compare
    ? pending ||
      basisQuery.isFetching ||
      (positions.isFetching && picked === null && symbols.length > 5 && !selected.length)
    : enabled && (candles.isFetching || auto)
  const message = compare
    ? `已读取 ${paths.length}/${selected.length} 条走势`
    : `已读取 ${bars.length} 根 K 线${onDemand ? '，拖动到边界按需继续读取' : ''}`
  return (
    <div
      className={layout.full ? 'review-focus fixed inset-0 z-40 flex flex-col bg-background' : ''}
      style={layout.style}
    >
      {layout.header}
      <div
        className={
          'cockpit-matrix relative divide-y divide-border border border-border ' +
          (layout.collapsed ? 'review-wide' : '')
        }
        data-testid="cockpit-matrix"
        data-cockpit={single ? 'single-asset' : 'portfolio'}
      >
        {!capabilities.account_only &&
          section(
            <>
              {source && capabilities.available ? marketControls : '市场'}
              {layout.buttons}
            </>,
            <div
              className={
                'relative flex min-w-0 flex-1 flex-col xl:min-h-0 ' +
                (compare ? 'min-h-[320px]' : 'min-h-[190px]')
              }
              data-market-chart=""
            >
              {loading || (!rendered && busy) ? (
                <Skeleton aria-label="正在读取行情" className="absolute inset-0 rounded-none bg-muted/30" />
              ) : !source || !capabilities.available ? (
                <EmptyState>
                  {source ? (capabilities.reason ?? '行情不可用') : '当前权限未开放行情复盘'}
                </EmptyState>
              ) : compare ? (
                rendered ? (
                  <TradingChart
                    {...shared}
                    series={marketLines}
                    onSeriesSelect={(s, d) => {
                      // 走势点代表收盘时刻。读取覆盖该时刻的页面，保留原时刻，避免跳到下一根开盘。
                      enter(s)
                      setQuoteAt(d)
                      lockDate(d)
                    }}
                    percentage
                    showVisibleEndLabel
                  />
                ) : (
                  <EmptyState>
                    {errors.some(Boolean) || basisQuery.error ? '行情读取失败' : '请选择可用的交易标的'}
                  </EmptyState>
                )
              ) : bars.length ? (
                <CandleChart
                  layers={layers.visible}
                  bars={bars}
                  markers={markerPoints}
                  daily={daily}
                  timeline={timeline}
                  visibleTimeRange={visibleTimeRange}
                  onVisibleTimeRangeChange={changeRange}
                  hoveredDate={hoveredDate}
                  onHoverDate={locked ? undefined : onHoverDate}
                  onDateSelect={onDateSelect}
                  fitTrigger={fitTrigger}
                  timezone={zone}
                  scaleMode={scaleMode}
                />
              ) : (
                <EmptyState>{candles.error ? '行情读取失败' : '该窗口没有完整 K 线'}</EmptyState>
              )}
              {rendered && (busy || (!compare && onDemand)) && (
                <MarketProgress message={message} busy={busy} />
              )}
            </div>,
            <>
              <span>
                {compare
                  ? '市场对比'
                  : (locked ? '锁定 K 线' : 'K 线快照') +
                    (!single && capabilities.price_currency ? ' · ' + capabilities.price_currency : '')}
              </span>
              {stamp(selectedDate)}
              {source && <ChartChoice onClick={() => openDetails(null)}>流水</ChartChoice>}
            </>,
            <>
              {capabilities.reason && <div>{capabilities.reason}</div>}
              {source && snapshot}
            </>,
          )}
        {section(
          <>
            <span>账户收益</span>
            {capabilities.account_only && (
              <>
                <ChartChoice onClick={() => openDetails(null)}>流水</ChartChoice>
                {layout.buttons}
              </>
            )}
            <div className="flex min-w-0 flex-1 items-center overflow-x-auto">
              {controls}
              {source && (
                <>
                  <ChartChoice
                    selected={showActivity}
                    onClick={() => setShowActivity(!showActivity)}
                    title="蓝色上箭头仅买，琥珀色下箭头仅卖，圆点表示双向成交或仅有决策、委托"
                  >
                    交易活动
                  </ChartChoice>
                  <ChartChoice disabled={!previousDay} onClick={() => jumpDay(previousDay!.session_date)}>
                    上一活动日
                  </ChartChoice>
                  <ChartChoice disabled={!nextDay} onClick={() => jumpDay(nextDay!.session_date)}>
                    下一活动日
                  </ChartChoice>
                </>
              )}
              <ChartChoice selected={showDrawdown} onClick={() => setShowDrawdown(!showDrawdown)}>
                回撤
              </ChartChoice>
              {source && (
                <>
                  <ChartChoice selected={equityResolution === 'day'} onClick={() => setRequested('day')}>
                    日终
                  </ChartChoice>
                  <ChartChoice
                    selected={equityResolution === 'intraday'}
                    disabled={!capabilities.has_intraday_equity}
                    onClick={() => setRequested('intraday')}
                  >
                    日内
                  </ChartChoice>
                  {!capabilities.has_intraday_equity && (
                    <Popover>
                      <PopoverTrigger aria-label="日内权益说明" render={<ChartChoice />}>
                        ?
                      </PopoverTrigger>
                      <PopoverContent className="w-56 text-xs">
                        {capabilities.intraday_equity_reason ?? '没有已核验的日内路径'}
                      </PopoverContent>
                    </Popover>
                  )}
                </>
              )}
            </div>
          </>,
          <div
            className="review-account grid min-h-0 flex-1"
            style={{ gridTemplateRows: showDrawdown ? 'minmax(0, 62fr) minmax(0, 38fr)' : '1fr' }}
          >
            {accountError ? (
              <QueryError error={accountError} />
            ) : accountLoading ? (
              <EmptyState>读取账户…</EmptyState>
            ) : (
              <TradingChart
                {...shared}
                hideTimeScale={showDrawdown}
                series={curve}
                markers={markers}
                percentage={percentage}
                showVisibleEndLabel
              />
            )}
            {showDrawdown && (
              <TradingChart {...shared} series={risk} underwaterFill percentage showVisibleEndLabel />
            )}
          </div>,
          <>
            <span>账户与回撤{suffix}</span>
            {stamp(!daily && selectedEquity ? selectedEquity.at : selectedDate)}
          </>,
          <>
            {equity.error && <QueryError error={equity.error} />}
            <div className="grid grid-cols-2 gap-x-3 gap-y-1">
              {[
                percentage ? '累计收益' : returnLabel,
                '当前回撤',
                equityResolution === 'day' ? '当日损益' : '当期损益',
                '账户权益',
              ].map((k, i) => {
                const v = [ret, dd, selectedEquity?.pnl, selectedEquity?.equity][i]
                return (
                  <div key={k}>
                    <span className="text-muted-foreground">{k}</span>
                    <div
                      className={
                        'font-mono font-semibold ' + (i < 2 ? 'text-sm ' + marketChangeClass(v) : '')
                      }
                    >
                      {i === 1 || (i === 0 && percentage) ? formatPercent(v) : formatNumber(v)}
                    </div>
                  </div>
                )
              })}
            </div>
            {benchmark != null && ret != null && displayLine('相对基准超额', formatPercent(ret - benchmark))}
            {displayLine('全期间净盈亏', formatNumber(metrics?.total_net_pnl))}
            {displayLine('全期间成交额', formatNumber(metrics?.total_turnover))}
            {displayLine('全期间交易成本', formatNumber(metrics?.total_transaction_cost))}
            {intraday.data?.max_drawdown_pct != null &&
              displayLine('盘中最大回撤', formatPercent(intraday.data.max_drawdown_pct))}
            {intraday.error && <QueryError error={intraday.error} />}
            <details>
              <summary>扣费前对照与费用拆分</summary>
              {displayLine(
                '扣费前收益',
                formatPercent(valueAt(curve.find((l) => l.id === 'strategy-gross'))),
              )}
              {costDetails}
            </details>
          </>,
        )}
        {section(
          <>
            <span>{single ? '实际净数量' : '实际仓位'}</span>
            <div
              className="flex min-w-0 items-center overflow-x-auto"
              ref={fallback ? toolbarRef : setToolbar}
            />
            {single ? (
              <ChartChoice selected={showPosition} onClick={() => setShowPosition(!showPosition)}>
                净数量
              </ChartChoice>
            ) : (
              positions.data && (
                <>
                  <ChartChoice
                    disabled={positions.data.blocked}
                    selected={!positions.data.grouped}
                    onClick={() => setMode('full')}
                  >
                    完整
                  </ChartChoice>
                  <ChartChoice selected={positions.data.grouped} onClick={() => setMode('summary')}>
                    汇总
                  </ChartChoice>
                </>
              )
            )}
          </>,
          fallback ? (
            (legacyAllocation?.render?.(sync) ?? (
              <EmptyState>{legacyAllocation?.emptyMessage ?? '暂无实仓记录'}</EmptyState>
            ))
          ) : positions.error ? (
            <QueryError error={positions.error} />
          ) : single ? (
            <TradingChart
              {...shared}
              series={
                showPosition
                  ? [
                      {
                        name: '实际净数量',
                        steps: true,
                        precision: quantityLine.every((p) => p.value == null || Number.isInteger(p.value))
                          ? 0
                          : 8,
                        color: '#b45309',
                        data: quantityLine,
                      },
                    ]
                  : []
              }
            />
          ) : positionRows.length ? (
            <AllocationChart
              {...shared}
              embedded
              chartOnly
              highlight={highlight}
              toolbarHost={toolbar}
              snapshots={positionRows}
              scope="account"
              onPointSelect={onDateSelect}
            />
          ) : (
            <EmptyState>{positions.isPending ? '读取持仓…' : '暂无实仓快照'}</EmptyState>
          ),
          <>
            <span>实际持仓{suffix}</span>
            {stamp(positionAt)}
          </>,
          fallback ? (
            <div ref={sidebarRef} />
          ) : (
            <>
              {single && (
                <>
                  {displayLine('标的', instrument ?? capabilities.instrument_id)}
                  {displayLine(
                    '实际净数量',
                    <>
                      {prevPosition != null &&
                        qty != null &&
                        qty !== prevPosition &&
                        quantity(prevPosition) + ' → '}
                      {quantity(qty)}
                    </>,
                  )}
                  {displayLine('持仓市值', formatNumber(mv))}
                  {displayLine(
                    '仓位占比',
                    formatPercent(
                      mv != null && selectedEquity?.equity ? (mv / selectedEquity.equity) * 100 : null,
                    ),
                  )}
                </>
              )}
              {source && positions.data && (
                <ReviewHoldings
                  source={source}
                  data={positions.data}
                  row={holding}
                  date={holding?.at ?? asOf}
                  zone={zone}
                  single={single}
                  hasPosition={qty != null}
                  onFocus={setHighlight}
                  highlight={highlight}
                  enter={enter}
                />
              )}
            </>
          ),
        )}
        {layout.separators}
      </div>
    </div>
  )
}
