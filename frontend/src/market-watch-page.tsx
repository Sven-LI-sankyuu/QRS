import { msg, useLocale } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
import { runtimeConfig } from '@/lib/runtime-config'
import { DataIssueSheet } from '@/components/data-health'
import { Terminal } from '@/components/terminal/workbench'
import { ChartChoice } from '@/components/chart-choice'
import { ViewTabs } from '@/components/view-tabs'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
/** 读取已发布的收盘行情，市场切换与历史查询共用同一张表和走势。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { marketSessionsQuery } from '@/lib/page-queries'
import { getRouteApi, useNavigate } from '@tanstack/react-router'
import { CircleAlert, RefreshCw } from 'lucide-react'
import {
  CollapsibleSection,
  DescriptionTable,
  EmptyState,
  PageHeader,
  QueryError,
  Section,
} from '@/components/domain'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { TradingChart } from '@/components/trading-chart'
import { TimeRangeBar, type ChartScaleMode } from '@/components/time-range-bar'
import {
  inferResolution,
  resolveChartWindow,
  seriesBounds,
  sliceAndRebaseSeries,
  type ChartWindow,
} from '@/lib/chart-window'
import type { ChartTimeRange } from '@/lib/chart-sync'
import { api } from '@/lib/api'
import { formatBeijingTime, formatNumber } from '@/lib/format'
import type { MarketWatch, WatchMarket } from '@/lib/market-watch-schemas'

const route = getRouteApi('/market-watch')
const markets = {
  get cn() {
    return msg('common.chinaAShares')
  },
  get us() {
    return msg('common.usEquities')
  },
  get commodities() {
    return msg('common.commodities')
  },
} as const
const defaultSessionValue = '__default__'
const colors = ['#3b82f6', '#d97706', '#0d9488', '#8b5cf6', '#ef4444', '#6366f1']
type Quote = MarketWatch['items'][number]
const name = (item: Quote) => (item.relationship === 'investable_proxy' ? item.name + ' ETF' : item.name)
const percent = (value: number) => `${value > 0 ? '+' : ''}${formatNumber(value, 2)}%`
function Change({ value }: { value: number }) {
  return (
    <span className={value > 0 ? 'text-market-up' : value < 0 ? 'text-market-down' : undefined}>
      {percent(value)}
    </span>
  )
}
function price(value: number, item: Quote) {
  return value.toLocaleString(localeTag(), {
    minimumFractionDigits: item.price_precision,
    maximumFractionDigits: item.price_precision,
  })
}

function ClosingQuotes({ view }: { view: MarketWatch }) {
  useLocale()
  const [selectedWindow, setSelectedWindow] = useState<ChartWindow | null>(null)
  const [scaleMode, setScaleMode] = useState<ChartScaleMode>('linear')
  const [visibleTimeRange, setVisibleTimeRange] = useState<ChartTimeRange | null>(null)
  const [fitTrigger, setFitTrigger] = useState(0)
  const fullSeries = useMemo(
    () =>
      view.items.map((item, i) => ({
        id: item.benchmark_id,
        name: name(item),
        color: colors[i % colors.length],
        data: view.history
          .filter((point) => point.benchmark_id === item.benchmark_id)
          .map((point) => ({ date: point.at, value: point.value })),
      })),
    [view.items, view.history],
  )
  const dates = useMemo(
    () => [...new Set(fullSeries.flatMap((line) => line.data.map((point) => point.date)))].sort(),
    [fullSeries],
  )
  const resolution = inferResolution(dates, 'day')
  const window = useMemo(
    () => resolveChartWindow(selectedWindow, dates, 'market', 'live_anchored', resolution),
    [selectedWindow, dates, resolution],
  )
  const windowed = useMemo(
    () =>
      window
        ? sliceAndRebaseSeries(
            fullSeries.map((line) => ({
              id: line.id,
              data: line.data,
              valueKind: 'return_percent' as const,
            })),
            window,
          )
        : null,
    [fullSeries, window],
  )
  const series = fullSeries.map((line, index) => ({
    ...line,
    data: windowed?.series[index].data ?? [],
  }))
  return (
    <div className="space-y-7">
      <TimeRangeBar
        bounds={seriesBounds(dates)}
        window={window}
        context="market"
        mode="live_anchored"
        resolution={resolution}
        scaleMode={scaleMode}
        onScaleModeChange={setScaleMode}
        zoomed={visibleTimeRange !== null}
        onResetView={() => {
          setVisibleTimeRange(null)
          setFitTrigger((value) => value + 1)
        }}
        onChange={(value) => {
          setSelectedWindow(value)
          setVisibleTimeRange(null)
          setFitTrigger((value) => value + 1)
        }}
      />
      <Table aria-label={msg('data.closingQuotes')}>
        <TableHeader>
          <TableRow>
            <TableHead>{view.presentation.quote_label}</TableHead>
            <TableHead className="text-right">{msg('data.close')}</TableHead>
            <TableHead className="text-right">{msg('data.dailyChange')}</TableHead>
            <TableHead className="text-right">{msg('common.periodChange')}</TableHead>
            <TableHead className="hidden text-right sm:table-cell" title={view.previous_session}>
              {msg('common.previousClose')}
            </TableHead>
            {view.presentation.show_adjusted_return && (
              <TableHead className="hidden text-right sm:table-cell">
                {msg('data.adjustedDailyReturn')}
              </TableHead>
            )}
          </TableRow>
        </TableHeader>
        <TableBody>
          {view.items.map((item) => (
            <TableRow key={item.benchmark_id}>
              <TableCell title={item.instrument_name}>
                <div className="font-medium">{name(item)}</div>
                <div className="text-xs text-muted-foreground">
                  {item.code} · {item.quote_unit}
                </div>
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {price(item.close, item)}
                <div className="text-xs text-muted-foreground sm:hidden">
                  {msg('data.prevClose', { v0: price(item.previous_close, item) })}
                </div>
              </TableCell>
              <TableCell className="text-right font-mono font-medium tabular-nums">
                <Change value={item.price_change_percent} />
                {item.relationship === 'investable_proxy' && (
                  <div className="text-xs font-normal text-muted-foreground sm:hidden">
                    {msg('data.adjusted')} <Change value={item.change_percent} />
                  </div>
                )}
              </TableCell>
              <TableCell className="text-right font-mono tabular-nums">
                {windowed?.series.find((line) => line.id === item.benchmark_id)?.totalReturnPercent ==
                null ? (
                  '—'
                ) : (
                  <Change
                    value={
                      windowed!.series.find((line) => line.id === item.benchmark_id)!.totalReturnPercent!
                    }
                  />
                )}
              </TableCell>
              <TableCell className="hidden text-right tabular-nums sm:table-cell">
                {price(item.previous_close, item)}
              </TableCell>
              {view.presentation.show_adjusted_return && (
                <TableCell className="hidden text-right font-mono tabular-nums sm:table-cell">
                  <Change value={item.change_percent} />
                </TableCell>
              )}
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Section title={view.presentation.trend_label}>
        <TradingChart
          series={series}
          percentage
          height={320}
          resolution={resolution}
          scaleMode={scaleMode}
          showScaleControl={false}
          visibleTimeRange={visibleTimeRange}
          onVisibleTimeRangeChange={setVisibleTimeRange}
          fitTrigger={fitTrigger}
        />
      </Section>
    </div>
  )
}

function MarketPanel({ market, dataset, source }: { market: WatchMarket; dataset?: string; source?: string }) {
  useLocale()
  const navigate = useNavigate({ from: '/market-watch' })
  const [chosen, setChosen] = useState('')
  const sessions = useQuery({
    ...marketSessionsQuery(market, dataset, source),
    refetchInterval: 60_000,
  })
  const latest = sessions.data?.target_session ?? ''
  const day = chosen || sessions.data?.default_session || ''
  const sessionOptions = [
    {
      value: defaultSessionValue,
      label: latest
        ? msg('data.default') + (sessions.data?.default_session ?? msg('common.unpublished'))
        : msg('data.closingDate'),
    },
    ...(sessions.data?.sessions ?? []).map((value) => ({ value, label: value })),
  ]
  const available = sessions.data?.sessions.includes(day) ?? false
  const quote = useQuery({
    queryKey: ['market-watch', market, day, dataset, source],
    queryFn: ({ signal }) => api.marketWatch(market, day, signal, { dataset, source }),
    enabled: available,
    refetchInterval: available ? 60_000 : false,
  })
  const fetching = sessions.isFetching || quote.isFetching
  const pipeline = sessions.data?.pipeline
  const lastRun = pipeline?.last_run
  const view = available ? quote.data : undefined
  const lastPublished = sessions.data?.last_published_session
  const readError = sessions.error ?? quote.error
  const label = readError ? msg('data.pageLoadFailed') : fetching ? msg('data.loading') : msg('data.loaded')
  return (
    <>
      <PageHeader
        title={msg('terms.marketWatch')}
        actions={
          <div className="flex items-center">
            {!dataset && !source && <DataIssueSheet key={market} market={market} />}
            <ChartChoice onClick={() => void navigate({ search: {} })}>{msg('terminal.title')}</ChartChoice>
            <span
              role="status"
              title={label}
              aria-label={label}
              className="flex size-8 items-center justify-center"
            >
              {readError ? (
                <CircleAlert className="size-4 text-destructive" />
              ) : (
                <RefreshCw className={`size-4 text-muted-foreground ${fetching ? 'animate-spin' : ''}`} />
              )}
            </span>
          </div>
        }
      />
      <div className="mb-5 flex flex-wrap items-center justify-between gap-3">
        <ViewTabs
          value={market}
          label={msg('common.market')}
          onChange={(value) => {
            void navigate({ search: { market: value as WatchMarket } })
          }}
          options={Object.entries(markets).map(([value, label]) => ({ value, label }))}
        />
        <Select
          value={chosen || defaultSessionValue}
          items={sessionOptions}
          onValueChange={(value) => {
            const selectedValue = String(value ?? '')
            setChosen(selectedValue === defaultSessionValue ? '' : selectedValue)
          }}
        >
          <SelectTrigger
            aria-label={msg('data.closingDate')}
            className="h-8 min-w-40 rounded-md border bg-background px-2 text-sm tabular-nums"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {sessionOptions.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <QueryError error={readError} />
      {view ? (
        <ClosingQuotes key={market + day} view={view} />
      ) : (
        !readError && (
          <EmptyState>
            {sessions.isPending || quote.isFetching
              ? msg('data.loadingClosingQuotes')
              : msg('data.closingQuotesForNotPublished', { v0: day })}
          </EmptyState>
        )
      )}
      {sessions.data && (
        <div data-slot="market-details" className="mt-7">
          <CollapsibleSection title={msg('data.quoteDetails')}>
            <div className="space-y-6">
              {view && (
                <Section title={msg('data.quoteSource')} className="border-t-0 pt-0">
                  <DescriptionTable
                    columns={2}
                    rows={[
                      [
                        msg('data.provider'),
                        view.source.upstream_source_id === 'yahoo_finance'
                          ? 'Yahoo Finance'
                          : view.source.upstream_source_id,
                      ],
                      [msg('terms.dataRevision'), view.source.revision],
                      [msg('data.collectedBeijing'), formatBeijingTime(view.source.collected_at)],
                      [msg('data.previousTradingDay'), view.previous_session],
                    ]}
                  />
                </Section>
              )}
              {view && (view.summary || view.coverage.length > 0) && (
                <Section title={msg('data.closingSummary')}>
                  <div className="space-y-2 text-sm">
                    {view.summary && <p>{view.summary}</p>}
                    {view.coverage.map((text) => (
                      <p key={text} className="text-muted-foreground">
                        {text}
                      </p>
                    ))}
                  </div>
                </Section>
              )}
              <Section title={msg('data.dataUpdateStatus')} className={view ? undefined : 'border-t-0 pt-0'}>
                <DescriptionTable
                  columns={2}
                  rows={[
                    [msg('data.dataThrough'), lastPublished ?? msg('data.noneYet')],
                    [msg('data.targetTradingDay'), latest],
                    [
                      msg('data.tradingDaysBehind'),
                      <span
                        className={
                          pipeline?.freshness === 'lagging' ? 'text-amber-700 dark:text-amber-400' : undefined
                        }
                      >
                        {pipeline?.lag_sessions == null
                          ? msg('data.unverified2')
                          : msg('data.tradingDays', { count: pipeline.lag_sessions })}
                      </span>,
                    ],
                    [
                      msg('data.schedulerStatus'),
                      pipeline
                        ? pipeline.scheduler_status === 'running'
                          ? msg('common.running')
                          : msg('data.stopped')
                        : msg('data.noSchedulerRecords'),
                    ],
                    [
                      msg('data.lastAttemptBeijing'),
                      lastRun
                        ? formatBeijingTime(lastRun.finished_at ?? lastRun.started_at)
                        : msg('data.noAttempts'),
                    ],
                    [
                      msg('data.outcome'),
                      lastRun
                        ? (lastRun.error_summary ??
                          {
                            running: msg('common.running'),
                            succeeded: msg('data.succeeded'),
                            failed: msg('common.failed'),
                            superseded: msg('data.superseded'),
                          }[lastRun.state])
                        : msg('data.noAttempts'),
                    ],
                    [
                      msg('data.nextRetryBeijing'),
                      lastRun?.next_retry_at ? formatBeijingTime(lastRun.next_retry_at) : '—',
                    ],
                  ]}
                />
              </Section>
            </div>
          </CollapsibleSection>
        </div>
      )}
    </>
  )
}

export function MarketWatchPage() {
  useLocale()
  const { market, layout, symbol, dataset, source } = route.useSearch()
  const config = runtimeConfig()
  if ((dataset || source) && !market) return <EmptyState>{msg('terminal.linkConflict')}</EmptyState>
  if (!config.allow_review) return <EmptyState>{msg('common.unpublished')}</EmptyState>
  if (
    layout !== undefined &&
    (market || !config.allow_writes || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(layout))
  )
    return <EmptyState>{msg('terminal.linkConflict')}</EmptyState>
  if (symbol !== undefined && (!symbol || market || layout !== undefined))
    return <EmptyState>{msg('guide.invalidSymbol')}</EmptyState>
  if (!market) return <Terminal key={layout} pin={layout} symbol={symbol} />
  return <MarketPanel key={`${market}:${dataset ?? ''}:${source ?? ''}`} market={market} dataset={dataset} source={source} />
}
