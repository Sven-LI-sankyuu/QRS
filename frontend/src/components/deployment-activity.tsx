import { msg, useLocale } from '@/lib/i18n'
/** 部署活动、候选与报告在用户展开后读取，同一观察版本贯穿明细。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import {
  DescriptionTable,
  EmptyState,
  MetricStrip,
  QueryError,
  Section,
  StatusBadge,
} from '@/components/domain'
import { ViewTabs } from '@/components/view-tabs'
import { DataTable } from '@/components/data-table'
import { TradingReportContent } from '@/components/trading-report'
import { TradingChart } from '@/components/trading-chart'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { api } from '@/lib/api'
import { useDeploymentQuery } from '@/lib/deployment-query'
import { formatBeijingTime, formatNumber, formatScalar, humanLabel } from '@/lib/format'
import type { BrokerCandidate, BrokerEvent, BrokerView, NotificationDelivery } from '@/lib/deployment-schemas'
export function Events({ view }: { view: BrokerView }) {
  useLocale()
  const [cursor, setCursor] = useState(0)
  const [activeTab, setActiveTab] = useState('decisions')
  const [pinned, setPinned] = useState<number>()
  const [selected, setSelected] = useState<BrokerEvent>()
  const revision = pinned ?? view.source_sequence
  const query = useDeploymentQuery(
    ['deployment-events', view.deployment_id!, cursor],
    pinned ?? view.history_version ?? revision,
    (signal) => api.tradingEvents(view.deployment_id!, undefined, cursor, revision, signal),
  )
  const columns: ColumnDef<BrokerEvent>[] = [
    { accessorKey: 'recorded_at', header: msg('deployment.time') },
    { accessorKey: 'symbol', header: msg('terms.instrument') },
    { accessorKey: 'kind', header: msg('deployment.eventType') },
    { accessorKey: 'reason', header: msg('deployment.reasonOrOutcome') },
    { accessorKey: 'source_run_id', header: msg('deployment.releaseSource') },
    { accessorKey: 'source_sequence', header: msg('deployment.eventNumber') },
  ]
  return (
    <>
      {query.data?.execution && (
        <ViewTabs
          value={activeTab}
          onChange={setActiveTab}
          label={msg('deployment.strategyActivity')}
          options={[
            { value: 'decisions', label: msg('deployment.decisionEvents') },
            { value: 'orders', label: msg('deployment.orderRecords') },
            { value: 'executions', label: msg('deployment.brokerFills') },
          ]}
        />
      )}
      {activeTab === 'decisions' && (
        <>
          <DataTable columns={columns} data={query.data?.rows ?? []} onRowClick={setSelected} />
          <div className="mt-3 flex flex-wrap items-center justify-between gap-3 border-t pt-3">
            <span className="text-xs text-muted-foreground">
              {msg('deployment.totalPage', { v0: query.data?.total ?? 0, v1: Math.floor(cursor / 100) + 1 })}
            </span>
            <div className="flex gap-2">
              <Button
                variant="outline"
                disabled={!cursor}
                onClick={() => setCursor(Math.max(0, cursor - 100))}
              >
                {msg('common.previousPage')}
              </Button>
              <Button
                variant="outline"
                disabled={query.data?.next_cursor == null}
                onClick={() => {
                  setPinned(query.data!.source_sequence)
                  setCursor(query.data!.next_cursor!)
                }}
              >
                {msg('common.nextPage')}
              </Button>
              <Button
                variant="ghost"
                disabled={pinned == null}
                onClick={() => {
                  setPinned(undefined)
                  setCursor(0)
                }}
              >
                {msg('deployment.viewLatest')}
              </Button>
            </div>
          </div>
        </>
      )}
      <QueryError error={query.error} />
      {query.data?.execution && (
        <div className="mt-4">
          {activeTab === 'orders' && (
            <DataTable
              columns={[
                { accessorKey: 'instrument_id', header: msg('terms.instrument') },
                { accessorKey: 'purpose', header: msg('deployment.purpose') },
                { accessorKey: 'side', header: msg('common.side') },
                { accessorKey: 'quantity', header: msg('common.quantity') },
                { accessorKey: 'submitted', header: msg('deployment.submitted') },
                { accessorKey: 'status', header: msg('deployment.brokerStatus') },
              ]}
              data={query.data.execution.orders}
            />
          )}
          {activeTab === 'executions' && (
            <DataTable
              columns={[
                { accessorKey: 'broker_at', header: msg('deployment.fillTime') },
                { accessorKey: 'con_id', header: msg('deployment.contractId') },
                { accessorKey: 'side', header: msg('common.side') },
                { accessorKey: 'quantity', header: msg('deployment.filledQuantity') },
                { accessorKey: 'price', header: msg('deployment.fillPrice') },
                { accessorKey: 'currency', header: msg('common.currency') },
              ]}
              data={query.data.execution.executions}
            />
          )}
        </div>
      )}
      <Sheet
        open={!!selected}
        onOpenChange={(open) => {
          if (!open) setSelected(undefined)
        }}
      >
        <SheetContent className="overflow-auto sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>{msg('deployment.eventEvidence')}</SheetTitle>
          </SheetHeader>
          {selected && (
            <div className="p-5">
              <DescriptionTable
                rows={Object.entries({
                  recorded_at: msg('deployment.recordedAt'),
                  decision_at: msg('deployment.decisionTime'),
                  symbol: msg('terms.instrument'),
                  kind: msg('deployment.eventType'),
                  reason: msg('common.reason'),
                  source_run_id: msg('common.executionSource'),
                  source_sequence: msg('deployment.eventNumber'),
                  instrument_id: msg('deployment.instrumentId'),
                  session_date: msg('terms.tradingDay'),
                  rank: msg('common.rank'),
                  price: msg('common.price'),
                  previous_close: msg('common.previousClose'),
                  change_percent: msg('deployment.change'),
                  observed: msg('deployment.actualObservation'),
                  price_at: msg('deployment.quoteTime'),
                })
                  .filter(([key]) => selected[key as keyof typeof selected] !== undefined)
                  .map(([key, label]) => [label, formatScalar(selected[key as keyof typeof selected])])}
              />
            </div>
          )}
        </SheetContent>
      </Sheet>
    </>
  )
}

export function Candidates({ view }: { view: BrokerView }) {
  useLocale()
  const candidates = useDeploymentQuery(
    ['deployment-candidates', view.deployment_id!],
    view.history_version ?? view.source_sequence,
    (signal) =>
      api.deploymentCandidates(view.deployment_id!, view.history_version ?? view.source_sequence, signal),
  )
  const market = candidates.data?.market
  const [selected, setSelected] = useState<BrokerCandidate>()
  const query = useDeploymentQuery(
    ['deployment-prices', view.deployment_id!, selected?.instrument_id ?? ''],
    view.history_version ?? view.source_sequence,
    (signal) =>
      api.tradingPrices(
        view.deployment_id!,
        selected!.session_date,
        selected!.instrument_id,
        view.source_sequence,
        signal,
      ),
    !!selected,
  )
  const columns: ColumnDef<BrokerCandidate>[] = [
    { accessorKey: 'symbol', header: msg('terms.instrument') },
    {
      accessorKey: 'rank',
      header: () => <div className="text-right">{msg('common.rank')}</div>,
      cell: ({ row }) => <div className="text-right font-mono tabular-nums">{row.original.rank ?? '—'}</div>,
    },
    {
      accessorKey: 'observed',
      header: msg('deployment.actualObservation'),
      cell: ({ row }) => (row.original.observed ? msg('common.yes') : msg('common.no')),
    },
    {
      accessorKey: 'price',
      header: () => <div className="text-right">{msg('common.price')}</div>,
      cell: ({ row }) => (
        <div className="text-right font-mono tabular-nums">{formatNumber(row.original.price)}</div>
      ),
    },
    {
      accessorKey: 'change_percent',
      header: () => <div className="text-right">{msg('deployment.changeVsPreviousClose')}</div>,
      cell: ({ row }) => {
        const value = row.original.change_percent
        return (
          <div
            className={`text-right font-mono tabular-nums ${
              value != null && value > 0
                ? 'text-market-up'
                : value != null && value < 0
                  ? 'text-market-down'
                  : ''
            }`}
          >
            {value != null && value > 0 ? '+' : ''}
            {formatNumber(value)}
          </div>
        )
      },
    },
    { accessorKey: 'price_at', header: msg('deployment.quotedAt') },
  ]
  const series = useMemo(
    () => [
      {
        name: selected?.symbol ?? '',
        color: '#2563eb',
        data: (query.data?.rows ?? []).map((row) => ({ date: row.at!, value: row.price ?? null })),
      },
    ],
    [query.data, selected?.symbol],
  )
  return (
    <>
      {market && (
        <MetricStrip
          items={[
            { label: msg('deployment.marketDate'), value: market.session_date },
            {
              label: msg('deployment.shareShowingStrength'),
              value: formatNumber(market.strong_breadth * 100) + '%',
            },
            {
              label: msg('deployment.strongValidInstruments'),
              value: `${market.strong_count} / ${market.eligible_count}`,
            },
            {
              label: msg('deployment.openingPositions'),
              value: market.allow_new_entries ? msg('deployment.allowed') : msg('deployment.prohibited'),
            },
            { label: msg('deployment.riskMultiplier'), value: market.risk_multiplier },
            {
              label: msg('deployment.marketDefinition'),
              value: <span className="text-xs font-normal">{market.definition}</span>,
            },
          ]}
        />
      )}
      <QueryError error={candidates.error} />
      <DataTable columns={columns} data={candidates.data?.rows ?? []} onRowClick={setSelected} />
      <Sheet
        open={!!selected}
        onOpenChange={(open) => {
          if (!open) setSelected(undefined)
        }}
      >
        <SheetContent className="overflow-auto sm:max-w-3xl">
          <SheetHeader>
            <SheetTitle>{selected?.symbol}</SheetTitle>
          </SheetHeader>
          <div className="p-5">
            <QueryError error={query.error} />
            {query.data?.rows.length ? (
              <TradingChart intraday series={series} />
            ) : (
              <EmptyState>{msg('deployment.noMatchingLocalMinuteRecords')}</EmptyState>
            )}
            {selected && (
              <DescriptionTable
                rows={Object.entries({
                  recorded_at: msg('deployment.recordedAt'),
                  decision_at: msg('deployment.decisionTime'),
                  symbol: msg('terms.instrument'),
                  kind: msg('deployment.eventType'),
                  reason: msg('common.reason'),
                  source_run_id: msg('common.executionSource'),
                  source_sequence: msg('deployment.eventNumber'),
                  instrument_id: msg('deployment.instrumentId'),
                  session_date: msg('terms.tradingDay'),
                  rank: msg('common.rank'),
                  price: msg('common.price'),
                  previous_close: msg('common.previousClose'),
                  change_percent: msg('deployment.change'),
                  observed: msg('deployment.actualObservation'),
                  price_at: msg('deployment.quoteTime'),
                })
                  .filter(([key]) => selected[key as keyof typeof selected] !== undefined)
                  .map(([key, label]) => [label, formatScalar(selected[key as keyof typeof selected])])}
              />
            )}
          </div>
        </SheetContent>
      </Sheet>
    </>
  )
}

const currentReportValue = '__default__'

/** 人工核对入口生成明确的命令；网页保持只读，不直接确认或重新发送消息。 */
function DeliveryReview({ delivery }: { delivery: NotificationDelivery }) {
  useLocale()
  const [reviewer, setReviewer] = useState('')
  const [error, setError] = useState<Error | null>(null)
  const quotedReviewer = `'${reviewer.trim().replaceAll("'", "'\\''")}'`
  const acknowledge = `qrs notifications ack ${delivery.delivery_id} --by ${quotedReviewer}`
  const retry = `qrs notifications retry ${delivery.delivery_id}`
  const copy = async (command: string) => {
    try {
      await navigator.clipboard.writeText(command)
      setError(null)
    } catch (cause) {
      setError(cause instanceof Error ? cause : new Error(String(cause)))
    }
  }
  return (
    <div className="space-y-4 p-5">
      <DescriptionTable
        rows={[
          [msg('deployment.deliveryResult'), humanLabel(delivery.state)],
          [msg('common.content'), delivery.summary],
          [msg('deployment.deliveryId'), delivery.delivery_id],
          [msg('deployment.transferHistory'), delivery.error_type ?? '—'],
          [msg('deployment.automaticResend'), msg('deployment.disabled')],
        ]}
      />
      <Input
        aria-label={msg('deployment.reviewer')}
        placeholder={msg('deployment.reviewer')}
        value={reviewer}
        onChange={(event) => setReviewer(event.target.value)}
      />
      <code className="block break-all rounded border bg-muted/40 px-3 py-2 font-mono text-xs">
        {acknowledge}
      </code>
      <Button disabled={!reviewer.trim()} onClick={() => void copy(acknowledge)}>
        {msg('deployment.copyManualConfirmationCommand')}
      </Button>
      <code className="block break-all rounded border bg-muted/40 px-3 py-2 font-mono text-xs">{retry}</code>
      <Button variant="outline" onClick={() => void copy(retry)}>
        {msg('deployment.copyManualResendCommand')}
      </Button>
      <QueryError error={error} />
    </div>
  )
}

export function Reports({ view }: { view: BrokerView }) {
  useLocale()
  const [selected, setSelected] = useState('')
  const [cursor, setCursor] = useState(0)
  const [review, setReview] = useState<NotificationDelivery>()
  const reports = useQuery({
    queryKey: ['deployment-reports', view.deployment_id],
    queryFn: ({ signal }) => api.deploymentReports(view.deployment_id!, signal),
    refetchInterval: 30_000,
  })
  const preview = useDeploymentQuery(
    ['deployment-preview', view.deployment_id!],
    view.history_version ?? view.source_sequence,
    (signal) => api.deploymentReportPreview(view.deployment_id!, view.source_sequence, signal),
    !selected,
  )
  const deliveries = useQuery({
    queryKey: ['deployment-deliveries', view.deployment_id, cursor],
    queryFn: ({ signal }) => api.notifications(signal, cursor, view.deployment_id),
    refetchInterval: 30_000,
  })
  const pipeline = deliveries.data?.pipeline
  const report = selected ? reports.data?.find((row) => row.report_id === selected) : preview.data
  const reportOptions = [
    { value: currentReportValue, label: msg('deployment.currentSummary') },
    ...(reports.data ?? []).map((row) => ({ value: row.report_id, label: row.title })),
  ]
  return (
    <>
      <div className="flex flex-wrap items-start gap-3 border-b pb-3">
        <Select
          value={selected || currentReportValue}
          items={reportOptions}
          onValueChange={(value) => setSelected(value === currentReportValue ? '' : String(value ?? ''))}
        >
          <SelectTrigger aria-label={msg('deployment.report')} className="min-w-40 max-w-full">
            <SelectValue placeholder={msg('deployment.currentSummary')} />
          </SelectTrigger>
          <SelectContent>
            {reportOptions.map((option) => (
              <SelectItem key={option.value} value={option.value}>
                {option.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {report && (
          <details className="min-w-0 flex-1 py-1 text-sm">
            <summary className="cursor-pointer font-medium">{report.title}</summary>
            <TradingReportContent report={report} />
          </details>
        )}
      </div>
      <Section title={msg('deployment.alertDelivery')}>
        {pipeline && (
          <DescriptionTable
            columns={2}
            rows={[
              [
                msg('deployment.notificationSubscriptions'),
                pipeline.enabled ? msg('terms.active') : msg('common.disabled'),
              ],
              [msg('deployment.notificationStatus'), humanLabel(pipeline.status)],
              [
                msg('deployment.eventProduction'),
                humanLabel(String(pipeline.source?.state ?? msg('deployment.noHeartbeatYet'))),
              ],
              [
                msg('deployment.deliveryService'),
                humanLabel(String(pipeline.sender?.state ?? msg('deployment.noHeartbeatYet'))),
              ],
              [
                msg('deployment.sourceUpdatedBeijing'),
                typeof pipeline.source?.updated_at === 'string'
                  ? formatBeijingTime(pipeline.source.updated_at)
                  : '—',
              ],
              [
                msg('deployment.senderUpdatedBeijing'),
                typeof pipeline.sender?.updated_at === 'string'
                  ? formatBeijingTime(pipeline.sender.updated_at)
                  : '—',
              ],
              [msg('deployment.pendingDelivery'), formatNumber(pipeline.current_counts?.pending ?? 0, 0)],
              [
                msg('deployment.failedUnknown'),
                `${pipeline.current_counts?.failed ?? 0} / ${pipeline.current_counts?.unknown ?? 0}`,
              ],
              [
                msg('deployment.expiredDelivery'),
                formatNumber(pipeline.current_counts?.expired ?? 0, 0),
              ],
              [
                msg('deployment.cancelledDelivery'),
                `${pipeline.current_counts?.cancelled ?? 0} / ${pipeline.current_counts?.lifecycle_cancelled ?? 0}`,
              ],
              [
                msg('deployment.pastUnknownReceipts'),
                formatNumber(pipeline.historical_counts?.unknown ?? 0, 0),
              ],
              [
                msg('deployment.unmatchedChannels'),
                formatNumber(pipeline.disposition_counts?.unmatched ?? 0, 0),
              ],
              ...(pipeline.source?.extension && typeof pipeline.source.extension === 'object'
                ? [
                    [msg('deployment.workspaceSummary'), formatScalar(pipeline.source.extension)] as [
                      string,
                      string,
                    ],
                  ]
                : []),
              ...(pipeline.configuration_error
                ? [[msg('deployment.configurationError'), pipeline.configuration_error] as [string, string]]
                : []),
            ]}
          />
        )}
        <QueryError error={deliveries.error} />
        <DataTable
          columns={[
            {
              accessorKey: 'title',
              header: msg('common.event'),
              cell: ({ row }) => (
                <div className="max-w-md whitespace-normal">
                  <div>{row.original.title}</div>
                  <div className="text-xs text-muted-foreground">{row.original.summary}</div>
                </div>
              ),
            },
            {
              accessorKey: 'category',
              header: msg('common.type'),
              cell: ({ row }) => humanLabel(row.original.category),
            },
            {
              accessorKey: 'state',
              header: msg('deployment.deliveryResult'),
              cell: ({ row }) => <StatusBadge status={row.original.outcome ?? row.original.state} />,
            },
            {
              accessorKey: 'attempt_count',
              header: msg('deployment.attempts'),
              cell: ({ row }) => <span className="font-mono tabular-nums">{row.original.attempt_count}</span>,
            },
            { accessorKey: 'updated_at', header: msg('deployment.updated') },
            { accessorKey: 'error_type', header: msg('deployment.failureDetails') },
            {
              id: 'review',
              header: msg('deployment.reconcile'),
              cell: ({ row }) =>
                row.original.legacy ? (
                  msg('deployment.archive')
                ) : row.original.state === 'unknown' ? (
                  <Button variant="outline" size="sm" onClick={() => setReview(row.original)}>
                    {msg('deployment.manualReview')}
                  </Button>
                ) : (
                  (row.original.ack_by ?? '—')
                ),
            },
          ]}
          data={deliveries.data?.rows ?? []}
        />
        <div className="mt-3 flex gap-3">
          <Button variant="outline" disabled={!cursor} onClick={() => setCursor(Math.max(0, cursor - 50))}>
            {msg('common.previousPage')}
          </Button>
          <Button
            variant="outline"
            disabled={deliveries.data?.next_cursor == null}
            onClick={() => setCursor(deliveries.data!.next_cursor!)}
          >
            {msg('common.nextPage')}
          </Button>
        </div>
      </Section>
      <Sheet
        open={!!review}
        onOpenChange={(open) => {
          if (!open) setReview(undefined)
        }}
      >
        <SheetContent className="overflow-auto sm:max-w-2xl">
          <SheetHeader>
            <SheetTitle>{review?.title}</SheetTitle>
          </SheetHeader>
          {review && <DeliveryReview key={review.delivery_id} delivery={review} />}
        </SheetContent>
      </Sheet>
      <QueryError error={reports.error ?? preview.error ?? deliveries.error} />
    </>
  )
}
