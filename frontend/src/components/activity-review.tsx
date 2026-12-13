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
  decision: '策略决策',
  order: '委托动作',
  order_update: '委托回报',
  fill: '实际成交',
  closed_trade: '闭仓记录',
}

/** 精确时刻显示统一的北京时间及 UTC 偏移，缺失时只显示交易日。 */
function formatActivityTime(at: string | null | undefined, day: string) {
  if (!at) return `${day}（仅日期）`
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
    days && days + ' 天',
    hours && hours + ' 小时',
    minutes && minutes + ' 分钟',
    seconds % 60 || !seconds ? formatNumber(seconds % 60) + ' 秒' : null,
  ]
    .filter(Boolean)
    .join(' ')
}

/** 先显示成交和原决策时间，未知理由保持缺失，处理码独立呈现。 */
function ItemRationale({ item, showSummary = true }: { item: ActivityItem; showSummary?: boolean }) {
  const decision = item.decision
  return (
    <div className="space-y-1 whitespace-normal text-xs">
      {showSummary && (
        <RationaleSummary text={decision?.summary ?? decision?.reason_code ?? '策略理由未记录'} />
      )}
      {decision && (
        <div className="font-mono text-muted-foreground">
          决策于 {formatActivityTime(decision.decision_at, decision.session_date)}
        </div>
      )}
      {item.status && <div>委托状态 · {item.status_label ?? item.status}</div>}
      {item.processing_reason && <div>处理结果 · {item.processing_reason}</div>}
      {decision?.bar_open_at && decision.bar_close_at && (
        <div className="font-mono text-muted-foreground">
          信号 K 线 {formatActivityTime(decision.bar_open_at, decision.session_date)} →{' '}
          {formatActivityTime(decision.bar_close_at, decision.session_date)}
        </div>
      )}
      {decision?.trigger_timing && (
        <div>
          触发 ·{' '}
          {
            { bar_open: '开盘判断', intrabar: '盘中触发', bar_close: '收盘确认', scheduled: '定时触发' }[
              decision.trigger_timing
            ]
          }
        </div>
      )}
      {item.execution_delay_seconds != null && (
        <div>
          决策至成交 · {duration(item.execution_delay_seconds)}
          {item.reference_price_offset != null && ` · 相对参考价 ${formatTrade(item.reference_price_offset)}`}
        </div>
      )}
      {item.time_precision === 'bar' && (
        <div className="text-muted-foreground">成交时刻采用原生 Bar 事件时钟，柱内逐笔时刻未记录</div>
      )}
      {showSummary && <RecordedInputs item={item} />}
    </div>
  )
}

function RecordedInputs({ item }: { item: ActivityItem }) {
  const decision = item.decision
  return (
    <>
      {' '}
      {decision &&
        (Object.keys(decision.context_metrics ?? {}).length > 0 ||
          Object.keys(item.recorded_metrics ?? {}).length > 0) && (
          <details>
            <summary className="cursor-pointer text-muted-foreground">当时指标与输入</summary>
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
              <div className="break-all">输入版本 · {decision.input_version ?? '未记录'}</div>
              <div>可知时刻 · {decision.available_at ?? '未记录'}</div>
            </dl>
          </details>
        )}
    </>
  )
}

/** 按决策时刻查看完整候选。跨日及跨页成交仍按原决策关联。 */
function ScorePivot({ cards }: { cards: NonNullable<ActivityResponse['scorecards']> }) {
  const [id, setId] = useState('')
  const card = cards.find((c) => c.decision_id === id) ?? cards[0]
  if (!card) return null
  const rows = Object.entries(card.scores)
  const columns = [...new Set(rows.flatMap(([, values]) => Object.keys(values)))]
  return (
    <div className="min-w-0 space-y-2 text-xs">
      <div className="flex items-center gap-3">
        <span className="font-medium">调仓打分与成交</span>
        <Select value={card.decision_id} onValueChange={(v) => setId(v ?? '')}>
          <SelectTrigger aria-label="决策时刻" className="h-8">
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
              <th className="text-left">标的</th>
              {rows.map(([symbol]) => (
                <th className="px-2" key={symbol}>
                  {symbol}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {columns.map((key) => (
              <tr className="border-t" key={key}>
                <td className="py-1 text-left">
                  {key === 'score'
                    ? '合成总分'
                    : key.includes(' · ') || key.startsWith('目标')
                      ? key
                      : '原值 · ' + key}
                </td>
                {rows.map(([symbol, values]) => (
                  <td className="px-2" key={symbol}>
                    {formatScalar(values[key] ?? null)}
                  </td>
                ))}
              </tr>
            ))}
            <tr className="border-t">
              <td className="py-2 text-left">关联成交</td>
              {rows.map(([symbol]) => (
                <td key={symbol} className="px-2">
                  {card.fills[symbol]
                    ?.map(
                      (i) =>
                        `${i.side === 'buy' ? '买' : i.side === 'sell' ? '卖' : '—'} ${i.quantity} @ ${i.price}`,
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
        <h4 className="text-xs font-medium">成交与动作</h4>
        <Button
          variant="ghost"
          size="sm"
          className="h-6 px-2 text-xs"
          onClick={() => open(locked ? (snapshot?.session_date ?? day?.slice(0, 10) ?? null) : null)}
        >
          {locked ? '当日流水' : '全部流水'}
        </Button>
      </div>
      {loading ? (
        <div className="text-xs text-muted-foreground">读取复盘记录…</div>
      ) : error ? (
        <QueryError error={error} />
      ) : snapshot ? (
        <>
          <div className="text-xs tabular-nums text-muted-foreground">
            成交 {snapshot.fill_count ?? '—'} · 委托 {snapshot.order_count ?? '—'} · 决策{' '}
            {snapshot.decision_count ?? '—'}
            {snapshot.closed_trade_count > 0 && ` · 闭仓 ${snapshot.closed_trade_count}`}
            {snapshot.account_fill_count > 0 && ` · 账户未归属成交 ${snapshot.account_fill_count}`}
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
                  {item.kind === 'order' ? '新委托' : kindLabels[item.kind]}
                </span>{' '}
                · {shortSymbol(item.instrument_id, symbols)}
                {item.side &&
                  ` · ${item.position_effect ?? (item.side === 'buy' ? '买入' : '卖出')} ${quantity(item.quantity)} @ ${formatTrade(item.price)}`}
              </div>
              {item.kind === 'fill' && item.decision && (
                <div className="text-[11px] text-muted-foreground">
                  {item.decision.session_date === item.session_date
                    ? '当日决策'
                    : item.decision.session_date + ' 决策'}{' '}
                  · 本日成交{item.time_precision === 'bar' ? '（柱级）' : ''}
                </div>
              )}
              {item.kind === 'order' && item.status === 'open' && (
                <div>待成交{item.status_scope === 'run_end' ? '（运行结束时）' : ''}</div>
              )}
              {showSummary && item.decision && (
                <RationaleSummary text={item.decision.summary ?? item.decision.reason_code ?? '未记录理由'} />
              )}
              <RecordedInputs item={item} />
              <details>
                <summary>时间与技术口径</summary>
                <div>
                  {item.instrument_id} · {item.at ?? item.session_date} · {item.time_precision ?? '原始记录'}
                </div>
                <ItemRationale item={item} showSummary={false} />
              </details>
            </div>
          ))}
        </>
      ) : (
        <div className="text-xs text-muted-foreground">
          {data?.evidence.fills?.state === 'complete'
            ? '该时点无已记录成交'
            : '当日无已知记录，成交覆盖未完整确认'}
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
  initialInstrument,
  onFocus,
  open,
  onClose,
}: {
  source: ActivitySource
  initialDay: string | null
  initialInstrument: string
  onFocus?: (symbol: string, date: string) => void
  open: boolean
  onClose: () => void
}) {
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
        header: '发生 / 记账时间（北京）',
        enableSorting: false,
        cell: ({ row }) => (
          <span className="font-mono text-xs">
            {formatActivityTime(row.original.at, row.original.session_date)}
          </span>
        ),
      },
      {
        id: 'market_at',
        header: '行情可知时间（北京）',
        cell: ({ row }) =>
          row.original.decision?.available_at ? formatBeijingTime(row.original.decision.available_at) : '—',
      },
      {
        accessorKey: 'kind',
        header: '事实',
        enableSorting: false,
        cell: ({ row }) => (
          <span>
            {kindLabels[row.original.kind]}
            {row.original.scope === 'account' ? ' · 账户未归属' : ''}
          </span>
        ),
      },
      {
        accessorKey: 'instrument_id',
        header: '标的',
        enableSorting: false,
        cell: ({ row: { original: i } }) =>
          i.instrument_id && onFocus ? (
            <ChartChoice
              onClick={() => onFocus(i.instrument_id!, i.execution_bar_open_at ?? i.at ?? i.session_date)}
            >
              {i.instrument_id}
            </ChartChoice>
          ) : (
            (i.instrument_id ?? '组合')
          ),
      },
      {
        accessorKey: 'side',
        header: '方向',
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
            {item.side === 'buy' ? '买入' : item.side === 'sell' ? '卖出' : '—'}
          </span>
        ),
      },
      ...(['quantity', 'price'] as const).map((key) => ({
        accessorKey: key,
        header: () => <div className="text-right">{key === 'quantity' ? '数量' : '价格'}</div>,
        enableSorting: false,
        cell: ({ row }: { row: { original: ActivityItem } }) => (
          <div className="text-right font-mono tabular-nums">{formatTrade(row.original[key])}</div>
        ),
      })),
      {
        id: 'rationale',
        header: '决策依据与委托结果',
        enableSorting: false,
        cell: ({ row }) => (
          <div className="min-w-40 max-w-72 whitespace-normal">
            <ItemRationale item={row.original} />
            {(row.original.order_id || row.original.client_order_id) && (
              <details className="mt-1 text-xs text-muted-foreground">
                <summary className="cursor-pointer">关联身份与动作</summary>
                <div className="break-all font-mono">
                  {row.original.action_label ?? row.original.action} ·{' '}
                  {row.original.order_id ?? row.original.client_order_id}
                </div>
                {row.original.replaces_order_id && <div>原委托 · {row.original.replaces_order_id}</div>}
              </details>
            )}
          </div>
        ),
      },
    ],
    [onFocus],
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
          <SheetTitle>决策与交易明细</SheetTitle>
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
          searchPlaceholder="标的精确代码"
          showSearch={overview.data?.scope !== 'single'}
          showViewOptions={false}
          emptyText={query.isPending ? '读取中…' : '该范围无已知记录'}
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
                仅看实际成交
              </label>
              <Select
                value={day || 'all'}
                onValueChange={(value) => selectDay(!value || value === 'all' ? '' : value)}
              >
                <SelectTrigger aria-label="复盘日期" className="h-8 w-40">
                  <SelectValue>{day || '全部日期'}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">全部日期</SelectItem>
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
                    上一活动日
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={!day || current < 0 || current >= dates.length - 1}
                    onClick={() => selectDay(dates[current + 1])}
                  >
                    下一活动日
                  </Button>
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      selectDay('')
                    }}
                  >
                    查看全部日期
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
