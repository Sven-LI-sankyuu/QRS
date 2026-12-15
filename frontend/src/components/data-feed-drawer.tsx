import { msg, useLocale } from '@/lib/i18n'
/** 标准源抽屉按精确版本读取口径、运行、历史和分页主体样本。 */
import { useDeferredValue, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, EmptyState, LoadingState, QueryError, Section } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import type { DataFeedDetail } from '@/lib/data-feed-schemas'
import { formatBeijingTime } from '@/lib/format'

type Version = DataFeedDetail['versions'][number]
type Run = DataFeedDetail['runs'][number]
const at = (value: string | null) => (value ? formatBeijingTime(value) : '—')
const states: Record<string, string> = {
  get running() {
    return msg('common.running')
  },
  get succeeded() {
    return msg('data.succeeded')
  },
  get failed() {
    return msg('common.failed')
  },
  get superseded() {
    return msg('data.supersededByASuccessfulRun')
  },
  get incomplete() {
    return msg('data.awaitingContinuation')
  },
}
const prices: Record<string, string> = {
  get total_return() {
    return msg('data.dividendAndSplitAdjusted')
  },
  get adjusted_close_only() {
    return msg('data.adjustedClosingPrices')
  },
  get raw() {
    return msg('data.rawPrices')
  },
  get split() {
    return msg('data.splitAdjusted')
  },
  get source_ohlc_adjclose() {
    return msg('data.rawOhlcAndAdjustedClose')
  },
  get continuous_contract() {
    return msg('data.rawContinuousFutures')
  },
  get none() {
    return msg('data.notApplicable')
  },
  get ibkr_trades_split_adjusted() {
    return msg('data.brokerTradesAndSplitAdjustment')
  },
}
const timeLabels: Record<string, string> = {
  get session_date() {
    return msg('data.localTradingDay')
  },
  get bar_start() {
    return msg('data.quoteStart')
  },
  get reference_date() {
    return msg('data.referenceTradingDay')
  },
  get available_at() {
    return msg('data.availableAfterRelease')
  },
  get observation_date() {
    return msg('data.observationDate')
  },
  get observed_at() {
    return msg('data.snapshotTime')
  },
}
const versionColumns: ColumnDef<Version>[] = [
  {
    accessorKey: 'revision',
    header: () => msg('data.version'),
    cell: ({ getValue }) => <code className="text-xs">{getValue<string>()}</code>,
  },
  {
    accessorKey: 'created_at',
    header: () => msg('data.publishedBeijing'),
    cell: ({ getValue }) => at(getValue<string>()),
  },
  { accessorKey: 'subject_count', header: () => msg('common.instruments'), meta: { numeric: true } },
  { accessorKey: 'row_count', header: () => msg('data.records'), meta: { numeric: true } },
  {
    id: 'change',
    header: () => msg('data.changes'),
    cell: ({ row }) =>
      row.original.merge_summary.baseline
        ? msg('data.historicalReadOnlyBaseline')
        : msg('data.addedRowsInstrumentsRevisedRows', {
            v0: row.original.merge_summary.added_rows ?? 0,
            v1: row.original.merge_summary.added_subjects ?? 0,
            v2: row.original.merge_summary.changed_rows ?? 0,
          }),
  },
]
const runColumns: ColumnDef<Run>[] = [
  {
    accessorKey: 'started_at',
    header: () => msg('data.attemptBeijing'),
    cell: ({ getValue }) => at(getValue<string>()),
  },
  {
    accessorKey: 'state',
    header: () => msg('data.result'),
    cell: ({ row }) => states[row.original.display_state] ?? row.original.display_state,
  },
  {
    accessorKey: 'error_summary',
    header: () => msg('common.reason'),
    cell: ({ getValue, row }) => (
      <span className="block max-w-72 whitespace-normal">
        {row.original.error_code === 'HISTORICAL_REVISION_CONFLICT' && (
          <strong className="block text-destructive">{msg('data.conflict')}</strong>
        )}
        {getValue<string | null>() ?? '—'}
      </span>
    ),
  },
  {
    accessorKey: 'next_retry_at',
    header: () => msg('data.nextRetry'),
    cell: ({ getValue }) => at(getValue<string | null>()),
  },
]

export function DataFeedDrawer({ feedId }: { feedId: string }) {
  useLocale()
  const [revision, setRevision] = useState('latest')
  const [search, setSearch] = useState('')
  const q = useDeferredValue(search)
  const [offset, setOffset] = useState(0)
  const [symbol, setSymbol] = useState('')
  const detail = useQuery({
    queryKey: ['data-feed-detail', feedId, revision, q, offset, symbol],
    queryFn: ({ signal }) =>
      api.dataFeedDetail(
        feedId,
        {
          ...(revision !== 'latest' ? { revision } : {}),
          q,
          offset,
          ...(symbol ? { symbol } : {}),
        },
        signal,
      ),
  })
  const value = detail.data
  const binance = value?.definition.provider === 'binance'
  const topic = value?.definition.topic
  const usage =
    topic === 'usdt_mark'
      ? msg('data.referenceForValuationMarginAndLiquidationModels')
      : topic === 'usdt_funding'
        ? msg('data.observedMarketSettlementRateVerifyActualAccount')
        : msg('data.tradeDataForResearchAndMatchingWith')
  const fields = value?.sample.length
    ? Object.keys(value.sample[0]).filter(
        (key) =>
          value.sample.every((row) => row[key] == null || typeof row[key] !== 'object') &&
          !['raw_fact_ids', 'derivation'].includes(key),
      )
    : []
  return (
    <div className="space-y-6 px-5 pb-6">
      {detail.isPending && <LoadingState>{msg('data.loadingFeedDetails')}</LoadingState>}
      <QueryError error={detail.error} />
      {value && (
        <>
          <DescriptionTable
            rows={[
              [msg('data.dataFeed'), value.definition.name],
              [msg('common.stableId'), value.definition.feed_id],
              [
                msg('data.priceBasis'),
                binance && topic !== 'usdt_funding'
                  ? msg('data.unadjustedRawPrices')
                  : (prices[value.definition.price_adjustment] ?? value.definition.price_adjustment),
              ],
              ...(binance
                ? ([
                    [
                      msg('data.marketAndUse'),
                      topic === 'spot'
                        ? msg('data.spotTradePrice')
                        : topic === 'usdt_perpetual'
                          ? msg('data.usdtPerpetualTradePrice')
                          : topic === 'usdt_mark'
                            ? msg('data.usdtPerpetualMarkPrice')
                            : msg('data.usdtPerpetualSettledFundingRate'),
                    ],
                    [msg('data.permittedUse'), usage],
                    [
                      msg('data.utcClock'),
                      topic === 'usdt_funding'
                        ? msg('data.recordedAtActualSettlementIntervalsFollowSource')
                        : msg('data.continuousUtcTradingDailyBarsUseThe'),
                    ],
                  ] as [string, string][])
                : []),
              [msg('data.timeBasis'), timeLabels[value.definition.time_basis] ?? value.definition.time_basis],
              [msg('data.calendarTimeZone'), `${value.definition.calendar} / ${value.definition.timezone}`],
              [
                msg('common.currency'),
                value.definition.currency === 'per_record'
                  ? msg('data.definedPerSecurity')
                  : value.definition.currency,
              ],
              [msg('data.viewVersions'), value.selected_revision ?? msg('data.noneYet')],
              [
                msg('data.versionType'),
                value.selected_storage_kind === 'partitioned'
                  ? msg('data.validatedMergedVersion')
                  : msg('data.historicalReadOnlyBaseline'),
              ],
            ]}
          />
          {value.validation && (
            <Section title={msg('data.validationDetails')}>
              <DescriptionTable
                rows={[
                  [msg('data.gateSchema'), value.validation.contract],
                  [
                    msg('data.gateOverlap'),
                    msg('data.overlapResult', {
                      v0: value.validation.overlap_rows,
                      v1: value.validation.changed_rows,
                    }),
                  ],
                  [
                    msg('data.gateTime'),
                    (value.validation.audit_state === 'passed'
                      ? msg('data.passed')
                      : msg('data.checkRequired')) +
                      ' · ' +
                      msg('data.gapCount', { v0: value.validation.calendar_gap_count }),
                  ],
                  [
                    msg('data.gatePublish'),
                    <code className="break-all text-xs" key="hash">
                      {value.validation.digest}
                    </code>,
                  ],
                ]}
              />
            </Section>
          )}
          <Section title={msg('data.recentRuns')}>
            <DataTable
              columns={runColumns}
              data={value.runs}
              getRowId={(row) => row.run_id}
              searchPlaceholder={msg('data.searchRunsAndReasons')}
            />
          </Section>
          {value.symbol_freshness && Object.keys(value.symbol_freshness).length > 0 && (
            <Section title={msg('data.latestDateByInstrument')}>
              <DataTable
                columns={[
                  { accessorKey: 'symbol', header: msg('terms.instrument') },
                  {
                    accessorKey: 'status',
                    header: msg('common.status'),
                    cell: ({ row }) =>
                      row.original.status === 'current' ? msg('data.updated2') : msg('data.delayed'),
                  },
                  { accessorKey: 'actual_date', header: msg('data.actualDate') },
                  { accessorKey: 'target_date', header: msg('data.targetDate') },
                  {
                    accessorKey: 'lag_sessions',
                    header: msg('data.tradingDaysBehind'),
                    meta: { numeric: true },
                  },
                  { accessorKey: 'provider_used', header: msg('data.actualProvider') },
                ]}
                data={Object.entries(value.symbol_freshness).map(([key, state]) => ({
                  symbol: key,
                  ...state,
                }))}
              />
            </Section>
          )}
          <Section title={msg('data.versionHistory')}>
            <Select
              value={revision}
              onValueChange={(next) => {
                setRevision(String(next))
                setSymbol('')
                setOffset(0)
              }}
            >
              <SelectTrigger className="mb-4 w-full">
                <SelectValue>{revision === 'latest' ? msg('data.currentVersion') : revision}</SelectValue>
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="latest">{msg('data.currentVersion')}</SelectItem>
                {value.versions.map((row) => (
                  <SelectItem key={row.revision} value={row.revision}>
                    {row.revision}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <DataTable
              columns={versionColumns}
              data={value.versions}
              getRowId={(row) => row.revision}
              onRowClick={(row) => {
                setRevision(row.revision)
                setSymbol('')
                setOffset(0)
              }}
              searchPlaceholder={msg('data.searchVersions')}
            />
          </Section>
          <Section title={msg('data.instrumentsAndSamples')}>
            <Input
              aria-label={msg('data.searchFeedInstruments')}
              placeholder={msg('data.searchInstruments')}
              value={search}
              onChange={(event) => {
                setSearch(event.target.value)
                setOffset(0)
                setSymbol('')
              }}
            />
            <div className="my-3 flex max-h-40 flex-wrap gap-2 overflow-auto">
              {value.subjects.items.map((item) => (
                <Button
                  key={item}
                  variant={symbol === item ? 'secondary' : 'outline'}
                  size="sm"
                  onClick={() => setSymbol(item)}
                >
                  {item}
                </Button>
              ))}
            </div>
            <div className="mb-4 flex items-center justify-between gap-2 text-sm">
              <span>{msg('common.instruments2', { count: value.subjects.total })}</span>
              <div className="flex gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - 50))}
                >
                  {msg('common.previousPage')}
                </Button>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={offset + 50 >= value.subjects.total}
                  onClick={() => setOffset(offset + 50)}
                >
                  {msg('common.nextPage')}
                </Button>
              </div>
            </div>
            {value.sample.length ? (
              <div className="overflow-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      {fields.map((field) => (
                        <TableHead key={field}>{field}</TableHead>
                      ))}
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {value.sample.map((row, index) => (
                      <TableRow key={index}>
                        {fields.map((field) => (
                          <TableCell key={field} className="max-w-64 truncate font-mono text-xs">
                            {row[field] == null ? '—' : String(row[field])}
                          </TableCell>
                        ))}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : (
              <EmptyState>{msg('data.noSampleAvailable')}</EmptyState>
            )}
          </Section>
        </>
      )}
    </div>
  )
}
