/** 回测和部署共用市场、账户和实仓。只在首图切换对比或单标的 K 线。 */
import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useInfiniteQuery, useQueries, useQuery } from '@tanstack/react-query'
import type { Time } from 'lightweight-charts'
import { CandleChart } from '@/components/candle-chart'
import { ActivitySnapshot } from '@/components/activity-review'
import { EmptyState, QueryError } from '@/components/domain'
import { ChartChoice } from '@/components/chart-choice'
import { TradingChart, type ChartSeries } from '@/components/trading-chart'
import { activityMarkers, type ActivityResponse } from '@/lib/activity'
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

const PERIODS = ['1m', '5m', '10m', '15m', '1h', '4h', '1d']
const colors = ['#3b82f6', '#d97706', '#8b5cf6', '#0d9488', '#db2777', '#64748b']
const empty: ReviewCapabilities = {
  available: false,
  source_id: '',
  revision: '',
  scope: 'unknown',
  has_intraday_equity: false,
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
  const closeOnly = capabilities.available && !capabilities.feed_id
  const instrument = closeOnly ? null : single ? capabilities.instrument_id : focus
  const compare = !instrument
  const [highlight, setHighlight] = useState<string | null>(null)
  const [basis, setBasis] = useState(deployment ? 'latest' : 'average')
  const [picked, setPicked] = useState<string[] | null>(null)
  const [hidden, setHidden] = useState<string[]>([])
  const [anchor, setAnchor] = useState<{ scope: string; value?: string }>()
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
    enabled: !!source && (deployment || !!capabilities.calendar),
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
  const prices = useQueries({
    queries: (single && !closeOnly ? [] : selected).map((symbol) => ({
      queryKey: ['review-prices', source?.key, symbol, interval, start, end],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        source!.prices({ instrument_id: symbol, interval, start, end }, signal),
      enabled: !!source && capabilities.available,
      staleTime: Infinity,
    })),
  })
  const basisScope = [interval, start, end].join('|')
  const base = anchor?.scope === basisScope ? anchor.value : undefined
  const setBase = (value?: string) => setAnchor({ scope: basisScope, value })
  const paths = prices.flatMap((q) => (q.data ? [q.data] : []))
  const comparison = comparePrices(
    paths.map((p) => ({ ...p, prices: p.prices.map((v) => ({ ...v, date: daily ? v.date : v.at })) })),
    selected,
    base,
  )
  const saved = useRef<{ range: ChartTimeRange | null; date: string | null; period: string } | null>(null)
  const [jumpAt, setJumpAt] = useState<string>()
  function enter(symbol: string, date?: string) {
    if (closeOnly || !symbols.includes(symbol)) return
    if (compare) saved.current = { range: visibleTimeRange, date: locked ? hoveredDate : null, period }
    setFocus(symbol)
    setHighlight(symbol)
    setJumpAt(date)
    if (date) lockDate(date)
  }
  function back() {
    setFocus(null)
    setJumpAt(undefined)
    if (saved.current) {
      setInterval(saved.current.period)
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
  const pageKey = [source?.key, instrument, interval, start, end, jumpAt].join(':')
  const candles = useInfiniteQuery({
    queryKey: ['review-candles', pageKey],
    enabled: !!source && !!instrument && capabilities.available,
    initialPageParam: {
      end: jumpAt ? new Date(Date.parse(jumpAt) + 86400000).toISOString() : end,
      direction: 'backward',
    } as Omit<CandleRequest, 'interval'>,
    queryFn: async ({ pageParam, signal }) => {
      const result = await source!.candles(
        { ...pageParam, instrument_id: instrument!, interval, limit: 600, start: pageParam.start ?? start },
        signal,
      )
      if (result.revision !== capabilities.revision) throw new Error('行情观察版本已变化，请刷新页面')
      return result
    },
    getNextPageParam: (page): Omit<CandleRequest, 'interval'> | undefined =>
      page.has_more_before
        ? { end: page.bars[0]?.open_at ?? page.window_start, direction: 'backward' }
        : undefined,
    getPreviousPageParam: (page): Omit<CandleRequest, 'interval'> | undefined =>
      page.has_more_after
        ? { start: page.bars.at(-1)?.close_at ?? page.window_end, end, direction: 'forward' }
        : undefined,
    staleTime: Infinity,
    maxPages: 8,
  })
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
    const head = pages[0]?.activity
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
    if (!active || jumping) return
    setJumping(true)
    try {
      let target = direction === 'previous' ? prior : next
      let hasMore = direction === 'previous' ? candles.hasNextPage : candles.hasPreviousPage
      while (!target && hasMore && mounted.current) {
        const result =
          direction === 'previous' ? await candles.fetchNextPage() : await candles.fetchPreviousPage()
        if (!mounted.current || result.isError) return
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
    if (compare || !range || !bars.length || candles.isFetching) return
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
    if (!jumpAt || !bars.length || jumpDone.current === pageKey) return
    const target = bars.find((b) =>
      daily
        ? b.session_date === jumpAt.slice(0, 10)
        : Date.parse(b.open_at) <= Date.parse(jumpAt) &&
          (Date.parse(jumpAt) < Date.parse(b.close_at) ||
            (b.session_close && Date.parse(jumpAt) === Date.parse(b.close_at))),
    )
    if (target) {
      jumpDone.current = pageKey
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
    if (p.session_date && p.return_pct != null) dayAnchors.set(p.session_date, indexDate(p))
  // 活动汇总只在完整日的最后一次账户观测处显示，不把稍后的委托带到早盘。
  const dayEnd = day && dayAnchors.get(day)
  const eventDay =
    daily || (dayEnd && matches(dayEnd)) ? activeDays.find((d) => d.session_date === day) : undefined
  const neutral = useMemo(
    () => (showActivity && !single ? activityMarkers(activitySummary, returns[0], 'day') : []),
    [showActivity, single, activitySummary, returns],
  )
  const markerKey = JSON.stringify(
    neutral.flatMap((m) =>
      daily ? [m] : dayAnchors.has(m.date) ? [{ ...m, date: dayAnchors.get(m.date)! }] : [],
    ),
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
  const marketLines = comparison.lines
    .filter((l) => !hidden.includes(l.symbol))
    .map((l) => ({
      id: l.symbol,
      name: l.symbol,
      color:
        colors[symbols.indexOf(l.symbol) % colors.length] + (highlight && highlight !== l.symbol ? '70' : ''),
      data: l.data,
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
  const periodPicker = (
    <div className="flex min-w-0 items-center overflow-x-auto">
      {[...new Set([...PERIODS, ...(capabilities.intervals ?? [])])].map((v) => (
        <ChartChoice
          key={v}
          selected={v === interval}
          disabled={!capabilities.intervals?.includes(v)}
          onClick={() => {
            setInterval(v)
            setBase(undefined)
          }}
        >
          {v}
        </ChartChoice>
      ))}
    </div>
  )
  const [search, setSearch] = useState('')
  function togglePick(s: string) {
    setBase(comparison.base)
    setPicked(selected.includes(s) ? selected.filter((v) => v !== s) : [...selected, s])
    setHidden(hidden.filter((v) => v !== s))
  }
  const label =
    capabilities.price_adjustment === 'total_return'
      ? '总回报复权'
      : capabilities.price_adjustment === 'none'
        ? '原价'
        : capabilities.price_adjustment
  const layers = useReviewLayers(source, instrument, interval, bars, active, zone)
  const marketControls = (
    <>
      {!single && (
        <ChartChoice selected={compare} onClick={back}>
          走势对比
        </ChartChoice>
      )}
      {compare ? (
        <>
          <ChartChoice
            disabled={closeOnly || !selected.length}
            onClick={() => enter(highlight ?? selected[0])}
          >
            K 线
          </ChartChoice>
          <details className="review-picker">
            <summary>
              标的 {selected.length}/{symbols.length}
            </summary>
            <div>
              <input
                className="w-full border px-2 py-1"
                aria-label="搜索标的"
                placeholder="搜索标的"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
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
              {symbols
                .filter((s) => s.toLowerCase().includes(search.toLowerCase()))
                .map((s) => (
                  <label className="flex gap-2 py-1" key={s}>
                    <input type="checkbox" checked={selected.includes(s)} onChange={() => togglePick(s)} />
                    {s}
                  </label>
                ))}
            </div>
          </details>
          <div className="flex min-w-0 flex-1 items-center overflow-x-auto">
            {comparison.lines.map((l) => (
              <ChartChoice
                key={l.symbol}
                selected={!hidden.includes(l.symbol)}
                onClick={() =>
                  setHidden(
                    hidden.includes(l.symbol) ? hidden.filter((s) => s !== l.symbol) : [...hidden, l.symbol],
                  )
                }
              >
                <i
                  className="size-2 rounded-full"
                  style={{ background: colors[symbols.indexOf(l.symbol) % colors.length] }}
                />
                {l.symbol} · {l.currency}
                {l.own && ' 自 ' + reviewTime(l.base, zone) + ' 起归零'}
              </ChartChoice>
            ))}
          </div>
          {comparison.lines.some((l) => l.own) && (
            <ChartChoice disabled={!comparison.shared} onClick={() => setBase(comparison.shared)}>
              对齐共同起点
            </ChartChoice>
          )}
          {periodPicker}
        </>
      ) : (
        <>
          <span className="shrink-0">
            {instrument} · K 线 {capabilities.price_currency}
          </span>
          {layers.control}
          {periodPicker}
          <div className="flex min-w-0 overflow-x-auto">
            <ChartChoice
              disabled={jumping || (!prior && !candles.hasNextPage)}
              onClick={() => void jumpTrade('previous')}
            >
              上一笔
            </ChartChoice>
            <ChartChoice
              disabled={jumping || (!next && !candles.hasPreviousPage)}
              onClick={() => void jumpTrade('next')}
            >
              下一笔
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
        {comparison.base ? reviewTime(comparison.base, zone) + ' 归零' : '无共同基点'}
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
          </button>
        )
      })}
      {new Set(paths.map((p) => p.currency)).size > 1 && <div>各自计价币涨跌，不含汇兑</div>}
      {prices.map(
        (q, i) =>
          q.error && (
            <div key={selected[i]}>
              {selected[i]} · {q.error.message}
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
      <ActivitySnapshot
        data={activity}
        day={active?.open_at ?? null}
        error={candles.error}
        loading={candles.isPending}
        locked={locked}
        open={openDetails}
        symbols={symbols}
      />
      {active && (
        <details>
          <summary>时间与技术口径</summary>
          {active.open_at} 至 {active.close_at} · 成交量 {quantity(active.volume)} · {label} ·{' '}
          {capabilities.feed_id}@{capabilities.feed_revision}
        </details>
      )}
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
  )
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
        {section(
          <>
            {source && capabilities.available ? marketControls : '市场'}
            {layout.buttons}
          </>,
          !source || !capabilities.available ? (
            <EmptyState>
              {loading
                ? '读取行情…'
                : source
                  ? (capabilities.reason ?? '行情不可用')
                  : '当前权限未开放行情复盘'}
            </EmptyState>
          ) : compare ? (
            marketLines.some((l) => l.data.length) ? (
              <TradingChart
                {...shared}
                series={marketLines}
                onSeriesSelect={(s, d) => {
                  enter(s)
                  lockDate(d)
                }}
                percentage
                showVisibleEndLabel
              />
            ) : (
              <EmptyState>
                {prices.some((p) => p.isPending) ? '读取收盘价…' : '请选择可用的交易标的'}
              </EmptyState>
            )
          ) : candles.error ? (
            <QueryError error={candles.error} />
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
            <EmptyState>{candles.isPending ? '读取同源行情…' : '该窗口没有完整 K 线'}</EmptyState>
          ),
          <>
            <span>{compare ? '市场对比' : locked ? '锁定 K 线' : 'K 线快照'}</span>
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
            <div className="flex min-w-0 flex-1 items-center overflow-x-auto">
              {controls}
              {!single && source && (
                <>
                  <ChartChoice
                    selected={showActivity}
                    onClick={() => setShowActivity(!showActivity)}
                    title="标出有决策、委托或成交的交易日"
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
                    <details className="review-picker">
                      <summary aria-label="日内权益说明">?</summary>
                      <div>{capabilities.intraday_equity_reason ?? '没有已核验的日内路径'}</div>
                    </details>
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
              {source && (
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
