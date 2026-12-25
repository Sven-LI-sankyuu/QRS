import { msg, useMessages } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
/** 数据页首屏只列稳定数据源，来源快照、能力和运行记录放在次级视图。 */
import { useMemo, useState } from 'react'
import { ArrowRight } from 'lucide-react'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { useDataAlerts } from '@/lib/alerts'
import { DataIssueSheet } from '@/components/data-health'
import { CopyText } from '@/components/data-access'
import { DataFeedDrawer } from '@/components/data-feed-drawer'
import { Checkbox } from '@/components/ui/checkbox'
import { Badge } from '@/components/ui/badge'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import type { components } from '@/lib/api-types.generated'
import { formatBeijingTime } from '@/lib/format'

const kindLabels: Record<string, string> = {
  get index_bars() {
    return msg('data.indexQuotes')
  },
  get market_snapshot() {
    return msg('data.marketSnapshots')
  },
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
  get security_lifecycle() {
    return msg('data.securityLifecycle')
  },
  get security_master() {
    return msg('data.securityMaster')
  },
  get option_chain_snapshot() {
    return msg('data.optionChainSnapshots')
  },
}
type LocalStatus = components['schemas']['DataStatus']
type Row = components['schemas']['Source'] & Partial<components['schemas']['Available']>

function lastDay(end: string) {
  return new Date(Date.parse(end) - 86400000).toISOString().slice(0, 10)
}

export function DataFeedCatalog({ status, onViewLogs }: { status: LocalStatus; onViewLogs: () => void }) {
  const msg = useMessages()
  const [selected, setSelected] = useState<Row | null>(null)
  const [showAll, setShowAll] = useState(false)
  const rows = useMemo<Row[]>(
    () => (showAll ? [...status.available, ...status.unpublished] : status.available),
    [showAll, status],
  )
  const latest = status.available
    .map((item) => item.end_exclusive)
    .sort()
    .at(-1)
  const alerts = useDataAlerts()
  const problemCount = alerts.data?.filter((item) => item.phase === 'current').length ?? 0
  const columns = useMemo<ColumnDef<Row>[]>(() => {
    const markets: Record<string, string> = {
      XNYS: msg('common.usEquities'),
      XSHG: msg('common.chinaAShares'),
      CMES: msg('common.commodities'),
      global_core: msg('data.global'),
      us_macro: msg('data.usMacro'),
      spot: msg('terminal.spot'),
      usdt_perpetual: msg('common.globalCrypto'),
      usdt_mark: msg('common.globalCrypto'),
      usdt_funding: msg('common.globalCrypto'),
      btc_options: msg('common.globalCrypto'),
    }
    const periods: Record<string, string> = {
      '1d': msg('data.daily'),
      event: msg('data.accessEvent'),
      snapshot: msg('data.accessSnapshot'),
    }
    const labels = {
      research_ready: msg('data.ready'),
      display_only: msg('data.displayOnly'),
      restricted: msg('data.usageRestricted'),
      needs_audit: msg('data.needsAudit'),
      conflict: msg('data.conflict'),
      failed: msg('common.updateFailed'),
      missing: msg('data.noData'),
    }
    return [
      {
        id: 'name',
        accessorFn: (row) => [row.name, row.feed_id, row.market, markets[row.market], row.provider].join(' '),
        header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.nameMarket')} />,
        cell: ({ row: { original: item } }) => (
          <div className="sm:min-w-36 max-w-72 [overflow-wrap:anywhere]">
            <button
              type="button"
              className="text-left font-medium whitespace-normal hover:underline"
              onClick={() => setSelected(item)}
            >
              {item.name}
            </button>
            <div className="mt-0.5 text-xs text-muted-foreground">{markets[item.market] ?? item.market}</div>
          </div>
        ),
      },
      {
        accessorKey: 'data_kind',
        header: msg('data.kindPeriod'),
        cell: ({ row: { original: item } }) => (
          <div>
            {kindLabels[item.data_kind] ?? item.data_kind}
            <div className="mt-0.5 text-xs text-muted-foreground">
              {periods[item.frequency] ?? item.frequency}
            </div>
          </div>
        ),
      },
      {
        accessorKey: 'start',
        header: msg('data.coverage'),
        cell: ({ row: { original: item } }) =>
          item.start && item.end_exclusive ? (
            <span className="text-xs tabular-nums">
              {item.start} – {lastDay(item.end_exclusive)}
            </span>
          ) : (
            '—'
          ),
      },
      {
        accessorKey: 'subject_count',
        meta: { numeric: true },
        header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.symbolCount')} />,
        cell: ({ row }) => (
          <>
            <span className="mr-2 font-sans text-muted-foreground sm:hidden">{msg('data.symbolCount')}</span>
            {row.original.subject_count?.toLocaleString(localeTag()) ?? '—'}
          </>
        ),
      },
      {
        id: 'status',
        accessorFn: (item) =>
          item.status === 'conflict'
            ? 'conflict'
            : item.update_failed
              ? 'failed'
              : (item.status ?? 'missing'),
        header: msg('data.usability'),
        cell: ({ getValue }) => {
          const state = getValue<keyof typeof labels>()
          return (
            <Badge
              variant={
                state === 'conflict' || state === 'failed'
                  ? 'destructive'
                  : state === 'research_ready'
                    ? 'secondary'
                    : 'outline'
              }
              className={
                state === 'research_ready' ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400' : ''
              }
            >
              {labels[state]}
            </Badge>
          )
        },
      },
      {
        accessorKey: 'updated_at',
        header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.lastUpdate')} />,
        cell: ({ row }) =>
          row.original.updated_at ? (
            <span className="text-xs tabular-nums">
              <span className="mr-2 text-muted-foreground sm:hidden">{msg('data.lastUpdate')}</span>
              {formatBeijingTime(row.original.updated_at)}
            </span>
          ) : (
            '—'
          ),
      },
    ]
  }, [msg])
  const toggle = (
    <label className="inline-flex cursor-pointer items-center gap-2 text-sm whitespace-nowrap">
      <Checkbox checked={showAll} onCheckedChange={(value) => setShowAll(value === true)} />
      {msg('data.showMissing')}
    </label>
  )
  return (
    <>
      <div className="grid grid-cols-3 divide-x rounded-lg border bg-card py-3 text-center text-xs sm:text-left sm:text-sm">
        <div className="px-1 sm:px-5">
          <span className="text-muted-foreground">{msg('data.localAvailable')}</span>
          <div className="mt-1 font-semibold tabular-nums sm:text-lg">
            {status.available.length.toLocaleString(localeTag())}
          </div>
        </div>
        <div className="px-1 sm:px-5">
          <span className="text-muted-foreground">{msg('data.latestCoverage')}</span>
          <div className="mt-1 font-semibold tabular-nums sm:text-lg">{latest ? lastDay(latest) : '—'}</div>
        </div>
        <DataIssueSheet
          onViewLogs={onViewLogs}
          trigger={
            <button
              type="button"
              disabled={!alerts.data?.length}
              className="group px-1 sm:px-5 sm:text-left enabled:cursor-pointer enabled:text-destructive disabled:text-muted-foreground"
            >
              {msg('data.attention')}
              <div className="mt-1 font-semibold tabular-nums sm:text-lg">
                {problemCount}
                {!!problemCount && (
                  <ArrowRight className="ml-2 inline-block size-4 transition-transform group-hover:translate-x-0.5" />
                )}
              </div>
            </button>
          }
        />
      </div>
      {!status.available.length && (
        <div className="space-y-3 rounded-lg border border-dashed p-5">
          <h2 className="font-medium">{msg('data.getStarted')}</h2>
          <div className="flex flex-wrap gap-2">
            <CopyText label={msg('data.copyDaily')} template={msg('data.promptDaily')} />
            <CopyText label={msg('data.copyFiles')} template={msg('data.promptFiles')} />
          </div>
        </div>
      )}
      {rows.length ? (
        <div className="feed-inventory">
          <DataTable
            columns={columns}
            data={rows}
            getRowId={(item) => item.feed_id}
            onRowClick={setSelected}
            initialPageSize={20}
            searchPlaceholder={msg('data.searchFeeds')}
            toolbarFilters={toggle}
            showViewOptions={false}
          />
        </div>
      ) : (
        toggle
      )}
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
