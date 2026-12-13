import { msg, useMessages } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
/** 数据页首屏只列稳定数据源，来源快照、能力和运行记录放在次级视图。 */
import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { LoadingState, QueryError, Section } from '@/components/domain'
import { DataFeedDrawer } from '@/components/data-feed-drawer'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { api } from '@/lib/api'
import type { DataFeed } from '@/lib/data-feed-schemas'
import { formatBeijingTime } from '@/lib/format'

const stateLabels = {
  get idle() {
    return msg('data.idle')
  },
  get missing() {
    return msg('data.noData')
  },
  get fresh() {
    return msg('data.current')
  },
  get lagging() {
    return msg('common.delayed')
  },
  get failed() {
    return msg('common.updateFailed')
  },
  get running() {
    return msg('data.updating')
  },
  get incomplete() {
    return msg('data.awaitingContinuation')
  },
}
const kindLabels: Record<string, string> = {
  get crypto_bars() {
    return msg('data.cryptoTrades')
  },
  get mark_price_bars() {
    return msg('data.perpetualMarkPrice')
  },
  get funding_rate() {
    return msg('data.settledFundingRate')
  },
  get equity_bars() {
    return msg('data.equityQuotes')
  },
  get commodity_bars() {
    return msg('data.commodityQuotes')
  },
  get benchmark_series() {
    return msg('data.coreBenchmarks')
  },
  get macro_series() {
    return msg('data.macroSeries')
  },
  get industry_classification() {
    return msg('data.sectorClassification')
  },
  get financial_facts() {
    return msg('data.financialRecords')
  },
  get security_master() {
    return msg('data.securityMaster')
  },
  get option_chain_snapshot() {
    return msg('data.optionChainSnapshots')
  },
}
const columns: ColumnDef<DataFeed>[] = [
  {
    accessorKey: 'name',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.dataFeed')} />,
    cell: ({ row }) => (
      <span className="block min-w-44 max-w-64 whitespace-normal font-medium">{row.original.name}</span>
    ),
  },
  {
    accessorKey: 'provider',
    header: () => msg('data.provider'),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'data_kind',
    header: () => msg('data.contentAndFrequency'),
    cell: ({ row }) => (
      <span className="whitespace-nowrap text-xs">
        {kindLabels[row.original.data_kind] ?? row.original.data_kind}
        <br />
        {row.original.frequency}
      </span>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'update_mode',
    header: () => msg('data.updateMode'),
    cell: ({ getValue }) => (getValue<string>() === 'scheduled' ? msg('data.scheduled') : msg('data.manual')),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'schedule_label',
    header: () => msg('data.schedule'),
    cell: ({ getValue }) => (
      <span className="block min-w-28 max-w-44 whitespace-normal text-xs">{getValue<string>()}</span>
    ),
  },
  {
    accessorKey: 'next_run_at',
    header: () => msg('data.nextUpdateBeijing'),
    cell: ({ getValue }) => {
      const at = getValue<string | null>()
      return at ? formatBeijingTime(at) : '—'
    },
  },
  {
    accessorKey: 'reused_bytes',
    header: () => msg('data.partitionReuse'),
    meta: { numeric: true },
    cell: ({ getValue }) => {
      const bytes = getValue<number | null>()
      return bytes == null ? '—' : `${(bytes / 1_000_000).toFixed(2)} MB`
    },
  },
  {
    accessorKey: 'state',
    header: () => msg('data.runtimeStatus'),
    cell: ({ row }) => (
      <Badge variant={row.original.state === 'failed' ? 'destructive' : 'secondary'}>
        {stateLabels[row.original.state]}
      </Badge>
    ),
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    id: 'coverage',
    accessorFn: (row) => row.end_exclusive,
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.coverage')} />,
    cell: ({ row }) => (
      <span className="whitespace-nowrap font-mono text-xs tabular-nums">
        {row.original.start ?? '—'}
        <br />
        {row.original.end_exclusive ? msg('data.toExclusive', { v0: row.original.end_exclusive }) : '—'}
      </span>
    ),
  },
  {
    accessorKey: 'subject_count',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('common.instruments')} />,
    meta: { numeric: true },
    cell: ({ getValue }) => getValue<number | null>()?.toLocaleString(localeTag()) ?? '—',
  },
  {
    id: 'last_attempt',
    accessorFn: (row) => row.last_attempt_at ?? row.updated_at,
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.lastUpdateAndReason')} />,
    cell: ({ row }) => (
      <div className="min-w-40 max-w-64 whitespace-normal text-xs">
        <span className="font-mono tabular-nums">
          {(row.original.last_attempt_at ?? row.original.updated_at)
            ? formatBeijingTime((row.original.last_attempt_at ?? row.original.updated_at)!)
            : '—'}
        </span>
        {row.original.last_summary && !row.original.last_error && (
          <div className="mt-1 text-muted-foreground">
            {(
              {
                succeeded: msg('data.updated'),
                running: msg('data.updating'),
                failed: msg('common.updateFailed'),
              } as Record<string, string>
            )[row.original.last_summary] ?? row.original.last_summary}
          </div>
        )}
        {row.original.last_error && (
          <div
            className={
              row.original.state === 'failed' ? 'mt-1 text-destructive' : 'mt-1 text-muted-foreground'
            }
          >
            {row.original.last_error}
          </div>
        )}
      </div>
    ),
  },
  {
    accessorKey: 'audit_state',
    header: () => msg('data.audit'),
    cell: ({ getValue }) =>
      ({ passed: msg('terms.passed'), failed: msg('terms.failed'), pending: msg('terms.notYetAudited') })[
        getValue<DataFeed['audit_state']>()
      ],
  },
  {
    id: 'symbol_freshness',
    header: () => msg('data.latestDateByInstrument'),
    cell: ({ row }) => {
      const value = row.original.symbol_freshness_summary
      return value.max_lag_sessions == null ? (
        msg('common.notRecorded')
      ) : (
        <div className="whitespace-nowrap text-xs">
          <span>{msg('data.updatedDelayed', { v0: value.current, v1: value.deferred })}</span>
          <div>{msg('data.maximumLagTradingDays', { v0: value.max_lag_sessions })}</div>
          <div>{value.providers.join(' / ')}</div>
        </div>
      )
    },
  },
]

export function DataFeedCatalog() {
  const msg = useMessages()
  const [selected, setSelected] = useState<DataFeed | null>(null)
  const query = useQuery({
    queryKey: ['data-feeds'],
    queryFn: ({ signal }) => api.dataFeeds(signal),
    staleTime: 60_000,
    refetchInterval: (query) => (query.state.data?.some((row) => row.state === 'running') ? 5000 : false),
  })
  const rows = useMemo(() => query.data ?? [], [query.data])
  const displayColumns = useMemo<ColumnDef<DataFeed>[]>(
    () => [
      {
        ...columns[0],
        cell: ({ row }: { row: { original: DataFeed } }) => (
          <Button
            variant="link"
            className="h-auto max-w-64 whitespace-normal p-0 text-left"
            onClick={() => setSelected(row.original)}
          >
            {row.original.name}
          </Button>
        ),
      },
      ...columns.slice(1),
    ],
    [],
  )
  const filters = useMemo(() => {
    const options = (key: 'provider' | 'data_kind' | 'state' | 'update_mode') =>
      [...new Set(rows.map((row) => row[key]))].sort().map((value) => ({
        value,
        label:
          key === 'state'
            ? stateLabels[value as DataFeed['state']]
            : key === 'data_kind'
              ? (kindLabels[value] ?? value)
              : key === 'update_mode'
                ? value === 'scheduled'
                  ? msg('data.scheduled')
                  : msg('data.manual')
                : value,
      }))
    return [
      { columnId: 'provider', title: msg('data.provider'), options: options('provider') },
      { columnId: 'data_kind', title: msg('data.content'), options: options('data_kind') },
      { columnId: 'update_mode', title: msg('data.updateMode'), options: options('update_mode') },
      { columnId: 'state', title: msg('data.currentStatus'), options: options('state') },
    ]
  }, [msg, rows])
  return (
    <>
      <Section title={msg('data.dataFeeds')}>
        {query.isPending ? (
          <LoadingState>{msg('data.loadingFeeds')}</LoadingState>
        ) : query.isError && !query.data ? null : (
          <DataTable
            columns={displayColumns}
            data={rows}
            getRowId={(row) => row.feed_id}
            onRowClick={setSelected}
            initialPageSize={20}
            initialColumnVisibility={{ provider: false }}
            searchPlaceholder={msg('data.searchFeeds')}
            filters={filters}
          />
        )}
        <QueryError error={query.error} />
      </Section>
      <Sheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null)
        }}
      >
        <SheetContent className="overflow-y-auto data-[side=right]:w-full data-[side=right]:sm:max-w-5xl">
          <SheetHeader>
            <SheetTitle>{selected?.name ?? msg('data.dataFeed')}</SheetTitle>
          </SheetHeader>
          {selected && <DataFeedDrawer key={selected.feed_id} feedId={selected.feed_id} />}
        </SheetContent>
      </Sheet>
    </>
  )
}
