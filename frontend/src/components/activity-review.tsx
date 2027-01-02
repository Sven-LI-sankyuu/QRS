import { orderStatus, orderAction } from '@/lib/deployment-labels'
import { msg, useLocale, useMessages } from '@/lib/i18n'
/** 共享日期复盘：悬停读缓存摘要，明确展开后才请求可分页的原始明细。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable } from '@/components/data-table'
import { QueryError } from '@/components/domain'
import { ChartChoice } from './chart-choice'
import { Button } from '@/components/ui/button'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { formatBeijingTime, formatNumber, formatTrade, formatScalar } from '@/lib/format'
import { Checkbox } from '@/components/ui/checkbox'
import type { ActivityItem, ActivityResponse, ActivitySource } from '@/lib/activity'
import { shortSymbol, quantity } from '@/lib/review-comparison'
import { toEpochSec } from '@/lib/chart-window'

const kindLabels = {
  get decision() {
    return msg('review.strategyDecision')
  },
  get order() {
    return msg('review.orderAction')
  },
  get order_update() {
    return msg('review.orderUpdate')
  },
  get fill() {
    return msg('review.actualFills')
  },
  get closed_trade() {
    return msg('review.closedTrades')
  },
}

/** 绝对时刻以北京时间显示。服务器钟面保留源值。 */
function formatActivityTime(at: string | null | undefined, day: string, serverClock = false) {
  if (!at) return msg('review.dateOnly', { v0: day })
  if (serverClock) return at.replace('T', ' ')
  return `${formatBeijingTime(at)} +08:00`
}

/** 长理由只渲染一份正文，点击原文可展开。 */
function RationaleSummary({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false)
  return text.length > 60 ? (
    <button
      type="button"
      className={`text-left ${expanded ? '' : 'line-clamp-2'}`}
      aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}
    >
      {text}
    </button>
  ) : (
    <div>{text}</div>
  )
}

function duration(seconds: number) {
  const days = Math.floor(seconds / 86400),
    hours = Math.floor((seconds % 86400) / 3600),
    minutes = Math.floor((seconds % 3600) / 60)
  return [
    days && days + msg('review.d'),
    hours && hours + msg('review.h'),
    minutes && minutes + msg('review.min'),
    seconds % 60 || !seconds ? formatNumber(seconds % 60) + msg('review.s') : null,
  ]
    .filter(Boolean)
    .join(' ')
}

/** 先显示成交和原决策时间，未知理由保持缺失，处理码独立呈现。 */
function ItemRationale({ item, showSummary = true }: { item: ActivityItem; showSummary?: boolean }) {
  useLocale()
  const decision = item.decision
  return (
    <div className="space-y-1 whitespace-normal text-xs">
      {showSummary && (
        <RationaleSummary
          text={decision?.summary ?? decision?.reason_code ?? msg('review.strategyRationaleNotRecorded')}
        />
      )}
      {decision && (
        <div className="font-mono text-muted-foreground">
          {msg('review.decidedAt', { v0: formatActivityTime(decision.decision_at, decision.session_date) })}
        </div>
      )}
      {item.status && (
        <div>{msg('review.orderStatus', { v0: orderStatus(item.status, item.status_scope) })}</div>
      )}
      {item.processing_reason && <div>{msg('review.outcome', { v0: item.processing_reason })}</div>}
      {decision?.bar_open_at && decision.bar_close_at && (
        <div className="font-mono text-muted-foreground">
          {msg('review.signalBar', {
            v0: formatActivityTime(decision.bar_open_at, decision.session_date),
            v1: ' ',
            v2: formatActivityTime(decision.bar_close_at, decision.session_date),
          })}
        </div>
      )}
      {decision?.trigger_timing && (
        <div>
          {msg('review.trigger', { v0: ' ' })}
          {
            {
              bar_open: msg('review.atOpen'),
              intrabar: msg('review.intradayTrigger'),
              bar_close: msg('review.confirmedAtClose'),
              scheduled: msg('review.scheduledTrigger'),
            }[decision.trigger_timing]
          }
        </div>
      )}
      {item.execution_delay_seconds != null && (
        <div>
          {msg('review.decisionToFill', {
            v0: duration(item.execution_delay_seconds),
            v1:
              item.reference_price_offset != null
                ? msg('review.vsReferencePrice', { v0: formatTrade(item.reference_price_offset) })
                : '',
          })}
        </div>
      )}
      {item.time_precision === 'bar' && (
        <div className="text-muted-foreground">{msg('review.fillTimeUsesTheNativeBarEvent')}</div>
      )}
      {showSummary && <RecordedInputs item={item} />}
    </div>
  )
}

function RecordedInputs({ item }: { item: ActivityItem }) {
  useLocale()
  const decision = item.decision
  return (
    <>
      {' '}
      {decision &&
        (Object.keys(decision.context_metrics ?? {}).length > 0 ||
          Object.keys(item.recorded_metrics ?? {}).length > 0) && (
          <details>
            <summary className="cursor-pointer text-muted-foreground">
              {msg('review.recordedIndicatorsAndInputs')}
            </summary>
            <dl className="mt-1 space-y-1">
              {Object.entries({ ...decision.context_metrics, ...item.recorded_metrics }).map(
                ([key, value]) => (
                  <div key={key} className="flex justify-between gap-3">
                    <dt>{key}</dt>
                    <dd className="max-w-[70%] break-all font-mono" title={String(value ?? '—')}>
                      {formatScalar(value)}
                    </dd>
                  </div>
                ),
              )}
              <div className="break-all">
                {msg('review.inputVersion', { v0: decision.input_version ?? msg('common.notRecorded') })}
              </div>
              <div>
                {msg('review.availableAt', { v0: decision.available_at ?? msg('common.notRecorded') })}
              </div>
            </dl>
          </details>
        )}
    </>
  )
}

/** 按决策时刻查看完整候选。跨日及跨页成交仍按原决策关联。 */
function ScorePivot({ cards }: { cards: NonNullable<ActivityResponse['scorecards']> }) {
  useLocale()
  const [id, setId] = useState('')
  const card = cards.find((c) => c.decision_id === id) ?? cards[0]
  if (!card) return null
  const rows = Object.entries(card.scores)
  const labels = {
    score: msg('review.compositeScore'),
    selected: msg('review.cardSelected'),
    budget: msg('review.cardBudget'),
    component: msg('review.cardComponent'),
    weighted: msg('review.cardWeighted'),
    first_price: msg('review.cardFirstPrice'),
    last_price: msg('review.cardLastPrice'),
    position: msg('review.cardPosition'),
    quantity: msg('review.cardQuantity'),
    raw: msg('common.rawValue'),
    rank: msg('common.rank'),
    contribution: msg('review.scoreContribution'),
    weight: msg('review.factorWeight'),
    target: msg('terms.targetPosition'),
    gross_target: msg('review.targetGrossExposure'),
  }
  return (
    <div className="min-w-0 space-y-2 text-xs">
      <div className="flex items-center gap-3">
        <span className="font-medium">{msg('review.rebalanceScoresAndFills')}</span>
        <Select value={card.decision_id} onValueChange={(v) => setId(v ?? '')}>
          <SelectTrigger aria-label={msg('review.decisionTime')} className="h-8">
            <SelectValue>{formatBeijingTime(card.decision_at)}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {cards.map((c) => (
              <SelectItem key={c.decision_id} value={c.decision_id}>
                {formatBeijingTime(c.decision_at)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full whitespace-nowrap text-right [&_tr>*:first-child]:sticky [&_tr>*:first-child]:left-0 [&_tr>*:first-child]:bg-background [&_tr>*:first-child]:pr-2">
          <thead>
            <tr>
              <th className="text-left">{msg('terms.instrument')}</th>
              {rows.map(([symbol]) => (
                <th className="px-2" key={symbol}>
                  {symbol}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {card.columns.map(({ key, kind, factor }) => (
              <tr className="border-t" key={key}>
                <td className="py-1 text-left">
                  {labels[kind]}
                  {factor != null && ` · ${factor}`}
                </td>
                {rows.map(([symbol, values]) => (
                  <td className="px-2" key={symbol}>
                    {formatScalar(values[key] ?? null)}
                  </td>
                ))}
              </tr>
            ))}
            <tr className="border-t">
              <td className="py-2 text-left">{msg('review.linkedFills')}</td>
              {rows.map(([symbol]) => (
                <td key={symbol} className="px-2">
                  {card.fills[symbol]
                    ?.map(
                      (i) =>
                        `${i.side === 'buy' ? msg('review.buy') : i.side === 'sell' ? msg('review.sell') : '—'} ${i.quantity} @ ${i.price}`,
                    )
                    .join('、') || '—'}
                </td>
              ))}
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** 日期快照只消费已加载摘要，交易日归属由后端给出。 */
export function ActivitySnapshot({
  data,
  day,
  error,
  loading,
  open,
  locked = false,
  symbols = [],
}: {
  data: ActivityResponse | undefined
  day: string | null
  error: Error | null
  loading: boolean
  open: (day: string | null) => void
  locked?: boolean
  symbols?: string[]
}) {
  useLocale()
  const snapshot =
    data?.points?.find((row) => day && toEpochSec(row.date) === toEpochSec(day)) ??
    data?.days.find((row) => day?.length === 10 && row.session_date === day)
  const referenced = new Set(
    snapshot?.preview.filter((item) => item.kind !== 'decision').map((item) => item.decision_id),
  )
  const summaries = new Set<string>()
  const preview =
    snapshot?.preview
      .filter((item) => item.kind !== 'decision' || !referenced.has(item.decision_id))
      .map((item) => {
        const text = item.decision?.summary ?? item.decision?.reason_code
        const showSummary = !text || !summaries.has(text)
        if (text) summaries.add(text)
        return { item, showSummary }
      }) ?? []
  return (
    <div className="space-y-1 py-1" data-testid="activity-snapshot">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-xs font-medium">{msg('review.fillsAndActions')}</h4>
        <Button
          variant="ghost"
          size="sm"
          className="h-6 px-2 text-xs"
          onClick={() => open(locked ? (snapshot?.session_date ?? day?.slice(0, 10) ?? null) : null)}
        >
          {locked ? msg('review.dailyActivity') : msg('review.allActivity')}
        </Button>
      </div>
      {loading ? (
        <div className="text-xs text-muted-foreground">{msg('review.loadingReview')}</div>
      ) : error ? (
        <QueryError error={error} />
      ) : snapshot ? (
        <>
          <div className="text-xs tabular-nums text-muted-foreground">
            {msg('review.fillsOrdersDecisions', {
              v0: snapshot.fill_count ?? '—',
              v1: snapshot.order_count ?? '—',
              v2: ' ',
              v3: snapshot.decision_count ?? '—',
              v4:
                snapshot.closed_trade_count > 0
                  ? msg('review.closed', { v0: snapshot.closed_trade_count })
                  : '',
              v5:
                snapshot.account_fill_count > 0
                  ? msg('review.unassignedAccountFills', { v0: snapshot.account_fill_count })
                  : '',
            })}
          </div>
          {preview.map(({ item, showSummary }) => (
            <div
              key={`${item.kind}:${item.event_id}`}
              className="space-y-1 border-t border-border/50 pt-1 text-xs"
            >
              <div className="font-semibold">
                <span
                  className={
                    item.side === 'buy'
                      ? 'text-blue-600 dark:text-blue-400'
                      : item.side === 'sell'
                        ? 'text-amber-700 dark:text-amber-400'
                        : ''
                  }
                >
                  {item.kind === 'order' ? msg('review.newOrders') : kindLabels[item.kind]}
                </span>{' '}
                · {shortSymbol(item.instrument_id, symbols)}
                {item.side &&
                  ` · ${item.position_effect ?? (item.side === 'buy' ? msg('terms.buy') : msg('terms.sell'))} ${quantity(item.quantity)} @ ${formatTrade(item.price)}`}
              </div>
              {item.kind === 'fill' && item.decision && (
                <div className="text-[11px] text-muted-foreground">
                  {item.decision.session_date === item.session_date
                    ? msg('review.dailyDecisions')
                    : item.decision.session_date + msg('review.decisions')}
                  {msg('review.fillsToday', {
                    v0: ' ',
                    v1: item.time_precision === 'bar' ? msg('review.bar') : '',
                  })}
                </div>
              )}
              {item.kind === 'order' && item.status === 'open' && (
                <div>
                  {msg('review.awaitingFill', {
                    v0: item.status_scope === 'run_end' ? msg('review.atRunEnd') : '',
                  })}
                </div>
              )}
              {showSummary && item.decision && (
                <RationaleSummary
                  text={item.decision.summary ?? item.decision.reason_code ?? msg('review.reasonNotRecorded')}
                />
              )}
              <RecordedInputs item={item} />
              <details>
                <summary>{msg('review.timingAndMethodology')}</summary>
                <div>
                  {item.instrument_id} · {item.at ?? item.session_date} ·{' '}
                  {item.time_precision ?? msg('review.originalRecord')}
                </div>
                <ItemRationale item={item} showSummary={false} />
              </details>
            </div>
          ))}
        </>
      ) : (
        <div className="text-xs text-muted-foreground">
          {data?.evidence.fills?.state === 'complete'
            ? msg('review.noFillsRecordedAtThisTime')
            : msg('review.noKnownRecordsTodayFillCoverageIs')}
        </div>
      )}
      {data &&
        Object.entries(data.evidence)
          .filter(([, item]) => ['corrupt', 'archived'].includes(item.state))
          .map(([key, item]) => (
            <div key={key} role="alert" className="text-xs text-destructive">
              {item.reason}
            </div>
          ))}
    </div>
  )
}

/** 明细按日期和标的在服务端分页，源版本变化时卸载旧查询。 */
export function ActivityDetails({
  source,
  initialDay,
  serverClock = false,
  initialInstrument,
  onFocus,
  open,
  onClose,
}: {
  source: ActivitySource
  serverClock?: boolean
  initialDay: string | null
  initialInstrument: string
  onFocus?: (symbol: string, date: string) => void
  open: boolean
  onClose: () => void
}) {
  const msg = useMessages()
  const [day, setDay] = useState(initialDay?.slice(0, 10) ?? '')
  const [instrument, setInstrument] = useState(initialInstrument)
  const [fillsOnly, setFillsOnly] = useState(true)
  const [pagination, setPagination] = useState({ pageIndex: 0, pageSize: 100 })
  const overview = useQuery({
    queryKey: ['activity-dates', source.key],
    queryFn: ({ signal }) => source.read({}, signal),
    enabled: open,
    staleTime: Infinity,
  })
  const dates = overview.data?.days.map((row) => row.session_date) ?? []
  const current = dates.indexOf(day)
  const selectDay = (next: string) => {
    setDay(next)
    setPagination((old) => ({ ...old, pageIndex: 0 }))
  }
  const query = useQuery({
    queryKey: ['activity-detail', source.key, day, instrument, pagination, fillsOnly],
    queryFn: ({ signal }) =>
      source.read(
        {
          day: day || undefined,
          instrument_id: instrument || undefined,
          detail: true,
          fills_only: fillsOnly,
          cursor: pagination.pageIndex * pagination.pageSize,
          limit: pagination.pageSize,
        },
        signal,
      ),
    enabled: open,
    staleTime: Infinity,
  })
  const columns = useMemo<ColumnDef<ActivityItem>[]>(
    () => [
      {
        accessorKey: 'at',
        header: serverClock ? msg('review.eventServerTime') : msg('review.eventPostingTimeBeijing'),
        enableSorting: false,
        cell: ({ row }) => (
          <span className="font-mono text-xs">
            {formatActivityTime(row.original.at, row.original.session_date, serverClock)}
          </span>
        ),
      },
      {
        id: 'market_at',
        header: serverClock ? msg('review.quoteServerTime') : msg('review.quoteAvailableAtBeijing'),
        cell: ({ row }) =>
          row.original.decision?.available_at ? formatBeijingTime(row.original.decision.available_at) : '—',
      },
      {
        accessorKey: 'kind',
        header: msg('review.record'),
        enableSorting: false,
        cell: ({ row }) => (
          <span>
            {kindLabels[row.original.kind]}
            {row.original.scope === 'account' ? msg('review.unassignedAccountActivity') : ''}
          </span>
        ),
      },
      {
        accessorKey: 'instrument_id',
        header: msg('terms.instrument'),
        enableSorting: false,
        cell: ({ row: { original: i } }) =>
          i.instrument_id && onFocus ? (
            <ChartChoice
              onClick={() => onFocus(i.instrument_id!, i.execution_bar_open_at ?? i.at ?? i.session_date)}
            >
              {i.instrument_id}
            </ChartChoice>
          ) : (
            (i.instrument_id ?? msg('common.portfolio'))
          ),
      },
      {
        accessorKey: 'side',
        header: msg('common.side'),
        enableSorting: false,
        cell: ({ row: { original: item } }) => (
          <span
            className={
              item.side === 'buy'
                ? 'text-blue-600 dark:text-blue-400'
                : item.side === 'sell'
                  ? 'text-amber-700 dark:text-amber-400'
                  : ''
            }
          >
            {item.side === 'buy' ? msg('terms.buy') : item.side === 'sell' ? msg('terms.sell') : '—'}
          </span>
        ),
      },
      ...(['quantity', 'price'] as const).map((key) => ({
        accessorKey: key,
        header: () => (
          <div className="text-right">
            {key === 'quantity' ? msg('common.quantity') : msg('common.price')}
          </div>
        ),
        enableSorting: false,
        cell: ({ row }: { row: { original: ActivityItem } }) => (
          <div className="text-right font-mono tabular-nums">{formatTrade(row.original[key])}</div>
        ),
      })),
      {
        id: 'rationale',
        header: msg('review.decisionRationaleAndOrderOutcome'),
        enableSorting: false,
        cell: ({ row }) => (
          <div className="min-w-40 max-w-72 whitespace-normal">
            <ItemRationale item={row.original} />
            {(row.original.order_id || row.original.client_order_id) && (
              <details className="mt-1 text-xs text-muted-foreground">
                <summary className="cursor-pointer">{msg('review.linkedIdsAndActions')}</summary>
                <div className="break-all font-mono">
                  {orderAction(row.original.action)} · {row.original.order_id ?? row.original.client_order_id}
                </div>
                {row.original.replaces_order_id && (
                  <div>{msg('review.originalOrder', { v0: row.original.replaces_order_id })}</div>
                )}
              </details>
            )}
          </div>
        ),
      },
    ],
    [msg, onFocus, serverClock],
  )
  return (
    <Sheet
      open={open}
      onOpenChange={(value) => {
        if (!value) onClose()
      }}
    >
      <SheetContent
        side="right"
        aria-describedby={undefined}
        initialFocus={false}
        className="overflow-y-auto p-4 data-[side=right]:w-full data-[side=right]:sm:max-w-2xl data-[side=right]:lg:max-w-3xl"
      >
        <SheetHeader>
          <SheetTitle>{msg('review.decisionAndTradeDetails')}</SheetTitle>
        </SheetHeader>
        {query.error && <QueryError error={query.error} />}
        {query.data &&
          Object.entries(query.data.evidence)
            .filter(([key]) => key !== 'closed_trades' || query.data.evidence.fills?.state !== 'complete')
            .map(
              ([, item], index) =>
                item.reason && (
                  <p key={index} className="text-xs text-muted-foreground">
                    {item.reason}
                  </p>
                ),
            )}
        <ScorePivot cards={query.data?.scorecards ?? []} />
        <DataTable
          columns={columns}
          data={query.data?.items ?? []}
          getRowId={(item) => `${item.kind}:${item.event_id}`}
          initialPageSize={100}
          searchPlaceholder={msg('review.exactInstrumentCode')}
          showSearch={overview.data?.scope !== 'single'}
          showViewOptions={false}
          emptyText={query.isPending ? msg('review.loading') : msg('review.noKnownRecordsInThisRange')}
          toolbarFilters={
            <div className="flex flex-wrap items-center gap-2">
              <label className="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={fillsOnly}
                  onCheckedChange={(value) => {
                    setFillsOnly(Boolean(value))
                    setPagination((old) => ({ ...old, pageIndex: 0 }))
                  }}
                />
                {msg('review.fillsOnly')}
              </label>
              <Select
                value={day || 'all'}
                onValueChange={(value) => selectDay(!value || value === 'all' ? '' : value)}
              >
                <SelectTrigger aria-label={msg('review.reviewDate')} className="h-8 w-40">
                  <SelectValue>{day || msg('review.allDates')}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{msg('review.allDates')}</SelectItem>
                  {[...dates].reverse().map((date) => (
                    <SelectItem key={date} value={date}>
                      {date}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {day && (
                <>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={!day || current <= 0}
                    onClick={() => selectDay(dates[current - 1])}
                  >
                    {msg('review.previousActiveDay')}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={!day || current < 0 || current >= dates.length - 1}
                    onClick={() => selectDay(dates[current + 1])}
                  >
                    {msg('review.nextActiveDay')}
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      selectDay('')
                    }}
                  >
                    {msg('review.showAllDates')}
                  </Button>
                </>
              )}
            </div>
          }
          server={{
            total: query.data?.total ?? 0,
            pagination,
            sorting: [],
            columnFilters: [],
            globalFilter: instrument,
            onPaginationChange: setPagination,
            onSortingChange: () => {},
            onColumnFiltersChange: () => {},
            onGlobalFilterChange: (value) => {
              setInstrument(value)
              setPagination((old) => ({ ...old, pageIndex: 0 }))
            },
          }}
        />
      </SheetContent>
    </Sheet>
  )
}
