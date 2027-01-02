import { msg, useLocale, useMessages } from '@/lib/i18n'
import { numberFormat } from '@/lib/format'
/** 回测和部署共用市场、账户和实仓。只在首图切换对比或单标的 K 线。 */
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useInfiniteQuery, useQueries, useQuery } from '@tanstack/react-query'
import { Skeleton } from './ui/skeleton'
import { MarketProgress } from './market-progress'
import { Plus, X, ChevronDown, ChevronLeft, ChevronRight } from 'lucide-react'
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
import { activityMarkers, tradeMarkers, type AccountFill, type ActivityResponse } from '@/lib/activity'
import { toEpochSec, type ChartWindow, type TimeResolution, sliceAndRebaseSeries } from '@/lib/chart-window'
import { compactBands, positionBandRows } from '@/lib/allocation'
import { REVIEW_AXIS_WIDTH, type ChartTimeRange } from '@/lib/chart-sync'
import {
  clockAxis,
  serverClockSeries,
  type CandleRequest,
  type MarketReviewSource,
  type ReviewCapabilities,
} from '@/lib/market-review'
import { annualBasis, formatNumber, formatPercent } from '@/lib/format'
import type { MetricSummary } from '@/lib/schemas'
import type { ChartScaleMode } from '@/components/time-range-bar'
import type { AllocationPaneConfig, ChartSyncContext } from './strategy-performance'
import { comparePrices, quantity, reviewTime, shortSymbol } from '@/lib/review-comparison'
import { marketChangeClass } from '@/lib/market-colors'
import { useReviewLayers } from './review-layers'
import { useReviewLayout } from './review-layout'
import { ReviewHoldings } from './review-holdings'
import { LazyAllocationChart as AllocationChart } from './result-section'

/** 只取定位时已经存在的最后一条观测，首条记录之前保持空白。 */
function asOfPoint<T>(rows: T[], time: string, at: (row: T) => string): T | undefined {
  const target = toEpochSec(time)
  let lo = 0,
    hi = rows.length
  while (lo < hi) {
    const mid = (lo + hi) >>> 1
    if (toEpochSec(at(rows[mid])) <= target) lo = mid + 1
    else hi = mid
  }
  return rows[lo - 1]
}

/** 图层只在时间序列或事件内容变化时重连，悬停不会触发画布重绘。 */
function useTimeline(timeKey: string) {
  return useMemo(() => {
    if (!timeKey) return []
    const dates = new Map(timeKey.split('|').map((date) => [toEpochSec(date), date]))
    return [...dates.entries()].sort(([a], [b]) => a - b).map(([, date]) => date)
  }, [timeKey])
}

function useAccountMarkers(key: string) {
  return useMemo(() => JSON.parse(key) as AccountFill[], [key])
}

/** 同一复盘最多两批走势并行，保留选择顺序，切换时丢弃已取消的排队请求。 */
function priceQueue(limit: number) {
  const waiting: Array<() => void> = []
  let running = 0
  return async function load<T>(signal: AbortSignal, read: () => Promise<T>) {
    if (running >= limit) await new Promise<void>((resolve) => waiting.push(resolve))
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
  has_daily_equity: false,
  has_daily_positions: false,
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
  useLocale()
  const drag = useRef<number | null>(null)
  const moved = useRef(false)
  return (
    <Tabs
      value={compare ? 'compare' : 'candle'}
      onValueChange={(v) => change(v === 'compare')}
      className="shrink-0"
    >
      <TabsList
        aria-label={msg('review.marketView')}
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
        <TabsTrigger value="compare">{msg('review.trends')}</TabsTrigger>
        <TabsTrigger value="candle" disabled={disabled}>
          {msg('terms.candlestick')}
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
  useLocale()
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
              <ChartChoice
                aria-label={msg('review.close') + s + msg('review.candles2')}
                className="size-5 p-0"
                onClick={() => close(s)}
              >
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
          {msg('review.addCandles')}
        </PopoverTrigger>
        <PopoverContent align="start" className="w-64 p-0" aria-label={msg('review.addOrSwitchCandles')}>
          <Command>
            <CommandInput placeholder={msg('review.searchTradedInstruments')} />
            <CommandList>
              <CommandEmpty>{msg('review.noMatchingInstruments')}</CommandEmpty>
              {[opened, symbols.filter((s) => !opened.includes(s))].map(
                (group, i) =>
                  group.length > 0 && (
                    <CommandGroup key={i} heading={i ? msg('review.available2') : msg('review.open')}>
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
  source: rawSource,
  capabilities: rawCapabilities = empty,
  returns,
  drawdowns,
  metrics,
  window,
  visibleTimeRange,
  onVisibleTimeRangeChange,
  hoveredDate,
  lockedDate,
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
  lockedDate: string | null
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
  const msg = useMessages()
  const serverClock = rawCapabilities.time_basis === 'server_clock'
  const source = useMemo(
    () => (serverClock && rawSource ? serverClockSeries(rawSource) : rawSource),
    [rawSource, serverClock],
  )
  const capabilities = serverClock
    ? {
        ...rawCapabilities,
        start: rawCapabilities.start && clockAxis(rawCapabilities.start),
        end: rawCapabilities.end && clockAxis(rawCapabilities.end),
      }
    : rawCapabilities
  const symbols = capabilities.symbols ?? []
  const single = capabilities.scope === 'single'
  const zone = capabilities.timezone ?? 'UTC'
  const clockLabel = serverClock ? msg('review.serverClock') : zone
  const accountOnly =
    capabilities.account_only || (deployment && !capabilities.available && !!capabilities.reason)
  const intervals = accountOnly
    ? capabilities.has_intraday_equity
      ? PERIODS
      : ['1d']
    : (capabilities.intervals ?? [])
  const [period, setPeriod] = useState('')
  const interval = intervals.includes(period)
    ? period
    : accountOnly
      ? '1d'
      : (capabilities.default_interval ?? '1d')
  const dailyReference = interval === '1d' ? capabilities.daily_reference : null
  const [focus, setFocus] = useState<string | null>(null)
  const closeOnly =
    capabilities.available &&
    !serverClock &&
    !capabilities.feed_id &&
    !capabilities.input_versions?.length &&
    capabilities.native_interval === '1d'
  const instrument = closeOnly ? null : single ? capabilities.instrument_id : focus
  const compare = !instrument
  const locked = !!lockedDate && hoveredDate === lockedDate
  const [highlight, setHighlight] = useState<string | null>(null)
  const [basis, setBasis] = useState(deployment ? 'latest' : 'average')
  const [picked, setPicked] = useState<string[] | null>(null)
  const [hidden, setHidden] = useState<string[]>([])
  const [anchor, setAnchor] = useState<{ scope: string; value?: string | null }>()
  const [mode, setMode] = useState('auto')
  const [toolbar, setToolbar] = useState<HTMLDivElement | null>(null)
  const [requested, setRequested] = useState<'day' | 'intraday'>()
  const equityResolution = deployment
    ? interval !== '1d' && capabilities.has_intraday_equity
      ? 'intraday'
      : 'day'
    : (requested ?? (capabilities.has_intraday_equity ? 'intraday' : 'day'))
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
  // 日线按所属交易日对齐；盘中保留原始观测时刻，不能把收盘持仓带到早盘。
  const daily = deployment
    ? interval === '1d'
    : capabilities.native_interval
      ? capabilities.native_interval === '1d'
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
    interval: deployment ? interval : undefined,
    start: start?.slice(0, 10),
    end: end ? new Date(Date.parse(end) - 1).toISOString().slice(0, 10) : undefined,
  }
  const basePositions = useQuery({
    queryKey: ['review-positions', source?.key, positionFilter],
    queryFn: ({ signal }) => source!.positions(positionFilter, signal),
    enabled: !!source && (deployment || !!capabilities.calendar || !!capabilities.has_daily_positions),
    staleTime: Infinity,
  })
  // 图上已有的色带只需高亮。只有从汇总带中单独抽出证券时才请求新的投影。
  const compact = useMemo(
    () => (basePositions.data?.grouped ? compactBands(basePositions.data.rows) : null),
    [basePositions.data],
  )
  const slots = mode === 'summary' ? null : compact
  const expand = useMemo(() => {
    if (slots || !highlight || !basePositions.data?.grouped) return undefined
    const drawn = basePositions.data.rows.some((row) => row.weights.some((w) => w.symbol === highlight))
    return drawn ? undefined : highlight
  }, [highlight, basePositions.data, slots])
  const focusedPositions = useQuery({
    queryKey: ['review-positions', source?.key, positionFilter, expand],
    queryFn: ({ signal }) => source!.positions({ ...positionFilter, focus: expand }, signal),
    enabled: !!source && !!expand,
    placeholderData: basePositions.data,
    staleTime: Infinity,
  })
  const positions = expand ? focusedPositions : basePositions
  const defaults =
    symbols.length <= 5 && basis !== 'turnover'
      ? symbols
      : basis === 'turnover'
        ? (positions.data?.turnover ?? [])
        : ((basis === 'latest'
            ? positions.data?.latest
            : positions.data?.average.map((r) => r.symbol)
          )?.filter((s) => symbols.includes(s)) ?? [])
  // 部署可能持有策略未订阅的资产。将有行情的标的单独标明，避免误认为持仓走势。
  const recorded =
    deployment &&
    capabilities.available &&
    positions.data &&
    !picked &&
    basis === 'latest' &&
    !defaults.length &&
    symbols.length > 0
  const selected = picked ?? (recorded ? symbols.slice(0, 5) : defaults)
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
      if (result.revision !== capabilities.revision)
        throw new Error(msg('review.quoteRevisionChangedRefreshThePage'))
      return result
    },
  })
  const basisInfo = basisQuery.data
  const base = fixed === undefined ? (basisInfo?.common_observation ?? null) : fixed
  const concurrency = source?.priceBatch ? 1 : 2
  const queue = useMemo(() => priceQueue(concurrency), [concurrency])
  // 首条返回后才读后续批次，避免大批量扫描拖慢首图。
  const groups: string[][] = []
  if (canCompare && basisInfo && !basisInfo.daily_paths) {
    for (const symbol of selected) {
      if (basisInfo.comparison_errors?.[symbol]) continue
      if (!source?.priceBatch || groups.length < 2 || groups.at(-1)!.length === 4) groups.push([])
      groups.at(-1)!.push(symbol)
    }
  }
  const {
    paths: loadedPaths,
    errors,
    pending,
  } = useQueries({
    queries: groups.map((group) => ({
      // 基点只在首次加载时校验。切换归零位置沿用已取回的原价与交易。
      queryKey: ['review-prices', basisScope, group],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        queue(signal, async () => {
          const params = { interval, start, end, trades: true, base: base ?? undefined }
          const batch: import('@/lib/market-review').PriceBatch =
            group.length === 1
              ? {
                  paths: { [group[0]]: await source!.prices({ ...params, instrument_id: group[0] }, signal) },
                  errors: {},
                }
              : await source!.priceBatch!({ ...params, instruments: JSON.stringify(group) }, signal)
          signal.throwIfAborted()
          return group.map((symbol) => {
            if (Object.hasOwn(batch.errors, symbol)) return { symbol, error: new Error(batch.errors[symbol]) }
            const data = batch.paths[symbol]
            if (data?.symbol !== symbol)
              return { symbol, error: new Error(msg('review.unexpectedInstrumentInQuoteResponse')) }
            if (base) {
              const at = toEpochSec(base)
              const price = data.prices.find((q) => toEpochSec(daily ? q.date : q.at) === at)?.close ?? null
              if (price !== data.base_close)
                return { symbol, error: new Error(msg('review.sharedBaselineIsInconsistentWithQuotes')) }
            }
            return { symbol, data }
          })
        }),
      retry: false,
      staleTime: Infinity,
    })),
    combine: (results) => {
      const failures = new Map<string, { error: Error; recheck?: () => unknown; busy?: boolean }>()
      results.forEach((q, i) => {
        if (q.error) {
          for (const symbol of groups[i]) failures.set(symbol, { error: q.error })
          return
        }
        // 单只错误随成功响应返回。重新核对同一批时继续显示已验证的其他走势。
        for (const item of q.data ?? []) {
          if (!item.error) continue
          failures.set(item.symbol, { error: item.error, recheck: q.refetch, busy: q.isFetching })
        }
      })
      return {
        paths: results.flatMap((q) =>
          q.error ? [] : (q.data?.flatMap((item) => (item.data ? [item.data] : [])) ?? []),
        ),
        pending: results.some((q) => q.isFetching),
        errors: selected.map((symbol) => failures.get(symbol)),
      }
    },
  })
  const paths = basisInfo?.daily_paths ?? loadedPaths
  const tradeNotes = [...new Set(paths.flatMap((p) => (p.trade_note ? [p.trade_note] : [])))]
  const tradeIssues = new Map<string, string[]>()
  for (const { trade_reason, symbol } of paths) {
    if (!trade_reason) continue
    if (!tradeIssues.has(trade_reason)) tradeIssues.set(trade_reason, [])
    tradeIssues.get(trade_reason)!.push(symbol)
  }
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
  const [accountAnchor, setAccountAnchor] = useState<{ scope: string; at: string }>()
  const anchorAt = accountAnchor?.scope === basisScope ? accountAnchor.at : undefined
  const windowAt = quoteAt ?? jumpAt ?? anchorAt
  function enter(symbol: string, date?: string) {
    if (closeOnly || !symbols.includes(symbol)) return
    if (compare) saved.current = { range: visibleTimeRange, date: lockedDate, period, highlight }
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
      if (!deployment) setPeriod(saved.current.period)
      setHighlight(saved.current.highlight)
      onVisibleTimeRangeChange(saved.current.range)
      lockDate(saved.current.date)
      onHoverDate(null)
    }
  }
  function changePeriod(value: string | null) {
    if (!value || value === interval) return
    setPeriod(value)
    setQuoteAt(undefined)
    setJumpAt(undefined)
    lockDate(null)
    onHoverDate(null)
    onVisibleTimeRangeChange(null)
    if (deployment && saved.current) saved.current = { ...saved.current, range: null, date: null }
  }
  const handled = useRef<typeof focusRequest>(null)
  useEffect(() => {
    if (!focusRequest || handled.current === focusRequest || !symbols.length) return
    handled.current = focusRequest
    enter(
      shortSymbol(focusRequest.symbol, symbols),
      serverClock ? clockAxis(focusRequest.date) : focusRequest.date,
    )
  })
  const pageKey = JSON.stringify([basisScope, instrument, windowAt])
  // 只有同频图共享逻辑刻度。分钟行情分页、缩放与跳转只移动自己的视口。
  const separate = !compare && !daily && equityResolution === 'day' && !capabilities.has_intraday_equity
  const [viewport, setViewport] = useState<{ key: string; range: ChartTimeRange }>()
  const viewportKey = JSON.stringify([pageKey, fitTrigger])
  const marketRange = separate ? (viewport?.key === viewportKey ? viewport.range : null) : visibleTimeRange
  function setMarketRange(range: ChartTimeRange | null) {
    if (separate) setViewport(range ? { key: viewportKey, range } : undefined)
    else onVisibleTimeRangeChange(range)
  }
  const jumpKey = JSON.stringify([pageKey, windowAt])
  const currentJump = useRef(jumpKey)
  useEffect(() => {
    currentJump.current = jumpKey
  }, [jumpKey])
  const priceEnd = dailyReference ? capabilities.through : capabilities.end
  const pageEnd =
    end && priceEnd && Date.parse(end) > Date.parse(priceEnd) ? priceEnd : (end ?? priceEnd ?? undefined)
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
        throw new Error(msg('review.quoteRevisionOrIntervalChangedRefreshThe'))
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
  // MT5 以服务器开柱钟面标识原生柱，午夜收柱仍属于前一交易日。
  const keyForBar = useCallback(
    (bar: (typeof bars)[number]) => (daily ? bar.session_date : serverClock ? bar.open_at : bar.close_at),
    [daily, serverClock],
  )
  const candidate = hoveredDate ? asOfPoint(bars, hoveredDate, keyForBar) : bars.at(-1)
  const active =
    candidate &&
    (!hoveredDate ||
      toEpochSec(keyForBar(candidate)) === toEpochSec(hoveredDate) ||
      (separate && toEpochSec(hoveredDate) < toEpochSec(candidate.close_at)))
      ? candidate
      : undefined
  const waitingForBar =
    !active &&
    hoveredDate &&
    (!bars.length
      ? candles.isFetching
      : (candles.hasNextPage && toEpochSec(hoveredDate) < toEpochSec(keyForBar(bars[0]))) ||
        (candles.hasPreviousPage && toEpochSec(hoveredDate) > toEpochSec(keyForBar(bars.at(-1)!))))
  const equityInterval = deployment && equityResolution === 'intraday' ? interval : undefined
  const equity = useQuery({
    queryKey: ['review-equity', source?.key, equityResolution, start, end, equityInterval],
    queryFn: ({ signal }) =>
      source!.equity({ resolution: equityResolution, interval: equityInterval, start, end }, signal),
    enabled:
      !!source && !loading && (deployment || !!capabilities.calendar || !!capabilities.has_daily_equity),
    staleTime: Infinity,
  })
  const intraday = useQuery({
    queryKey: ['review-equity', source?.key, 'intraday', start, end, undefined],
    queryFn: ({ signal }) => source!.equity({ resolution: 'intraday', start, end }, signal),
    enabled: !!source && !deployment && capabilities.has_intraday_equity,
    staleTime: Infinity,
  })
  const points = equity.data?.points ?? []
  const intradayDrawdown = deployment
    ? equityResolution === 'intraday'
      ? equity.data?.max_drawdown_pct
      : null
    : intraday.data?.max_drawdown_pct
  const indexDate = (p: { at: string; session_date?: string | null }) =>
    daily ? (p.session_date ?? p.at.slice(0, 10)) : p.at
  const latestPoint = points.at(-1)
  const selectedDate =
    hoveredDate ??
    (compare ? comparison.lines[0]?.data.at(-1)?.date : active && keyForBar(active)) ??
    (latestPoint && indexDate(latestPoint)) ??
    returns[0]?.data.at(-1)?.date
  // 盘中定位只能回看当时已经形成的日账。反向定位保留实际观察时刻。
  const session = active?.session_date ?? selectedDate?.slice(0, 10)
  const accountAt = separate && hoveredDate ? asOfPoint(points, hoveredDate, (p) => p.at)?.at : selectedDate
  const matches = (value: string) =>
    !!accountAt &&
    (serverClock && !separate ? value.slice(0, 10) === session : toEpochSec(value) === toEpochSec(accountAt))
  const latestAccount = (deployment || serverClock || separate) && !hoveredDate
  const selectedEquity = latestAccount ? latestPoint : points.find((p) => matches(indexDate(p)))
  const asOf = daily ? (active?.close_at ?? selectedEquity?.at) : accountAt
  // 行情可停在上一交易日，市场行的流水须跟随行情，账户行仍展示最新观察。
  const accountDay = selectedEquity?.session_date ?? accountAt?.slice(0, 10) ?? null
  const day = separate
    ? accountDay
    : (active?.session_date ?? (daily ? selectedDate?.slice(0, 10) : accountDay))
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
    const anchor = new Map(bars.map((b) => [b.open_at, keyForBar(b)]))
    const data = bars.map((b) => ({ date: b.open_at, value: b.close }))
    const result = showMarkers
      ? activityMarkers(activity, { name: msg('common.price'), color: '', data }, 'minute')
      : []
    if (showDecisions)
      for (const p of activity?.points ?? [])
        if (p.decision_count && !p.buy_count && !p.sell_count)
          result.push({ date: p.date, text: 'D', kind: 'portfolio' })
    return result
      .map((m) => ({ ...m, date: anchor.get(m.date) ?? m.date }))
      .sort((a, b) => toEpochSec(a.date) - toEpochSec(b.date))
  }, [msg, bars, keyForBar, activity, showMarkers, showDecisions])
  const transactions = useMemo(() => {
    const times = new Set(
      (activity?.points ?? []).filter((p) => p.buy_count + p.sell_count > 0).map((p) => p.date),
    )
    return bars.filter((bar) => times.has(bar.open_at))
  }, [activity, bars])
  const cursor = active?.open_at ?? (separate ? hoveredDate : null)
  const prior = cursor
    ? transactions.filter((bar) => toEpochSec(bar.open_at) < toEpochSec(cursor)).at(-1)
    : undefined
  const next = cursor ? transactions.find((bar) => toEpochSec(bar.open_at) > toEpochSec(cursor)) : undefined
  /** 跳到真实成交柱；到达已加载边界时继续按页读取，保持当前放大比例。 */
  async function jumpTrade(direction: 'previous' | 'next') {
    if (!cursor || jumping) return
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
            ? candidates.filter((bar) => toEpochSec(bar.open_at) < toEpochSec(cursor)).at(-1)
            : candidates.find((bar) => toEpochSec(bar.open_at) > toEpochSec(cursor))
        hasMore = direction === 'previous' ? result.hasNextPage : result.hasPreviousPage
      }
      if (!target || !mounted.current) return
      lockDate(keyForBar(target))
      if (marketRange) {
        const at = toEpochSec(keyForBar(target))
        const boundary = (value: Time) =>
          toEpochSec(
            typeof value === 'object'
              ? `${value.year}-${String(value.month).padStart(2, '0')}-${String(value.day).padStart(2, '0')}`
              : typeof value === 'number'
                ? new Date(value * 1000).toISOString()
                : value,
          )
        const from = boundary(marketRange.from),
          to = boundary(marketRange.to)
        if (at < from || at > to)
          setMarketRange({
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
    setMarketRange(range)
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
  const useObserved = !!points.length && (!daily || (deployment && !returns[0]?.data.length))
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
  // 仅有收益起点时，原始账户权益仍可核对，不能把它与百分比曲线叠加。
  const equityOnly =
    deployment &&
    useObserved &&
    !!equity.data?.reason &&
    points.filter((p) => p.return_pct != null).length < 2 &&
    points.some((p) => p.equity != null)
  const drawdownVisible = showDrawdown && !equityOnly
  const curve: ChartSeries[] = useObserved
    ? [
        {
          name: equityOnly ? msg('terms.accountEquity') : msg('review.accountReturn'),
          color: '#2563eb',
          precision: 2,
          data: equityOnly
            ? points.map((p) => ({ date: indexDate(p), value: p.equity }))
            : (rebase?.data ?? points.map((p) => ({ date: indexDate(p), value: p.return_pct }))),
        },
        ...(equityOnly ? [] : daily ? returns.slice(1) : timed(returns.slice(1))),
      ]
    : returns
  const risk: ChartSeries[] = useObserved
    ? [
        {
          name: msg('common.underwaterDrawdown'),
          color: 'var(--market-down)',
          data: rebase?.drawdowns ?? points.map((p) => ({ date: indexDate(p), value: p.drawdown_pct })),
        },
      ]
    : drawdowns.map((l, i) => (i ? l : { ...l, color: 'var(--market-down)' }))
  const positionRows = useMemo(
    () => positions.data?.rows.map((r) => ({ ...r, date: daily ? r.date : r.at })) ?? [],
    [positions.data, daily],
  )
  const bandRows = useMemo(
    () => (slots ? positionBandRows(positionRows, slots, highlight) : positionRows),
    [positionRows, slots, highlight],
  )
  const positionByTime = useMemo(
    () => new Map(positionRows.map((r) => [toEpochSec(r.date), r])),
    [positionRows],
  )
  // 只把实际绘制的仓位序列放入共享时间轴，避免每次移光标都展开整户历史。
  const quantityLine = !single
    ? []
    : !serverClock && points.some((p) => p.net_position != null)
      ? points.map((p) => ({ date: indexDate(p), value: p.net_position ?? null }))
      : positionRows.map((r) => ({
          date: r.date,
          value: r.complete ? (r.weights[0]?.quantity ?? (serverClock ? null : 0)) : null,
        }))
  const candleZone = String(zone)
  const candleDates = useMemo(
    () =>
      [
        ...bars.map(keyForBar),
        ...(candles.data?.pages ?? [])
          .flatMap((p) => p.gaps ?? [])
          .map((d) => (daily ? reviewTime(d, candleZone).slice(0, 10) : d)),
      ].join('|'),
    [bars, keyForBar, candles.data, daily, candleZone],
  )
  const dates = [
    ...marketTimeline,
    // 比较请求已返回全部有效报价时刻。逐条到达时只需补上没有收盘价的断点。
    ...comparison.lines.flatMap((line) =>
      line.data.filter((point) => !marketTimeline.length || point.close == null).map((point) => point.date),
    ),
    ...curve.flatMap((l) => l.data.map((p) => p.date)),
    ...(drawdownVisible ? risk.flatMap((l) => l.data.map((p) => p.date)) : []),
    ...(single ? quantityLine : positionRows).map((p) => p.date),
  ]
  const timeKey = dates.join('|')
  const timeline = useTimeline(separate ? timeKey : [timeKey, candleDates].filter(Boolean).join('|'))
  const candleTimeline = useTimeline(separate ? candleDates : '')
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
          return [{ date, kind: event.account_marker }]
        })
      : [],
  )
  const markers = useAccountMarkers(markerKey)
  const shared = {
    fillHeight: true,
    timezone: zone,
    showLegend: false,
    hideTimeScale: false,
    rightPriceScaleWidth: REVIEW_AXIS_WIDTH,
    syncTimeline: timeline,
    visibleTimeRange,
    onVisibleTimeRangeChange: separate ? onVisibleTimeRangeChange : changeRange,
    fitTrigger,
    hoveredDate: separate && hoveredDate ? (accountAt ?? null) : hoveredDate,
    onHoverDate,
    onDateSelect: (date: string) => {
      onDateSelect(date)
      // 只在明确选中尚未载入的日期时跳页，普通悬停不触发行情请求。
      if (!separate || !bars.length || date === lockedDate) return
      if (
        toEpochSec(date) < toEpochSec(bars[0].open_at) ||
        toEpochSec(date) >= toEpochSec(bars.at(-1)!.close_at)
      ) {
        setJumpAt(undefined)
        setQuoteAt(undefined)
        setAccountAnchor({ scope: basisScope, at: date })
      }
    },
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
  const previousDay = activeDays.filter((d) => accountDay && d.session_date < accountDay).at(-1)
  const nextDay = activeDays.find((d) => accountDay && d.session_date > accountDay)
  function jumpDay(d: string) {
    const target = dayAnchors.get(d)
    if (target) lockDate(target)
    else openDetails(d)
  }
  const valueAt = (line?: ChartSeries) =>
    latestAccount ? line?.data.at(-1)?.value : line?.data.find((p) => matches(p.date))?.value
  const ret = equityOnly ? null : valueAt(curve[0]),
    dd = valueAt(risk[0])
  const benchmark = valueAt(curve.slice(1).find((l) => l.id !== 'strategy-gross'))
  const currency = capabilities.currency ?? metrics?.currency
  const suffix = currency && (
    <span className="text-[11px] font-normal text-muted-foreground"> · {currency}</span>
  )
  const stamp = (at?: string | null) => (
    <span className="font-mono text-[11px] font-medium">
      {reviewTime(at, zone, !daily)}
      {at && (!daily || serverClock) ? ' ' + clockLabel : ''}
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
  const periodPicker =
    !single || accountOnly ? (
      <Select value={interval} onValueChange={changePeriod}>
        <SelectTrigger size="sm" className="shrink-0 text-xs" aria-label={msg('review.barInterval')}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent alignItemWithTrigger={false}>
          {intervals.map((v) => (
            <SelectItem key={v} value={v}>
              {v}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    ) : (
      <div className="flex min-w-0 items-center overflow-x-auto">
        {[...new Set(serverClock ? intervals : [...PERIODS, ...intervals])].map((v) => (
          <ChartChoice
            key={v}
            selected={v === interval}
            disabled={!intervals.includes(v)}
            onClick={() => changePeriod(v)}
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
  const label = serverClock
    ? msg('review.nativeQuote', { v0: capabilities.native_interval ?? '' })
    : capabilities.price_adjustment === 'total_return'
      ? msg('common.totalReturnAdjusted')
      : capabilities.price_adjustment === 'none'
        ? msg('review.rawPrice')
        : capabilities.price_adjustment === 'split'
          ? msg('review.splitAdjusted')
          : capabilities.price_adjustment
  const layers = useReviewLayers(
    serverClock ? undefined : source,
    instrument,
    interval,
    bars,
    active,
    zone,
    !auto,
    !dailyReference && !serverClock,
  )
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
              {msg('review.instruments', { v0: selected.length, v1: symbols.length })}{' '}
              <ChevronDown className="size-3" />
            </PopoverTrigger>
            <PopoverContent
              align="start"
              className="w-72 text-xs"
              aria-label={msg('review.selectInstruments')}
            >
              <Input
                className="h-8"
                aria-label={msg('review.searchInstruments')}
                placeholder={msg('review.searchInstruments')}
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
              <div className="flex flex-wrap gap-1">
                {(['average', 'latest'] as const).map((v) => (
                  <ChartChoice
                    key={v}
                    selected={!picked && !recorded && v === basis}
                    onClick={() => {
                      setPicked(null)
                      setHidden([])
                      setBasis(v)
                      setBase(undefined)
                    }}
                  >
                    {v === 'latest' ? msg('review.latestPositions') : msg('review.meanAbsoluteWeight')}
                  </ChartChoice>
                ))}
                <ChartChoice
                  selected={!picked && basis === 'turnover'}
                  disabled={!positions.data?.turnover?.length}
                  title={
                    positions.data?.turnover?.length
                      ? msg('review.verifiedTradedValueInSameCurrency')
                      : msg('review.incompleteSameCurrencyTradedValue')
                  }
                  onClick={() => {
                    setPicked(null)
                    setHidden([])
                    setBasis('turnover')
                    setBase(undefined)
                  }}
                >
                  {msg('terms.tradedValue')}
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
                  {l?.own && msg('review.from') + reviewTime(l.base, zone) + msg('review.rebased')}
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
              {msg('review.alignStartingPoint')}
            </ChartChoice>
          )}
          <ChartChoice
            selected={showTrades}
            title={tradeNotes.join('\n') || undefined}
            onClick={() => setShowTrades(!showTrades)}
          >
            {msg('review.buySellMarkers')}
          </ChartChoice>
          {periodPicker}
        </>
      ) : (
        <>
          {single ? (
            <span className="shrink-0">
              {msg('review.candles3', { v0: instrument, v1: capabilities.price_currency })}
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
          {serverClock ? (
            <span className="shrink-0 text-xs text-muted-foreground">{label}</span>
          ) : (
            layers.control
          )}
          {periodPicker}
          <div className="flex shrink-0">
            <ChartChoice
              aria-label={msg('review.previousTrade')}
              title={msg('review.previousTrade')}
              className={single ? undefined : 'size-6 p-0'}
              disabled={jumping || (!prior && !candles.hasNextPage)}
              onClick={() => void jumpTrade('previous')}
            >
              {single ? msg('review.previousTrade') : <ChevronLeft className="size-4" />}
            </ChartChoice>
            <ChartChoice
              aria-label={msg('review.nextTrade')}
              title={msg('review.nextTrade')}
              className={single ? undefined : 'size-6 p-0'}
              disabled={jumping || (!next && !candles.hasPreviousPage)}
              onClick={() => void jumpTrade('next')}
            >
              {single ? msg('review.nextTrade') : <ChevronRight className="size-4" />}
            </ChartChoice>
            <ChartChoice selected={showMarkers} onClick={toggleMarkers}>
              {msg('review.tradeMarkers')}
            </ChartChoice>
            {!serverClock && (
              <ChartChoice selected={showDecisions} onClick={() => setShowDecisions(!showDecisions)}>
                {msg('review.decisions2')}
              </ChartChoice>
            )}
          </div>
        </>
      )}
    </>
  )
  const snapshot = compare ? (
    <div className="flex min-h-full flex-col gap-1 [&>*]:shrink-0">
      <div className="review-table">
        <span>{msg('terms.instrument')}</span>
        <span>{msg('common.periodChange')}</span>
        <span>{msg('review.priceAtTime')}</span>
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
                    <span className="mr-2 text-blue-600 dark:text-blue-400">
                      {msg('review.buys', { v0: p.buy_count })}
                    </span>
                  ) : null}
                  {p.sell_count ? (
                    <span className="text-amber-700 dark:text-amber-400">
                      {msg('review.sells', { v0: p.sell_count })}
                    </span>
                  ) : null}
                </span>
              ))}
          </button>
        )
      })}
      {new Set(paths.map((p) => p.currency)).size > 1 && (
        <div>{msg('review.localCurrencyReturnsExcludingFx')}</div>
      )}
      {basisQuery.error && (
        <QueryError error={basisQuery.error} label={msg('review.baselineVerificationFailed')} />
      )}
      {selected.map((symbol, i) =>
        errors[i]?.recheck ? (
          <div key={symbol} role="alert">
            {symbol} · {errors[i].error.message}
            <ChartChoice disabled={errors[i].busy} onClick={() => void errors[i]?.recheck?.()}>
              {msg('review.recheck')}
            </ChartChoice>
          </div>
        ) : errors[i] ? (
          <QueryError key={symbol} error={errors[i].error} label={symbol + ' · ' + errors[i].error.message} />
        ) : basisInfo?.comparison_errors?.[symbol] ? (
          <div key={symbol}>
            {symbol} · {basisInfo.comparison_errors[symbol]}
            <ChartChoice disabled={basisQuery.isFetching} onClick={() => void basisQuery.refetch()}>
              {msg('review.recheck')}
            </ChartChoice>
          </div>
        ) : null,
      )}
      {showTrades &&
        Array.from(tradeIssues, ([reason, affected]) => (
          <div key={reason} role="status">
            {affected.join(', ')} · {reason}
          </div>
        ))}
      {eventDay && (
        <ChartChoice onClick={() => openDetails(day ?? null)}>
          {msg('review.fillsDecisionsDailyActivity', {
            v0: eventDay.fill_count ?? '—',
            v1: eventDay.decision_count ?? '—',
          })}
        </ChartChoice>
      )}
      {activityError && <QueryError error={activityError} />}
      <div className="mt-auto pt-2 text-[11px] text-muted-foreground">
        {recorded
          ? msg('review.recordedMarkets')
          : picked
            ? msg('review.manualSelection')
            : basis === 'turnover'
              ? msg('terms.tradedValue')
              : symbols.length <= 5
                ? msg('review.allTradedInstruments')
                : basis === 'latest'
                  ? msg('review.latestPositions')
                  : deployment
                    ? msg('review.meanAbsoluteWeightAcrossObservations')
                    : msg('review.meanAbsoluteEndOfDayWeight')}
        {msg('review.through', {
          v0: ' ',
          v1: reviewTime(positions.data?.latest_at, zone),
          v2: label,
          v3: ' ',
        })}
        {comparison.base
          ? reviewTime(comparison.base, zone) + msg('review.rebased2')
          : basisQuery.isFetching
            ? msg('review.checkingBaseline')
            : msg('review.noSharedBaseline')}
      </div>
    </div>
  ) : (
    <>
      {candles.error && (
        <div role="alert">
          {instrument} ·{' '}
          {candles.isFetchNextPageError
            ? msg('review.earlier')
            : candles.isFetchPreviousPageError
              ? msg('review.later')
              : msg('review.initialQuotes')}{' '}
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
            {msg('common.retry')}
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
            {[msg('review.open2'), msg('review.high'), msg('review.low'), msg('review.volume')].map(
              (k, i) => (
                <span key={k}>
                  <small className="block text-muted-foreground">{k}</small>
                  {i === 3
                    ? active.volume == null
                      ? '—'
                      : numberFormat({ notation: 'compact', maximumFractionDigits: 2 }).format(active.volume)
                    : formatNumber([active.open, active.high, active.low][i])}
                </span>
              ),
            )}
          </div>
        </>
      )}
      {layers.details}
      {waitingForBar && !candles.error && (
        <div className="text-muted-foreground">
          {onDemand ? msg('review.periodNotLoaded') : msg('review.periodQueued')}
        </div>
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
          <summary>{msg('review.timingAndMethodology')}</summary>
          {msg('review.toVolume', {
            v0: serverClock ? active.open_at.slice(0, -1) : active.open_at,
            v1: serverClock ? active.close_at.slice(0, -1) : active.close_at,
            v2: quantity(active.volume),
            v3: label,
            v4: ' ',
          })}
          {dailyReference ??
            (active.input_version
              ? [active.release_id, active.input_version].join(' · ')
              : capabilities.feed_id
                ? capabilities.feed_id + '@' + capabilities.feed_revision
                : capabilities.source_id)}
        </details>
      )}
      {onDemand && <div className="text-muted-foreground">{msg('review.dragToTheEdgeToLoadMore')}</div>}
      {candles.data?.pages.some((p) => p.incomplete_buckets > 0) && (
        <div>{msg('review.gapsInQuotesRemainBlank')}</div>
      )}
    </>
  )
  const holding = latestAccount
    ? positionRows.at(-1)
    : separate
      ? accountAt
        ? positionByTime.get(toEpochSec(accountAt))
        : undefined
      : serverClock
        ? positionRows.find((p) => p.date.slice(0, 10) === session)
        : selectedDate
          ? positionByTime.get(toEpochSec(selectedDate))
          : undefined
  const quantityIndex = latestAccount
    ? quantityLine.length - 1
    : quantityLine.findIndex((p) => matches(p.date))
  const prevPosition = quantityLine[quantityIndex - 1]?.value
  const qty = quantityLine[quantityIndex]?.value
  const mv = selectedEquity?.market_value ?? holding?.weights[0]?.market_value
  const positionAt =
    daily && !deployment ? holding?.date : (holding?.at ?? (qty != null ? selectedEquity?.at : null))
  const fallback = !source || (!deployment && !capabilities.calendar && !serverClock)
  const layout = useReviewLayout(
    [
      identity ?? capabilities.source_id,
      instrument ?? selected.slice(0, 5).join(' / '),
      msg('review.through2') +
        reviewTime(capabilities.through ?? points.at(-1)?.at ?? selectedDate, zone) +
        ' ' +
        clockLabel,
      lockedDate ? msg('review.locked') + reviewTime(lockedDate, zone) : '',
      !dailyReference && capabilities.reason,
      accountError?.message,
      positions.error?.message,
      equity.error?.message,
      candles.error?.message,
    ]
      .filter(Boolean)
      .join(' · '),
    detailsOpen,
    accountOnly,
  )
  const rendered = compare ? marketLines.some((l) => l.data.length) : bars.length > 0
  const loadedRange =
    separate && bars.length && more
      ? msg('review.loadedRange', {
          v0: bars[0].open_at.slice(0, 16).replace('T', ' '),
          v1: bars.at(-1)!.open_at.slice(0, 16).replace('T', ' '),
        })
      : ''
  const busy = compare
    ? pending ||
      basisQuery.isFetching ||
      (positions.isFetching && picked === null && symbols.length > 5 && !selected.length)
    : enabled && (candles.isFetching || auto)
  const message = compare
    ? msg('review.loadedSeries', { v0: paths.length, v1: selected.length })
    : msg('review.loadedCandles', {
        v0: bars.length,
        v1: onDemand ? msg('review.dragToTheEdgeToLoadMore2') : '',
      })
  // 报表账户只有两行。能力返回前先留出图表位置，避免先画三行再撤去市场行。
  if (deployment && loading) return <Skeleton className="h-[60vh] w-full" />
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
        {!accountOnly &&
          section(
            <>
              {source && capabilities.available ? marketControls : msg('common.market')}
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
                <Skeleton
                  aria-label={msg('review.loadingQuotes')}
                  className="absolute inset-0 rounded-none bg-muted/30"
                />
              ) : !source || !capabilities.available ? (
                <EmptyState>
                  {source
                    ? (capabilities.reason ?? msg('review.quotesUnavailable'))
                    : msg('review.quoteReviewIsDisabledForThisAccount')}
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
                    {errors.some(Boolean) || basisQuery.error
                      ? msg('review.failedToLoadQuotes')
                      : msg('review.selectAnAvailableInstrument')}
                  </EmptyState>
                )
              ) : bars.length ? (
                <CandleChart
                  layers={layers.visible}
                  bars={bars}
                  markers={markerPoints}
                  daily={daily}
                  keyForBar={keyForBar}
                  timeline={separate ? candleTimeline : timeline}
                  visibleTimeRange={marketRange}
                  onVisibleTimeRangeChange={changeRange}
                  hoveredDate={
                    separate && hoveredDate ? ((active && keyForBar(active)) ?? null) : hoveredDate
                  }
                  onHoverDate={onHoverDate}
                  onDateSelect={onDateSelect}
                  fitTrigger={fitTrigger}
                  timezone={zone}
                  scaleMode={scaleMode}
                />
              ) : (
                <EmptyState>
                  {candles.error
                    ? msg('review.failedToLoadQuotes')
                    : msg('review.noCompleteBarsInThisWindow')}
                </EmptyState>
              )}
              {loadedRange && (
                <div className="pointer-events-none absolute top-1 right-24 z-10 rounded-sm bg-background/85 px-1 text-[10px] tabular-nums text-muted-foreground">
                  {loadedRange}
                </div>
              )}
              {rendered && (busy || (!compare && onDemand)) && (
                <MarketProgress message={message} busy={busy} />
              )}
            </div>,
            <>
              <span>
                {compare
                  ? msg('review.marketComparison')
                  : (locked ? msg('review.lockCandle') : msg('review.candleSnapshot')) +
                    (!single && capabilities.price_currency ? ' · ' + capabilities.price_currency : '')}
              </span>
              {stamp(separate && active ? keyForBar(active) : selectedDate)}
              {source && (
                <ChartChoice onClick={() => openDetails(null)}>{msg('review.activity')}</ChartChoice>
              )}
            </>,
            <>
              {dailyReference ? (
                <div className="text-muted-foreground" title={dailyReference}>
                  {msg('review.marketDaily', { v0: dailyReference.split('.')[0] })}
                </div>
              ) : (
                capabilities.reason && <div>{capabilities.reason}</div>
              )}
              {source && snapshot}
            </>,
          )}
        {section(
          <>
            <span>
              {equityOnly ? msg('terms.accountEquity') : msg('review.accountReturn')}
              {equityOnly && suffix}
              {(deployment || serverClock) &&
                !daily &&
                equityResolution === 'day' &&
                ' · ' + msg('review.endOfDay')}
            </span>
            {accountOnly && (
              <>
                {deployment && intervals.length > 1 && periodPicker}
                <ChartChoice onClick={() => openDetails(null)}>{msg('review.activity')}</ChartChoice>
                {layout.buttons}
              </>
            )}
            <div className="flex min-w-0 flex-1 items-center overflow-x-auto">
              {!equityOnly && controls}
              {source && (
                <>
                  <ChartChoice
                    selected={showActivity}
                    onClick={() => setShowActivity(!showActivity)}
                    title={msg('review.accountFillLegend')}
                  >
                    {msg('review.accountFills')}
                  </ChartChoice>
                  <ChartChoice disabled={!previousDay} onClick={() => jumpDay(previousDay!.session_date)}>
                    {msg('review.previousActiveDay')}
                  </ChartChoice>
                  <ChartChoice disabled={!nextDay} onClick={() => jumpDay(nextDay!.session_date)}>
                    {msg('review.nextActiveDay')}
                  </ChartChoice>
                </>
              )}
              <ChartChoice
                disabled={equityOnly}
                selected={drawdownVisible}
                onClick={() => setShowDrawdown(!showDrawdown)}
              >
                {msg('terms.drawdown')}
              </ChartChoice>
              {source && !deployment && (
                <>
                  <ChartChoice selected={equityResolution === 'day'} onClick={() => setRequested('day')}>
                    {msg('review.endOfDay')}
                  </ChartChoice>
                  <ChartChoice
                    selected={equityResolution === 'intraday'}
                    disabled={!capabilities.has_intraday_equity}
                    onClick={() => setRequested('intraday')}
                  >
                    {msg('review.intraday')}
                  </ChartChoice>
                  {!capabilities.has_intraday_equity && (
                    <Popover>
                      <PopoverTrigger aria-label={msg('review.intradayEquityNotes')} render={<ChartChoice />}>
                        ?
                      </PopoverTrigger>
                      <PopoverContent className="w-56 text-xs">
                        {capabilities.intraday_equity_reason ?? msg('review.noVerifiedIntradayPath')}
                      </PopoverContent>
                    </Popover>
                  )}
                </>
              )}
            </div>
          </>,
          <div
            className="review-account grid min-h-0 flex-1"
            style={{ gridTemplateRows: drawdownVisible ? 'minmax(0, 62fr) minmax(0, 38fr)' : '1fr' }}
          >
            {accountError ? (
              <QueryError error={accountError} />
            ) : accountLoading ? (
              <EmptyState>{msg('review.loadingAccount')}</EmptyState>
            ) : (
              <TradingChart
                {...shared}
                key={equityOnly ? 'equity' : 'returns'}
                minHeight={0}
                hideTimeScale={drawdownVisible}
                series={curve}
                accountFills={markers}
                percentage={percentage && !equityOnly}
                showVisibleEndLabel
              />
            )}
            {drawdownVisible && (
              <TradingChart
                {...shared}
                minHeight={0}
                series={risk}
                underwaterFill
                percentage
                showVisibleEndLabel
              />
            )}
          </div>,
          <>
            <span>
              {msg('review.accountAndDrawdown')}
              {suffix}
            </span>
            {stamp((deployment || !daily) && selectedEquity ? selectedEquity.at : accountAt)}
          </>,
          <>
            {equity.error && <QueryError error={equity.error} />}
            {equityOnly && <div>{equity.data?.reason}</div>}
            <div className="grid grid-cols-2 gap-x-3 gap-y-1">
              {[
                percentage ? msg('common.cumulativeReturn') : returnLabel,
                msg('review.currentDrawdown'),
                equityResolution === 'day' ? msg('review.dailyPL') : msg('review.periodPL'),
                msg('terms.accountEquity'),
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
            {benchmark != null &&
              ret != null &&
              displayLine(msg('common.excessVsBenchmark'), formatPercent(ret - benchmark))}
            {displayLine(msg('review.fullPeriodNetPL'), formatNumber(metrics?.total_net_pnl))}
            {serverClock && metrics && (
              <>
                {metrics.posthoc && <div className="text-muted-foreground">{annualBasis(metrics)}</div>}
                {metrics.periods_per_year != null &&
                  displayLine(
                    msg('review.dailySharpe'),
                    metrics.sharpe_ratio == null && metrics.posthoc
                      ? msg('review.undefinedRatio')
                      : formatNumber(metrics.sharpe_ratio, 4),
                  )}
                {displayLine(msg('review.nativeSharpe'), formatNumber(metrics.native_sharpe_ratio, 4))}
                {displayLine(msg('review.nativeDrawdown'), formatPercent(metrics.native_max_ddpercent))}
              </>
            )}
            {displayLine(
              msg('review.fullPeriodTradedValue'),
              formatNumber(metrics?.total_turnover ?? equity.data?.total_turnover),
            )}
            {serverClock &&
              equity.data?.cumulative_turnover_ratio_percent != null &&
              displayLine(
                msg('review.combinedTurnover'),
                formatPercent(equity.data.cumulative_turnover_ratio_percent),
              )}
            {serverClock &&
              equity.data?.average_daily_turnover_ratio_percent != null &&
              displayLine(
                msg('review.dailyTwoSided'),
                formatPercent(equity.data.average_daily_turnover_ratio_percent),
              )}
            {displayLine(
              msg('review.fullPeriodTransactionCosts'),
              formatNumber(metrics?.total_transaction_cost),
            )}
            {serverClock && (metrics?.periods_per_year == null || metrics.total_slippage == null) && (
              <details className="text-xs text-muted-foreground">
                <summary>{msg('review.unavailableMetrics')}</summary>
                {metrics?.periods_per_year == null && <div>{msg('review.noAnnualBasis')}</div>}
                {metrics?.total_slippage == null && <div>{msg('review.noSlippageBasis')}</div>}
              </details>
            )}
            {!equityOnly &&
              intradayDrawdown != null &&
              displayLine(msg('terms.intradayMaxDrawdown'), formatPercent(intradayDrawdown))}
            {intraday.error && <QueryError error={intraday.error} />}
            <details>
              <summary>{msg('review.grossComparisonAndCostBreakdown')}</summary>
              {displayLine(
                msg('review.returnBeforeCosts'),
                formatPercent(valueAt(curve.find((l) => l.id === 'strategy-gross'))),
              )}
              {costDetails}
            </details>
          </>,
        )}
        {section(
          <>
            <span>{single ? msg('review.actualNetQuantity') : msg('terms.actualPosition')}</span>
            <div
              className="flex min-w-0 items-center overflow-x-auto"
              ref={fallback ? toolbarRef : setToolbar}
            />
            {single ? (
              <ChartChoice selected={showPosition} onClick={() => setShowPosition(!showPosition)}>
                {msg('review.netQuantity2')}
              </ChartChoice>
            ) : (
              positions.data && (
                <>
                  <ChartChoice
                    disabled={positions.data.blocked && !compact}
                    selected={!positions.data.grouped || !!slots}
                    onClick={() => setMode(compact ? 'auto' : 'full')}
                  >
                    {msg('review.full')}
                  </ChartChoice>
                  <ChartChoice selected={positions.data.grouped && !slots} onClick={() => setMode('summary')}>
                    {msg('review.summary')}
                  </ChartChoice>
                </>
              )
            )}
          </>,
          fallback ? (
            (legacyAllocation?.render?.(sync) ?? (
              <EmptyState>{legacyAllocation?.emptyMessage ?? msg('review.noPositionRecords')}</EmptyState>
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
                        name: msg('review.actualNetQuantity'),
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
              highlight={slots && highlight ? 'highlight' : highlight}
              toolbarHost={toolbar}
              snapshots={bandRows}
              scope="account"
              onPointSelect={onDateSelect}
            />
          ) : (
            <EmptyState>
              {positions.isPending ? msg('review.loadingPositions') : msg('review.noPositionSnapshots')}
            </EmptyState>
          ),
          <>
            <span>
              {msg('review.actualPositions')}
              {serverClock && ' · ' + msg('review.endOfDay')}
              {suffix}
            </span>
            {stamp(positionAt)}
          </>,
          fallback ? (
            <div ref={sidebarRef} />
          ) : (
            <>
              {single && (
                <>
                  {displayLine(msg('terms.instrument'), instrument ?? capabilities.instrument_id)}
                  {displayLine(
                    serverClock ? msg('review.netLots') : msg('review.actualNetQuantity'),
                    <>
                      {prevPosition != null &&
                        qty != null &&
                        qty !== prevPosition &&
                        quantity(prevPosition) + ' → '}
                      {quantity(qty)}
                    </>,
                  )}
                  {displayLine(
                    serverClock ? msg('review.signedNotional') : msg('review.holdingsValue'),
                    formatNumber(mv),
                  )}
                  {displayLine(
                    msg('review.positionShare'),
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
                  slots={slots}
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
