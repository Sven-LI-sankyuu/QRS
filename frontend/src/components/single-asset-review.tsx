/** 单资产三行复盘：同源 K 线、收益及回撤与实际净仓位，共用视口和选中日期。 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import type { Time } from 'lightweight-charts'
import { CandleChart } from '@/components/candle-chart'
import { ActivitySnapshot } from '@/components/activity-review'
import { DescriptionTable, EmptyState, QueryError } from '@/components/domain'
import { ChartChoice } from '@/components/chart-choice'
import type { ReactNode } from 'react'
import { TradingChart, type ChartSeries } from '@/components/trading-chart'
import { activityMarkers } from '@/lib/activity'
import {
  chartTime,
  sliceAndRebaseSeries,
  toEpochSec,
  type ChartWindow,
  type TimeResolution,
} from '@/lib/chart-window'
import type { ChartTimeRange } from '@/lib/chart-sync'
import type { CandleRequest, MarketReviewSource, ReviewCapabilities, ReviewEquity } from '@/lib/market-review'
import { formatNumber, formatPercent } from '@/lib/format'
import type { MetricSummary } from '@/lib/schemas'
import type { ChartScaleMode } from '@/components/time-range-bar'

const PERIODS = ['1m', '5m', '10m', '15m', '1h', '4h', '1d']

export function SingleAssetReview({
  source,
  capabilities,
  returns,
  metrics,
  window,
  visibleTimeRange,
  onVisibleTimeRangeChange,
  hoveredDate,
  locked,
  onHoverDate,
  onDateSelect,
  fitTrigger,
  showMarkers,
  toggleMarkers,
  openDetails,
  scaleMode,
  controls,
}: {
  source: MarketReviewSource
  capabilities: ReviewCapabilities
  returns: ChartSeries[]
  metrics: MetricSummary | null | undefined
  window: ChartWindow | null
  visibleTimeRange: ChartTimeRange | null
  onVisibleTimeRangeChange: (range: ChartTimeRange | null) => void
  hoveredDate: string | null
  locked: boolean
  onHoverDate: (date: string | null) => void
  onDateSelect: (date: string) => void
  fitTrigger: number
  showMarkers: boolean
  toggleMarkers: () => void
  openDetails: (day: string | null) => void
  scaleMode: ChartScaleMode
  controls?: ReactNode
}) {
  const [interval, setInterval] = useState(capabilities.native_interval!)
  const [equityResolution, setEquityResolution] = useState<'day' | 'intraday'>(
    capabilities.has_intraday_equity ? 'intraday' : 'day',
  )
  const [showDecisions, setShowDecisions] = useState(false)
  const [showDrawdown, setShowDrawdown] = useState(true)
  const [showPosition, setShowPosition] = useState(true)
  const firstView = useRef('')
  const mounted = useRef(true)
  const [jumping, setJumping] = useState(false)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  const daily = capabilities.native_interval === '1d'
  const resolution: TimeResolution = daily ? 'day' : 'minute'
  const start = window && window.preset !== 'all' ? new Date(window.startSec * 1000).toISOString() : undefined
  const end =
    window && window.preset !== 'all'
      ? new Date((window.endSec + (window.resolution === 'day' ? 86400 : 1)) * 1000).toISOString()
      : undefined
  const pageKey = `${source.key}:${interval}:${start}:${end}`
  const candles = useInfiniteQuery({
    queryKey: ['single-asset-candles', pageKey],
    initialPageParam: { end, direction: 'backward' } as Omit<CandleRequest, 'interval'>,
    queryFn: async ({ pageParam, signal }) => {
      const result = await source.candles(
        { ...pageParam, interval, limit: 600, start: pageParam.start ?? start },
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
        ...new Map(
          (candles.data?.pages ?? []).flatMap((page) => page.bars).map((bar) => [bar.open_at, bar]),
        ).values(),
      ].sort((a, b) => toEpochSec(a.open_at) - toEpochSec(b.open_at)),
    [candles.data],
  )
  const equity = useQuery({
    queryKey: ['single-asset-equity', source.key, equityResolution, start, end],
    queryFn: ({ signal }) => source.equity({ resolution: equityResolution, start, end }, signal),
    staleTime: Infinity,
  })
  const intraday = useQuery({
    queryKey: ['single-asset-equity', source.key, 'intraday', start, end],
    queryFn: ({ signal }) => source.equity({ resolution: 'intraday', start, end }, signal),
    enabled: Boolean(capabilities.has_intraday_equity),
    staleTime: Infinity,
  })
  const plottedEquity = useMemo(() => {
    const points = equity.data?.points ?? []
    if (daily || equityResolution === 'day') return points
    const selected: typeof points = []
    let cursor = 0
    for (const bar of bars) {
      let last: (typeof points)[number] | undefined
      while (cursor < points.length && toEpochSec(points[cursor].at) <= toEpochSec(bar.close_at)) {
        if (toEpochSec(points[cursor].at) > toEpochSec(bar.open_at)) last = points[cursor]
        cursor += 1
      }
      if (last) selected.push(last)
    }
    return selected
  }, [bars, daily, equity.data, equityResolution])
  const keyForBar = (bar: (typeof bars)[number]) => (daily ? bar.session_date : bar.open_at)
  const equityDate = (point: NonNullable<ReviewEquity['points']>[number]) =>
    daily ? (point.session_date ?? point.at.slice(0, 10)) : point.at
  const active = hoveredDate
    ? bars.find((bar) =>
        daily
          ? bar.session_date === hoveredDate.slice(0, 10)
          : toEpochSec(bar.open_at) <= toEpochSec(hoveredDate) &&
            toEpochSec(hoveredDate) < toEpochSec(bar.close_at),
      )
    : bars.at(-1)
  const selectedEquity = active
    ? equity.data?.points?.find((point) =>
        equityResolution === 'day'
          ? point.session_date === active.session_date
          : toEpochSec(point.at) === toEpochSec(active.close_at),
      )
    : undefined
  const timeline = useMemo(() => {
    const dates = [
      ...bars.map((bar) => (daily ? bar.session_date : bar.open_at)),
      ...(candles.data?.pages ?? [])
        .flatMap((page) => page.gaps ?? [])
        .map((at) =>
          daily
            ? new Intl.DateTimeFormat('en-CA', { timeZone: capabilities.timezone! }).format(new Date(at))
            : at,
        ),
      ...plottedEquity.map((point) => (daily ? (point.session_date ?? point.at.slice(0, 10)) : point.at)),
      ...(daily ? returns.flatMap((series) => series.data.map((point) => point.date)) : []),
    ]
    return [...new Map(dates.map((date) => [toEpochSec(date), date])).values()].sort(
      (a, b) => toEpochSec(a) - toEpochSec(b),
    )
  }, [bars, candles.data, capabilities.timezone, plottedEquity, daily, returns])
  const activity = useMemo(() => {
    const pages = candles.data?.pages ?? []
    const base = pages[0]?.activity
    if (!base) return undefined
    return {
      ...base,
      days: [
        ...new Map(
          pages.flatMap((page) => page.activity?.days ?? []).map((day) => [day.session_date, day]),
        ).values(),
      ],
      points: [
        ...new Map(
          pages.flatMap((page) => page.activity?.points ?? []).map((point) => [point.date, point]),
        ).values(),
      ],
    }
  }, [candles.data])
  const markerPoints = useMemo(() => {
    const primary: ChartSeries = {
      name: '价格',
      color: '',
      data: bars.map((bar) => ({ date: daily ? bar.session_date : bar.open_at, value: bar.close })),
    }
    const result = showMarkers ? activityMarkers(activity, primary, resolution) : []
    if (showDecisions)
      for (const point of activity?.points ?? []) {
        if (point.decision_count && !point.buy_count && !point.sell_count) {
          const bar = bars.find((bar) => bar.open_at === point.date)
          if (bar)
            result.push({
              date: daily ? bar.session_date : bar.open_at,
              text: `D${point.decision_count > 1 ? point.decision_count : ''}`,
              kind: 'portfolio',
            })
        }
      }
    return result.sort((a, b) => toEpochSec(a.date) - toEpochSec(b.date))
  }, [bars, daily, resolution, activity, showMarkers, showDecisions])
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
      onDateSelect(keyForBar(target))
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
  const shared = {
    fillHeight: true,
    timezone: capabilities.timezone ?? undefined,
    showLegend: false,
    hideTimeScale: false,
    rightPriceScaleWidth: 84,
    syncLeftPriceScaleWidth: 58,
    syncTimeline: timeline,
    visibleTimeRange,
    onVisibleTimeRangeChange: changeRange,
    fitTrigger,
    hoveredDate,
    onHoverDate,
    onDateSelect,
    resolution,
    showScaleControl: false,
    scaleMode,
  }
  const curve: ChartSeries[] =
    daily && equityResolution === 'day'
      ? returns
      : [
          {
            name: '已观测收益率',
            color: '#2563eb',
            data: plottedEquity.map((point) => ({
              date: equityDate(point),
              value: point.return_pct,
            })),
          },
        ]
  const windowed =
    window && window.preset !== 'all'
      ? sliceAndRebaseSeries(
          [
            {
              id: 'review',
              valueKind: 'return_percent',
              initialBase: 1,
              resolution,
              data: (equity.data?.points ?? []).map((point) => ({
                date: equityDate(point),
                value: point.return_pct,
              })),
            },
          ],
          {
            ...window,
            endSec: window.endSec + (window.resolution === 'day' && !daily ? 86399 : 0),
            resolution,
          },
        )
      : null
  const plottedDates = new Set(plottedEquity.map((point) => toEpochSec(equityDate(point))))
  if (windowed && !daily)
    curve[0] = {
      ...curve[0],
      data: windowed.series[0].data.filter((point) => plottedDates.has(toEpochSec(point.date))),
    }
  const riskSeries: ChartSeries[] = [
    {
      name: '回撤',
      color: 'var(--market-down)',
      unit: '%',
      data: windowed
        ? windowed.series[0].drawdowns.filter((point) => daily || plottedDates.has(toEpochSec(point.date)))
        : plottedEquity.map((point) => ({
            date: equityDate(point),
            value: point.drawdown_pct,
          })),
    },
    {
      name: '净仓位',
      color: '#b45309',
      priceScaleId: 'left',
      steps: true,
      precision: 4,
      data: plottedEquity.map((point) => ({
        date: equityDate(point),
        value: point.net_position ?? null,
      })),
    },
  ]

  /** 平移仅改变视口；接近已加载两侧时才读取另一页。 */
  function changeRange(range: ChartTimeRange | null) {
    onVisibleTimeRangeChange(range)
    if (!range || !bars.length || candles.isFetching) return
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

  useEffect(() => {
    if (!bars.length || firstView.current === pageKey) return
    firstView.current = pageKey
    onVisibleTimeRangeChange({
      from: chartTime(daily ? bars[0].session_date : bars[0].open_at, resolution) as Time,
      to: chartTime(daily ? bars.at(-1)!.session_date : bars.at(-1)!.close_at, resolution) as Time,
    })
  }, [bars, daily, pageKey, resolution, onVisibleTimeRangeChange])

  return (
    <div
      className="cockpit-matrix cockpit-single divide-y divide-border border border-border"
      data-testid="cockpit-matrix"
      data-cockpit="single-asset"
    >
      <div className="grid min-h-0 xl:grid-cols-12 xl:divide-x xl:divide-border">
        <div className="flex min-h-0 min-w-0 flex-col xl:col-span-8">
          <div className="cockpit-pane-header gap-1">
            <h3 className="text-xs font-medium">
              {capabilities.instrument_id} · K 线
              {capabilities.price_currency && ` · ${capabilities.price_currency}`}
            </h3>
            <div className="flex min-w-0 items-center gap-0.5 overflow-x-auto">
              {[...new Set([...PERIODS, capabilities.native_interval!])].map((value) => (
                <ChartChoice
                  key={value}
                  selected={value === interval}
                  disabled={!(capabilities.intervals ?? []).includes(value)}
                  title={
                    !(capabilities.intervals ?? []).includes(value)
                      ? `原生 ${capabilities.native_interval}，仅支持其整数倍周期`
                      : undefined
                  }
                  onClick={() => setInterval(value)}
                >
                  {value}
                </ChartChoice>
              ))}
            </div>
            <div className="flex items-center gap-1">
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
          </div>
          {candles.error ? (
            <QueryError error={candles.error} />
          ) : bars.length ? (
            <CandleChart
              bars={bars}
              markers={markerPoints}
              daily={daily}
              timeline={timeline}
              visibleTimeRange={visibleTimeRange}
              onVisibleTimeRangeChange={changeRange}
              hoveredDate={hoveredDate}
              onHoverDate={onHoverDate}
              onDateSelect={onDateSelect}
              fitTrigger={fitTrigger}
              timezone={capabilities.timezone!}
              scaleMode={scaleMode}
            />
          ) : (
            <EmptyState>{candles.isPending ? '读取同源行情…' : '该窗口没有完整 K 线'}</EmptyState>
          )}
        </div>
        <div className="flex min-h-0 min-w-0 flex-col border-t border-border xl:col-span-4 xl:border-t-0">
          <div className="cockpit-pane-header">
            <span className="text-xs font-medium">{locked ? '锁定 K 线' : 'K 线快照'}</span>
            <span className="font-mono text-xs">{active?.session_date ?? '—'}</span>
          </div>
          <div className="min-h-0 flex-1 xl:overflow-y-auto">
            {active && (
              <div className="space-y-1 px-3 py-2 text-xs">
                <div className="font-mono text-muted-foreground">
                  {active.open_at.replace('T', ' ')} → {active.close_at.replace('T', ' ')}
                </div>
                <div className="grid grid-cols-3 gap-2 font-mono tabular-nums">
                  <span>开 {formatNumber(active.open)}</span>
                  <span>高 {formatNumber(active.high)}</span>
                  <span>低 {formatNumber(active.low)}</span>
                  <span>收 {formatNumber(active.close)}</span>
                  <span className="col-span-2">量 {formatNumber(active.volume)}</span>
                </div>
              </div>
            )}
            {!capabilities.has_intraday_equity && (
              <div className="px-3 py-1 text-xs text-muted-foreground">
                {capabilities.intraday_equity_reason}
              </div>
            )}
            {candles.data?.pages.some((page) => page.incomplete_buckets > 0) && (
              <div className="px-3 py-1 text-xs text-muted-foreground">不完整的聚合柱保留为空白</div>
            )}
            <ActivitySnapshot
              data={activity}
              day={active?.open_at ?? null}
              error={candles.error}
              loading={candles.isPending}
              locked={locked}
              open={openDetails}
            />
          </div>
        </div>
      </div>
      <div className="grid min-h-0 xl:grid-cols-12 xl:divide-x xl:divide-border">
        <div className="flex min-h-0 min-w-0 flex-col xl:col-span-8">
          <div className="cockpit-pane-header">
            <h3 className="text-xs font-medium">
              {equityResolution === 'day' ? '日终累计收益率' : '已观测日内收益率'}
            </h3>
            <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
              {daily && controls}
              <ChartChoice selected={equityResolution === 'day'} onClick={() => setEquityResolution('day')}>
                日终
              </ChartChoice>
              <ChartChoice
                selected={equityResolution === 'intraday'}
                disabled={!capabilities.has_intraday_equity}
                title={capabilities.intraday_equity_reason ?? undefined}
                onClick={() => setEquityResolution('intraday')}
              >
                日内
              </ChartChoice>
            </div>
          </div>
          <div className="flex min-h-0 flex-1 flex-col px-2 py-1">
            {equity.error ? (
              <QueryError error={equity.error} />
            ) : (
              <TradingChart {...shared} minHeight={120} series={curve} percentage showVisibleEndLabel />
            )}
          </div>
        </div>
        <div className="flex min-h-0 min-w-0 flex-col border-t border-border xl:col-span-4 xl:border-t-0">
          <div className="cockpit-pane-header">
            <h4 className="text-xs font-medium">
              收益风险与成本{capabilities.currency && ` · ${capabilities.currency}`}
            </h4>
          </div>
          <div className="min-h-0 flex-1 px-3 py-1 xl:overflow-y-auto">
            <DescriptionTable
              rows={[
                ...(capabilities.has_intraday_equity
                  ? ([
                      ['日终最大回撤', formatPercent(intraday.data?.daily_max_drawdown_pct)],
                      ['已观测盘中最大回撤', formatPercent(intraday.data?.max_drawdown_pct)],
                    ] as Array<[string, string]>)
                  : []),
                ['全期间净盈亏', formatNumber(metrics?.total_net_pnl)],
                ['全期间成交额', formatNumber(metrics?.total_turnover)],
                ['全期间交易成本', formatNumber(metrics?.total_transaction_cost)],
              ]}
            />
            {intraday.error && <QueryError error={intraday.error} />}
            {intraday.data?.reason && (
              <div className="text-xs text-muted-foreground">{intraday.data.reason}</div>
            )}
          </div>
        </div>
      </div>
      <div className="grid min-h-0 xl:grid-cols-12 xl:divide-x xl:divide-border">
        <div className="flex min-h-0 min-w-0 flex-col xl:col-span-8">
          <div className="cockpit-pane-header">
            <h3 className="text-xs font-medium">仓位与回撤</h3>
            <div className="flex items-center gap-1">
              <ChartChoice selected={showPosition} onClick={() => setShowPosition(!showPosition)}>
                <span className="size-1.5 rounded-full bg-amber-700" />
                净仓位 · 左轴
              </ChartChoice>
              <ChartChoice selected={showDrawdown} onClick={() => setShowDrawdown(!showDrawdown)}>
                <span className="size-1.5 rounded-full bg-market-down" />
                回撤 · 右轴
              </ChartChoice>
            </div>
          </div>
          <div className="flex min-h-0 flex-1 flex-col px-2 py-1">
            <TradingChart
              {...shared}
              minHeight={60}
              series={riskSeries.filter((_, index) => (index === 0 ? showDrawdown : showPosition))}
            />
          </div>
        </div>
        <div className="flex min-h-0 min-w-0 flex-col border-t border-border xl:col-span-4 xl:border-t-0">
          <div className="cockpit-pane-header">
            <h4 className="text-xs font-medium">
              {equityResolution === 'day' && !daily ? '当日日终持仓' : 'K 线结束时持仓'}
              {capabilities.currency && ` · ${capabilities.currency}`}
            </h4>
          </div>
          <div className="min-h-0 flex-1 px-3 py-1 xl:overflow-y-auto">
            <DescriptionTable
              rows={[
                ['标的', capabilities.instrument_id ?? '—'],
                ['实际净数量', formatNumber(selectedEquity?.net_position)],
                ['持仓市值', formatNumber(selectedEquity?.market_value)],
                ['实际权益', formatNumber(selectedEquity?.equity)],
              ]}
            />
          </div>
        </div>
      </div>
    </div>
  )
}
