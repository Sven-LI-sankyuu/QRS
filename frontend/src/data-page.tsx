import { msg, useLocale, useMessages } from '@/lib/i18n'
import { localeTag } from '@/lib/i18n'
import { DataAccess } from '@/components/data-access'
import { runtimeConfig } from '@/lib/runtime-config'
import { DataOperations } from '@/components/data-operations'
import { DataFeedCatalog } from '@/components/data-feed-catalog'
import { ViewTabs } from '@/components/view-tabs'
/** 数据页先读取轻量目录，完整主体和审计资料在打开版本抽屉时读取。 */
import { useMemo, useState } from 'react'
import { keepPreviousData, useQuery, useQueryClient } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import {
  LoadingState,
  DescriptionTable,
  EmptyState,
  PageHeader,
  QueryError,
  RecordTable,
  Section,
  TagList,
} from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import { formatDate, humanLabel } from '@/lib/format'
import { auditStatusSchema, type DatasetSummary, type DataSource } from '@/lib/schemas'

const kinds: Record<string, string> = {
  get equity_bars() {
    return msg('data.equityQuotes')
  },
  get commodity_bars() {
    return msg('data.commodityQuotes')
  },
  get macro_series() {
    return msg('data.macroSeries')
  },
  get company_filings() {
    return msg('data.companyDisclosures')
  },
  get financial_facts() {
    return msg('data.financialRecordsAndDocuments')
  },
  get factor_values() {
    return msg('common.factorValue')
  },
  get security_master() {
    return msg('data.securityId')
  },
  get historical_ticker_details() {
    return msg('data.securityHistory')
  },
  get industry_classification() {
    return msg('data.sectorClassification')
  },
  get equity_news_events() {
    return msg('data.newsEvents')
  },
  get option_chain_snapshot() {
    return msg('data.optionChainSnapshots')
  },
  get cross_frequency_bars() {
    return msg('data.multiFrequencyQuotes')
  },
  get equity_daily_discovery() {
    return msg('data.dailyCandidates')
  },
}
const identity = (row: DatasetSummary) => [row.source_id, row.dataset_id, row.revision].join('/')
const auditLabels = {
  get pending() {
    return msg('terms.notYetAudited')
  },
  get passed() {
    return msg('data.passed')
  },
  get failed() {
    return msg('data.failed')
  },
}
const eligibilityLabels = {
  get none() {
    return msg('data.notEligible')
  },
  get exploration() {
    return msg('data.explorationOnly')
  },
  get research() {
    return msg('data.eligibleForResearch')
  },
}

/** 按完整版本身份读取主体、条件和有界样本。 */
function DatasetDrawer({ item, source }: { item: DatasetSummary; source?: DataSource }) {
  useLocale()
  const detail = useQuery({
    queryKey: ['dataset-detail', identity(item)],
    queryFn: ({ signal }) => api.datasetDetail(item.source_id, item.dataset_id, item.revision, signal),
  })
  const value = detail.data
  const sample = useQuery({
    queryKey: ['dataset-sample', identity(item)],
    queryFn: ({ signal }) => api.datasetSample(item.source_id, item.dataset_id, item.revision, signal),
    enabled: value?.audit_state === 'passed',
  })
  const rows = sample.data?.rows ?? []
  const fields = rows.length ? Object.keys(rows[0]) : []
  return (
    <div className="space-y-6 px-5 pb-6">
      {value && (
        <>
          <DescriptionTable
            rows={[
              [msg('data.dataFeed'), source?.name ?? value.source_id],
              [msg('data.version'), value.revision],
              [msg('data.auditResult'), auditLabels[value.audit_state]],
              [msg('data.researchUse'), eligibilityLabels[value.eligibility]],
              [msg('common.content'), kinds[value.data_kind] ?? value.data_kind],
              [msg('data.auditScope'), value.quality_scope],
              [msg('common.availability'), value.availability_policy],
              [
                msg('data.historicalPublicationTime'),
                value.availability_verified ? msg('data.verified') : msg('data.unverified'),
              ],
              [msg('data.priceBasis'), value.price_adjustment ?? msg('data.sourceField')],
              [msg('data.disclosurePrecision'), value.time_precision ?? msg('data.perSourceContract')],
              [
                msg('data.requestedRange'),
                (value.start ?? msg('common.notRecorded')) +
                  msg('common.to') +
                  (value.end_exclusive ?? msg('common.notRecorded')) +
                  msg('data.endExclusive'),
              ],
              [msg('data.savedRecords'), value.row_count.toLocaleString(localeTag())],
              [msg('data.subjects'), value.subject_count],
              [msg('data.published'), formatDate(value.completed_at)],
              [msg('data.parentVersion'), value.parent_revision ?? msg('data.fullStandaloneSnapshot')],
            ]}
          />
          <Section title={msg('data.conditions')}>
            {value.limitations.map((text) => (
              <p key={text} className="text-sm text-muted-foreground">
                {text}
              </p>
            ))}
            {value.errors.map((text) => (
              <p key={text} className="text-sm text-destructive">
                {text}
              </p>
            ))}
          </Section>
          <Section title={msg('data.updates')}>
            <p className="text-sm">
              {value.supports_incremental_update
                ? (source?.update_description ?? msg('data.incrementalPublicationFromParentSupported'))
                : source?.supports_ingestion
                  ? msg('data.fetchAFullSnapshotAndAuditIt')
                  : msg('data.publishANewVersionViaTheDedicated')}
            </p>
          </Section>
          {value.financial_coverage.length > 0 && (
            <Section title={msg('data.financialCoverage')}>
              <p className="text-sm">
                {msg('data.issuersFilings', {
                  v0: value.financial_coverage.length,
                  v1: ' ',
                  v2: value.financial_coverage.reduce((sum, row) => sum + row.filings, 0),
                })}
              </p>
            </Section>
          )}
          <Section title={msg('data.savedSubjects')}>
            <div className="max-h-40 overflow-auto text-sm leading-6">
              {value.subjects.join('、') || msg('data.noSubjectListRegistered')}
            </div>
          </Section>
          <Section title={msg('data.dataSample')}>
            {value.audit_state !== 'passed' ? (
              <EmptyState>{msg('data.previewAvailableAfterPassingAudit')}</EmptyState>
            ) : sample.isPending ? (
              <LoadingState>{msg('data.checkingSample')}</LoadingState>
            ) : rows.length ? (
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
                    {rows.map((row, index) => (
                      <TableRow key={index}>
                        {fields.map((field) => (
                          <TableCell key={field} className="font-mono text-xs">
                            {row[field] == null ? '—' : String(row[field])}
                          </TableCell>
                        ))}
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : (
              !sample.error && <EmptyState>{msg('data.noSample')}</EmptyState>
            )}
            <QueryError error={sample.error} />
          </Section>
        </>
      )}
      {detail.isPending && <LoadingState>{msg('data.loadingVersionDetails')}</LoadingState>}
      <QueryError error={detail.error} />
    </div>
  )
}

export function DataPage() {
  const msg = useMessages()
  const queryClient = useQueryClient()
  const published = runtimeConfig().access_mode === 'public_readonly'
  const [selected, setSelected] = useState<DatasetSummary | null>(null)
  const [allVersions, setAllVersions] = useState(false)
  const [secondary, setSecondary] = useState(published ? 'capabilities' : 'operations')
  const datasets = useQuery({
    queryKey: ['datasets', allVersions],
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => api.datasets(signal, allVersions),
    staleTime: 60_000,
    enabled: secondary === 'legacy' || secondary === 'derived',
  })
  const metadata = useQuery({
    queryKey: ['data-catalog'],
    queryFn: ({ signal }) => api.dataCatalog(signal),
    staleTime: 60_000,
    enabled: !published && secondary !== 'operations',
  })
  const rows = (datasets.data ?? []).filter(
    (row) => row.asset_layer === (secondary === 'derived' ? 'derived' : 'legacy_slices'),
  )
  const sources = useMemo(() => metadata.data?.sources ?? [], [metadata.data?.sources])
  const columns = useMemo<ColumnDef<DatasetSummary>[]>(
    () => [
      {
        accessorKey: 'dataset_id',
        header: msg('data.datasetVersion'),
        cell: ({ row }) => (
          <div>
            <Button
              variant="link"
              className="h-auto max-w-md whitespace-normal p-0 text-left"
              onClick={() => setSelected(row.original)}
            >
              {row.original.dataset_id}
            </Button>
            <code className="mt-1 block text-xs text-muted-foreground">{row.original.revision}</code>
          </div>
        ),
      },
      {
        accessorKey: 'source_id',
        header: msg('data.dataFeed'),
        filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
      },
      {
        accessorKey: 'data_kind',
        header: msg('common.content'),
        cell: ({ row }) => kinds[row.original.data_kind] ?? row.original.data_kind,
      },
      {
        id: 'period',
        header: msg('data.requestedRange'),
        cell: ({ row }) => (
          <span className="text-xs">
            {msg('data.toEndExclusive', {
              v0: row.original.start ?? msg('common.notRecorded'),
              v1: row.original.end_exclusive ?? msg('common.notRecorded'),
            })}
          </span>
        ),
      },
      { accessorKey: 'subject_count', header: msg('data.subjects2') },
      {
        accessorKey: 'row_count',
        header: msg('data.records'),
        cell: ({ getValue }) => getValue<number>().toLocaleString(localeTag()),
      },
      {
        accessorKey: 'audit_state',
        header: msg('data.quality'),
        cell: ({ row }) => (
          <Badge variant={row.original.audit_state === 'failed' ? 'destructive' : 'secondary'}>
            {auditLabels[row.original.audit_state]}
          </Badge>
        ),
        filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
      },
      {
        accessorKey: 'eligibility',
        header: msg('data.researchUse'),
        cell: ({ row }) => eligibilityLabels[row.original.eligibility],
        filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
      },
      {
        accessorKey: 'completed_at',
        header: ({ column }) => <DataTableColumnHeader column={column} title={msg('data.published')} />,
        cell: ({ row }) => formatDate(row.original.completed_at),
      },
    ],
    [msg],
  )
  const datasetFilters = useMemo(
    () => [
      {
        columnId: 'source_id',
        title: msg('data.dataFeed'),
        options: sources.map((source) => ({
          value: source.source_id,
          label: source.name,
        })),
      },
      {
        columnId: 'audit_state',
        title: msg('data.quality'),
        options: auditStatusSchema.options.map((value) => ({
          value,
          label: auditLabels[value],
        })),
      },
      {
        columnId: 'eligibility',
        title: msg('data.researchUse'),
        options: Object.entries(eligibilityLabels).map(([value, label]) => ({
          value,
          label,
        })),
      },
    ],
    [msg, sources],
  )
  return (
    <>
      <PageHeader
        title={msg('terms.data')}
        actions={
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              void queryClient.invalidateQueries({ queryKey: ['data-access'] })
              if (published) return
              if (secondary === 'derived' || secondary === 'legacy') void datasets.refetch()
              if (secondary !== 'operations') void metadata.refetch()
              void queryClient.invalidateQueries({ queryKey: ['data-pipelines'] })
              void queryClient.invalidateQueries({ queryKey: ['data-runs'] })
              void queryClient.invalidateQueries({ queryKey: ['data-feeds'] })
            }}
          >
            {msg('data.refreshCatalog')}
          </Button>
        }
      />
      {!published && (
        <div className="overflow-x-auto">
          <ViewTabs
            value={secondary}
            onChange={(value) => {
              setSecondary(value)
              setSelected(null)
            }}
            label={msg('data.dataManagementView')}
            options={[
              { value: 'operations', label: msg('data.scheduledAndRecentRuns') },
              { value: 'derived', label: msg('data.derivedInputsAndUniverses') },
              { value: 'legacy', label: msg('data.legacySnapshotsReadOnly') },
              { value: 'capabilities', label: msg('data.accessTitle') },
            ]}
          />
        </div>
      )}
      {secondary === 'capabilities' ? <DataAccess /> : <DataFeedCatalog />}
      {secondary === 'operations' && <DataOperations />}
      {(secondary === 'legacy' || secondary === 'derived') && (
        <Section title={secondary === 'derived' ? msg('data.derivedInputs') : msg('data.legacySnapshots')}>
          {datasets.isPending ? (
            <LoadingState>{msg('data.loadingCatalog')}</LoadingState>
          ) : datasets.isError && !datasets.data ? null : (
            <DataTable
              toolbarFilters={
                <div className="mb-4 flex items-center justify-between gap-3 text-sm">
                  <span>
                    {msg('data.value', {
                      v0: rows.length,
                      v1: allVersions ? msg('data.version') : msg('data.dataset'),
                    })}
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    aria-pressed={allVersions}
                    onClick={() => setAllVersions(!allVersions)}
                  >
                    {allVersions ? msg('data.latestVersionOnly') : msg('data.allVersions')}
                  </Button>
                </div>
              }
              columns={columns}
              data={rows}
              getRowId={identity}
              searchPlaceholder={msg('data.searchDatasetsAndVersions')}
              filters={datasetFilters}
              initialSorting={[{ id: 'completed_at', desc: true }]}
            />
          )}
          <QueryError error={datasets.error} />
        </Section>
      )}
      {!published && (secondary === 'capabilities' || secondary === 'derived') && (
        <div className="space-y-6">
          <QueryError error={metadata.error} />
          {metadata.isPending && <LoadingState>{msg('data.loadingProviderCatalog')}</LoadingState>}
          {secondary === 'capabilities' && metadata.data && (
            <Section title={msg('data.providerCapabilities')}>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>{msg('common.source')}</TableHead>
                    <TableHead>{msg('common.content')}</TableHead>
                    <TableHead>{msg('data.researchAccess')}</TableHead>
                    <TableHead>{msg('data.updateMethod')}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {sources.map((source) => (
                    <TableRow key={source.source_id}>
                      <TableCell>{source.name}</TableCell>
                      <TableCell>
                        <TagList values={source.data_kinds.map((kind) => kinds[kind] ?? kind)} />
                      </TableCell>
                      <TableCell>
                        {source.research_ready
                          ? msg('data.auditEachVersion')
                          : msg('data.pendingIntegration')}
                      </TableCell>
                      <TableCell>
                        {source.supports_incremental_update
                          ? msg('data.incrementalUpdatesSupported')
                          : source.supports_ingestion
                            ? msg('data.fullSnapshotResume')
                            : msg('data.dedicatedPublicationWorkflow')}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Section>
          )}
          {secondary === 'derived' && metadata.data && (
            <Section title={msg('common.universeVersion')}>
              <RecordTable
                value={Object.fromEntries(
                  (metadata.data?.universes ?? []).map((item) => [
                    item.universe_id + '@' + item.revision,
                    item.symbol_count + msg('data.instruments') + humanLabel(item.membership_mode),
                  ]),
                )}
              />
            </Section>
          )}
        </div>
      )}
      <Sheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null)
        }}
      >
        <SheetContent className="overflow-y-auto data-[side=right]:w-full data-[side=right]:sm:max-w-3xl">
          <SheetHeader>
            <SheetTitle>{selected?.dataset_id}</SheetTitle>
            <SheetDescription>{msg('data.versionConditionsAndSavedSubjects')}</SheetDescription>
          </SheetHeader>
          {selected && (
            <DatasetDrawer
              key={identity(selected)}
              item={selected}
              source={sources.find((source) => source.source_id === selected.source_id)}
            />
          )}
        </SheetContent>
      </Sheet>
    </>
  )
}
