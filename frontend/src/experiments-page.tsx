import { msg, useLocale } from '@/lib/i18n'
import { z } from 'zod'
import { Button } from '@/components/ui/button'
import { useDeferredValue, useState } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Link, useNavigate, useSearch } from '@tanstack/react-router'
import type {
  ColumnDef,
  ColumnFiltersState,
  PaginationState,
  RowSelectionState,
  SortingState,
} from '@tanstack/react-table'
import { CheckCircle2, CircleAlert, GitCompareArrows } from 'lucide-react'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { ExperimentSelection } from '@/components/experiment-metrics'
import {
  experimentCompareColumn,
  backtestMetricColumns,
  experimentContextColumns,
  researchMetricColumns,
} from '@/lib/experiment-columns'
import { LoadingState, EmptyState, PageHeader, QueryError, Section, StatusBadge } from '@/components/domain'
import { TradingChart } from '@/components/trading-chart'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import { experimentsQuery } from '@/lib/page-queries'
import {
  formatComparisonTerms,
  formatDate,
  formatMetric,
  formatNumber,
  humanLabel,
  metricDefinitions,
  displayMetrics,
  annualBasis,
} from '@/lib/format'
import type { ExperimentSummary, ResultComparison } from '@/lib/schemas'
import { marketMetricClass } from '@/lib/market-colors'

const comparisonColors = [
  '#2563eb',
  '#16a34a',
  '#ea580c',
  '#9333ea',
  '#0891b2',
  '#e11d48',
  '#65a30d',
  '#4f46e5',
]
const metricGroupLabels = {
  get performance() {
    return msg('experiment.performanceMetrics')
  },
  get activity() {
    return msg('common.tradingActivity')
  },
  get cost() {
    return msg('terms.transactionCosts')
  },
} as const

type ComparisonItem = ResultComparison['items'][number]
type ColoredComparisonItem = { item: ComparisonItem; color: string }

const experimentFilters = [
  {
    columnId: 'functionalKind',
    get title() {
      return msg('common.function')
    },
    options: ['independent', 'composite'].map((value) => ({
      value,
      label: humanLabel(value),
    })),
  },
  {
    columnId: 'businessFamily',
    get title() {
      return msg('experiment.businessTags')
    },
    options: [
      'trend',
      'reversion',
      'relative_value',
      'carry',
      'premia',
      'event',
      'volatility',
      'microstructure',
      'benchmark',
      'other',
    ].map((value) => ({ value, label: humanLabel(value) })),
  },
  {
    columnId: 'status',
    get title() {
      return msg('common.status')
    },
    options: ['completed', 'partial', 'failed', 'registered', 'running'].map((value) => ({
      value,
      label: humanLabel(value),
    })),
  },
]

const columns: Array<ColumnDef<ExperimentSummary>> = [
  experimentCompareColumn,
  {
    accessorKey: 'name',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('experiment.research')} />,
    cell: ({ row }) => (
      <div className="min-w-56 max-w-80 whitespace-normal">
        <Link
          className="font-medium hover:underline"
          to="/experiments/$experimentId"
          params={{ experimentId: row.original.experiment_id }}
        >
          {row.original.name}
        </Link>
        {row.original.integrity_error && (
          <p className="text-xs text-destructive">{row.original.integrity_error}</p>
        )}
        <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">{row.original.hypothesis}</div>
      </div>
    ),
  },
  {
    accessorKey: 'strategy_name',
    header: () => msg('terms.strategy'),
    cell: ({ row }) => (
      <div className="min-w-32 max-w-44 whitespace-normal">
        {row.original.strategy_id ? (
          <Link
            className="block hover:underline"
            to="/strategies/$strategyId"
            params={{ strategyId: row.original.strategy_id }}
          >
            {row.original.strategy_name}
          </Link>
        ) : (
          <span>{msg('terms.factorResearch')}</span>
        )}
      </div>
    ),
  },
  {
    id: 'functionalKind',
    accessorFn: (row) => row.strategy_functional_kind,
    header: () => msg('common.function'),
    cell: ({ row }) => <Badge variant="secondary">{humanLabel(row.original.strategy_functional_kind)}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    id: 'businessFamily',
    accessorFn: (row) => row.strategy_business_family ?? 'other',
    header: () => msg('experiment.businessTags'),
    cell: ({ row }) => <Badge variant="outline">{humanLabel(row.original.strategy_business_family)}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'status',
    header: () => msg('common.status'),
    cell: ({ row }) => <StatusBadge status={row.original.status} />,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
]

const selectionColumn: ColumnDef<ExperimentSummary> = {
  id: 'selection',
  header: () => msg('experiment.selectStatus'),
  cell: ({ row }) => <ExperimentSelection experiment={row.original} />,
}

function categoryColumns(
  mode: 'research' | 'backtest',
  historical = true,
): Array<ColumnDef<ExperimentSummary>> {
  const supplementary: Array<ColumnDef<ExperimentSummary>> = !historical
    ? []
    : mode === 'research'
      ? [
          {
            id: 'target',
            header: msg('experiment.declaredObjective'),
            cell: ({ row }: { row: { original: ExperimentSummary } }) => (
              <span className="block max-w-56 whitespace-normal">
                {row.original.research_targets.join('、') ||
                  msg('experiment.noLabelOrLegacyEvaluationContract')}
              </span>
            ),
          },
        ]
      : [
          {
            id: 'validationSharpe',
            accessorFn: (row: ExperimentSummary) =>
              row.variant_count > 1
                ? (row.representative_variant?.validation_sharpe_ratio ?? undefined)
                : undefined,
            sortUndefined: 'last' as const,
            header: ({ column }) => (
              <DataTableColumnHeader column={column} title={msg('experiment.historicalSelectionSharpe')} />
            ),
            cell: ({ getValue }) => (
              <span className="font-mono tabular-nums">{formatNumber(getValue<number | undefined>())}</span>
            ),
          },
        ]
  return [
    columns[0],
    columns[1],
    columns[5],
    ...(mode === 'research' ? researchMetricColumns : backtestMetricColumns),
    ...experimentContextColumns(),
    ...columns.slice(2, 5),
    ...(historical ? [selectionColumn] : []),
    ...supplementary,
    {
      accessorKey: 'variant_count',
      header: ({ column }) => (
        <DataTableColumnHeader column={column} title={msg('experiment.parameterSet')} />
      ),
      cell: ({ row }) => (
        <span>
          {row.original.completed_variant_count}/{row.original.variant_count}
        </span>
      ),
    },
    {
      accessorKey: 'created_at',
      header: ({ column }) => <DataTableColumnHeader column={column} title={msg('experiment.created')} />,
      cell: ({ row }) => formatDate(row.original.created_at),
    },
  ]
}

function ComparisonHeader({ items }: { items: ColoredComparisonItem[] }) {
  useLocale()
  return (
    <TableRow>
      <TableHead className="sticky left-0 z-10 min-w-64 bg-background">{msg('common.metric')}</TableHead>
      {items.map(({ item, color }) => (
        <TableHead key={item.experiment_id} className="min-w-56 whitespace-normal align-top">
          <div className="flex items-start gap-2">
            <span className="mt-1.5 size-2.5 shrink-0 rounded-full" style={{ backgroundColor: color }} />
            <div>
              <Link
                className="font-medium text-foreground hover:underline"
                to="/experiments/$experimentId"
                params={{ experimentId: item.experiment_id }}
              >
                {item.experiment_name}
              </Link>
              <div className="mt-1 text-xs font-normal text-muted-foreground">
                {item.strategy_name}
                {item.selection_status !== 'single' && ` · ${item.variant.variant_key}`}
                {item.variant.metrics?.posthoc && <div>{annualBasis(item.variant.metrics)}</div>}
              </div>
              <code
                className="mt-1 block text-[10px] font-normal text-muted-foreground"
                title={item.experiment_id}
              >
                …{item.experiment_id.slice(-8)}
              </code>
            </div>
          </div>
        </TableHead>
      ))}
    </TableRow>
  )
}

function MetricComparisonTable({
  items,
  group,
}: {
  items: ColoredComparisonItem[]
  group: keyof typeof metricGroupLabels
}) {
  const definitions = metricDefinitions.filter(
    (metric) =>
      metric.group === group &&
      (!metric.key.startsWith('native_') ||
        items.some(({ item }) => item.variant.metrics?.[metric.key] != null)),
  )
  return (
    <div>
      <h3 className="mb-2 text-sm font-medium">{metricGroupLabels[group]}</h3>
      <div className="overflow-x-auto">
        <Table>
          <TableHeader>
            <ComparisonHeader items={items} />
          </TableHeader>
          <TableBody>
            {definitions.map((metric) => (
              <TableRow key={metric.key}>
                <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                  {metric.label}
                </TableCell>
                {items.map(({ item }) => (
                  <TableCell
                    className={`text-right font-mono font-medium tabular-nums ${marketMetricClass(metric.key, displayMetrics(item.variant.metrics)?.[metric.key])}`}
                    key={item.experiment_id}
                  >
                    {formatMetric(
                      displayMetrics(item.variant.metrics)?.[metric.key],
                      metric.kind,
                      item.variant.metrics?.currency ?? null,
                    )}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  )
}

function ResearchComparisonTable({ items }: { items: ColoredComparisonItem[] }) {
  useLocale()
  return (
    <div>
      <h3 className="mb-2 text-sm font-medium">{msg('experiment.factorStatistics')}</h3>
      <div className="overflow-x-auto">
        <Table>
          <TableHeader>
            <ComparisonHeader items={items} />
          </TableHeader>
          <TableBody>
            <TableRow>
              <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                {msg('experiment.historicalSelectionBasis')}
              </TableCell>
              {items.map(({ item }) => (
                <TableCell className="whitespace-normal" key={item.experiment_id}>
                  {item.selection_status === 'single'
                    ? msg('common.singleConfiguration')
                    : item.selection
                      ? msg('experiment.historicalRange', {
                          v0: humanLabel(String(item.selection.metric)),
                          v1: String(item.selection.stage ?? msg('experiment.legacyPath')),
                          v2: String(item.selection.label_key ?? msg('experiment.unknownLabel')),
                        })
                      : msg('experiment.noSelectionRuleDefaultViewOnly')}
                  <div>{humanLabel(item.selection_status)}</div>
                </TableCell>
              ))}
            </TableRow>
            <TableRow>
              <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                {msg('experiment.historicalSelectionMetric')}
              </TableCell>
              {items.map(({ item }) => (
                <TableCell className="font-mono font-medium tabular-nums" key={item.experiment_id}>
                  {formatNumber(item.variant.research_metric)}
                </TableCell>
              ))}
            </TableRow>
            <TableRow>
              <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                {msg('experiment.validCorrelationPeriods')}
              </TableCell>
              {items.map(({ item }) => (
                <TableCell className="font-mono font-medium tabular-nums" key={item.experiment_id}>
                  {item.variant.research_sample_count ?? '—'}
                </TableCell>
              ))}
            </TableRow>
          </TableBody>
        </Table>
      </div>
    </div>
  )
}

/** 只输出共同观测区间重新归一化的数值，不复制表格、名称或文档元数据。 */
function downloadSummary(items: ComparisonItem[]) {
  const summary = items.map(({ curve, curve_basis }) => ({
    start: z.iso.date().parse(curve[0].date),
    end: z.iso.date().parse(curve[curve.length - 1].date),
    basis: z.enum(['daily_equity', 'realized_balance', 'mt5_daily_equity']).parse(curve_basis),
    cumulative_return_percent: z.number().parse(curve[curve.length - 1].cumulative_return_percent),
    max_drawdown_percent: curve.reduce(
      (low, point) => Math.min(low, z.number().parse(point.drawdown_percent)),
      0,
    ),
  }))
  const file = new Blob([JSON.stringify({ common_observations: summary }, null, 2)], {
    type: 'application/json',
  })
  const link = document.createElement('a')
  link.href = URL.createObjectURL(file)
  link.download = 'qrs-summary.json'
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1000)
}

export function ComparisonView({ comparison }: { comparison: ResultComparison }) {
  useLocale()
  const [benchmark, setBenchmark] = useState('')
  const baseline = comparison.items.find((i) => i.experiment_id === benchmark && i.mode === 'backtest')
  const ordered = baseline ? [baseline, ...comparison.items.filter((i) => i !== baseline)] : comparison.items
  const differences = [...new Set(ordered.flatMap((i) => Object.keys(i.variant.parameters)))].filter(
    (key) => new Set(ordered.map((i) => JSON.stringify(i.variant.parameters[key]))).size > 1,
  )
  const coloredItems = ordered.map((item, index) => ({
    item,
    color: comparisonColors[index],
  }))
  const backtests = coloredItems.filter(({ item }) => item.mode === 'backtest')
  const research = coloredItems.filter(({ item }) => item.mode === 'research')
  const curves = backtests.filter(({ item }) => item.curve.length > 0)
  const ComparisonStatusIcon = comparison.comparable ? CheckCircle2 : CircleAlert
  const curveName = (item: ComparisonItem) =>
    item.curve_basis === 'realized_balance'
      ? msg('experiment.realizedBalance', { v0: item.experiment_name })
      : item.experiment_name
  const returnSeries = curves.map(({ item, color }) => ({
    id: item.experiment_id,
    name: curveName(item),
    color,
    data: item.curve.map((point) => ({ date: point.date, value: point.cumulative_return_percent })),
  }))
  const drawdownSeries = curves.map(({ item, color }) => ({
    id: item.experiment_id,
    name: curveName(item),
    color,
    data: item.curve.map((point) => ({ date: point.date, value: point.drawdown_percent })),
  }))
  return (
    <div className="space-y-8">
      {ordered.length > 0 &&
        ordered.every(
          (item) =>
            item.mode === 'backtest' &&
            item.curve_basis &&
            item.curve.length >= 2 &&
            item.curve.every((point) => z.iso.date().safeParse(point.date).success),
        ) && (
          <Button variant="outline" size="sm" onClick={() => downloadSummary(ordered)}>
            {msg('experiment.exportSummary')}
          </Button>
        )}
      {backtests.length > 1 && (
        <div className="space-y-3">
          <label className="flex items-center gap-3 text-sm">
            {msg('experiment.referenceColumn')}
            <select
              className="max-w-64 rounded border bg-background p-1"
              value={baseline?.experiment_id ?? ''}
              onChange={(e) => setBenchmark(e.target.value)}
            >
              <option value="">{msg('experiment.selectionOrder')}</option>
              {backtests.map(({ item }) => (
                <option key={item.experiment_id} value={item.experiment_id}>
                  {item.strategy_id === 'equal_weight_buy_hold' ? msg('experiment.buyAndHold') : ''}
                  {item.experiment_name} · {item.experiment_id}
                </option>
              ))}
            </select>
          </label>
          {differences.length ? (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr>
                    <th className="sticky left-0 bg-background py-2 pr-3 whitespace-nowrap">
                      {msg('experiment.parameterDifferences')}
                    </th>
                    {ordered.map((i) => (
                      <th className="min-w-36 max-w-64 px-2 py-2 align-top" key={i.experiment_id}>
                        {i === baseline ? msg('experiment.benchmark') : ''}
                        {i.experiment_name}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {differences.map((key) => (
                    <tr key={key} className="border-t">
                      <td className="sticky left-0 max-w-40 bg-background py-2 pr-3 break-all">{key}</td>
                      {ordered.map((i) => (
                        <td className="max-w-60 px-2 break-all" key={i.experiment_id}>
                          {JSON.stringify(i.variant.parameters[key]) ?? '—'}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="text-sm text-muted-foreground">
              {msg('experiment.selectedConfigurationsHaveIdenticalParameters')}
            </div>
          )}
        </div>
      )}
      {comparison.overlap_start && (
        <p className="text-xs text-muted-foreground">
          {msg('experiment.sharedPeriodToReturnsRebasedAtThe', {
            v0: comparison.overlap_start,
            v1: comparison.overlap_end,
          })}
        </p>
      )}
      <div
        className={`flex items-start gap-2 border-l-2 px-4 py-3 text-sm ${comparison.comparable ? 'border-emerald-500 text-emerald-700 dark:text-emerald-400' : 'border-amber-500 text-amber-700 dark:text-amber-400'}`}
      >
        <ComparisonStatusIcon className="mt-0.5 size-4 shrink-0" />
        <div>
          <div className="font-medium">
            {comparison.comparable ? msg('experiment.directlyComparable') : msg('experiment.referenceOnly')}
          </div>
          {comparison.comparable ? (
            <div>{msg('experiment.frozenDataDatesObjectivesStagesSegmentsAnd')}</div>
          ) : (
            comparison.differences.map((item) => <div key={item}>{item}</div>)
          )}
        </div>
      </div>
      {backtests.length > 0 && (
        <DataTable
          data={backtests.map(({ item }) => ({
            id: item.experiment_id,
            experiment: item.experiment_name,
            engine: String(item.engine.engine_id ?? '—'),
            evidence:
              item.engine.evidence_tier === 'reconciled_daily_equity'
                ? msg('experiment.reconciledClosingEquity')
                : item.engine.evidence_tier === 'trades_only'
                  ? msg('experiment.fillsOnly')
                  : '—',
            cost: formatComparisonTerms(
              (item.engine.comparison as Record<string, unknown> | undefined)?.cost_model ?? null,
            ),
            performance: formatComparisonTerms(
              (item.engine.comparison as Record<string, unknown> | undefined)?.performance ?? null,
            ),
          }))}
          columns={[
            { accessorKey: 'experiment', header: msg('terms.experiment') },
            { accessorKey: 'engine', header: msg('common.engine') },
            { accessorKey: 'evidence', header: msg('experiment.evidenceLevel') },
            {
              accessorKey: 'cost',
              header: msg('common.feeBasis'),
              cell: ({ getValue }) => (
                <span className="block max-w-lg whitespace-normal">{String(getValue())}</span>
              ),
            },
            {
              accessorKey: 'performance',
              header: msg('experiment.annualizationBasis'),
              cell: ({ getValue }) => (
                <span className="block max-w-md whitespace-normal">{String(getValue())}</span>
              ),
            },
          ]}
          getRowId={(row) => row.id}
        />
      )}
      {backtests.length > 0 && (
        <div className="space-y-7">
          <div>
            <h3 className="text-sm font-medium">{msg('experiment.backtestResults')}</h3>
          </div>
          {(['performance', 'activity', 'cost'] as const).map((group) => (
            <MetricComparisonTable key={group} items={backtests} group={group} />
          ))}
          {curves.length > 0 && (
            <div className="grid gap-8 xl:grid-cols-2">
              <div>
                <h3 className="mb-3 text-sm font-medium">{msg('terms.cumulativeReturn2')}</h3>
                <TradingChart percentage series={returnSeries} />
              </div>
              <div>
                <h3 className="mb-3 text-sm font-medium">{msg('terms.drawdown')}</h3>
                <TradingChart percentage series={drawdownSeries} />
              </div>
            </div>
          )}
        </div>
      )}
      {research.length > 0 && <ResearchComparisonTable items={research} />}
    </div>
  )
}

export function ExperimentsPage() {
  const search = useSearch({ from: '/experiments' })
  const mode = search.mode ?? 'backtest'
  return <CategoryExperimentsPage key={mode} mode={mode} />
}

/** 需要人工决定时，浏览默认项没有比较资格。 */
function comparisonVariant(row: ExperimentSummary) {
  if (row.integrity_status !== 'ok' || row.selection_status === 'manual_required') return null
  return row.representative_variant ?? row.browser_variant
}

const identity = z.string().min(1).max(512)
const selectionSchema = z
  .array(z.object({ id: identity, variant: identity, run: identity }))
  .max(8)
  .refine((items) => new Set(items.map(({ id }) => id)).size === items.length)

function CategoryExperimentsPage({ mode }: { mode: 'research' | 'backtest' }) {
  useLocale()
  const { compare } = useSearch({ from: '/experiments' })
  const parsed = selectionSchema.safeParse(compare === undefined ? [] : compare)
  const choices = parsed.success ? parsed.data : []
  const selected = choices.map(({ id }) => id)
  const selection: RowSelectionState = Object.fromEntries(selected.map((id) => [id, true]))
  const navigate = useNavigate()
  const [pagination, setPagination] = useState<PaginationState>({ pageIndex: 0, pageSize: 20 })
  const [columnFilters, setColumnFilters] = useState<ColumnFiltersState>([])
  const [globalFilter, setGlobalFilter] = useState('')
  const [sorting, setSorting] = useState<SortingState>([{ id: 'created_at', desc: true }])
  const [period, setPeriod] = useState({ start: '', end_exclusive: '' })
  const [group, setGroup] = useState('')
  const [tag, setTag] = useState('')
  const keyword = useDeferredValue(globalFilter)
  const filterNames: Record<string, string> = {
    strategy_name: 'strategy_id',
    status: 'status',
    source_id: 'source_id',
    functionalKind: 'functional_kind',
    businessFamily: 'business_family',
  }
  const filters: Record<string, string | number> = {
    offset: pagination.pageIndex * pagination.pageSize,
    limit: pagination.pageSize,
    q: keyword,
    group,
    tag,
    ...period,
    sort_by: sorting[0]?.id ?? 'created_at',
    sort_desc: String(sorting[0]?.desc ?? true),
  }
  columnFilters.forEach((filter) => {
    filters[filterNames[filter.id]] = (filter.value as string[]).join(',')
  })
  const query = useQuery({
    ...experimentsQuery(mode, filters),
    placeholderData: keepPreviousData,
  })
  const rows = query.data?.items ?? []
  const resetPage = () => setPagination((current) => ({ ...current, pageIndex: 0 }))
  const facets = query.data?.facets
  const serverFilters = [
    ...experimentFilters,
    {
      columnId: 'strategy_name',
      title: msg('terms.strategy'),
      options: (facets?.strategies ?? []).map(([value, label]) => ({ value, label })),
    },
    {
      columnId: 'source_id',
      title: msg('experiment.dataSource'),
      options: (facets?.sources ?? []).map((value) => ({ value, label: value })),
    },
  ]
  const server = {
    total: query.data?.total ?? 0,
    pagination,
    sorting,
    columnFilters,
    globalFilter,
    onPaginationChange: (next: PaginationState) =>
      setPagination({
        ...next,
        pageIndex: next.pageSize === pagination.pageSize ? next.pageIndex : 0,
      }),
    onSortingChange: (next: SortingState) => {
      setSorting(next)
      resetPage()
    },
    onColumnFiltersChange: (next: ColumnFiltersState) => {
      setColumnFilters(next)
      resetPage()
    },
    onGlobalFilterChange: (next: string) => {
      setGlobalFilter(next)
      resetPage()
    },
  }
  function setSelection(next: RowSelectionState) {
    const retained = choices.filter(({ id }) => next[id])
    for (const id of Object.keys(next)) {
      if (!next[id] || selection[id] || retained.length >= 8) continue
      const row = rows.find((item) => item.experiment_id === id)
      const variant = row && comparisonVariant(row)
      if (!variant?.result_run_id) continue
      retained.push({ id, variant: variant.variant_key, run: variant.result_run_id })
    }
    void navigate({
      to: '/experiments',
      search: { mode, compare: retained.length ? retained : undefined },
      replace: true,
      resetScroll: false,
    })
  }
  const comparison = useQuery({
    queryKey: ['comparison', mode, choices],
    queryFn: async ({ signal }) => {
      const result = await api.comparison(
        selected,
        signal,
        choices.map((item) => item.variant),
      )
      const matches = result.items.every((item, index) => {
        const choice = choices[index]
        return (
          choice &&
          item.mode === mode &&
          item.selection_status !== 'manual_required' &&
          item.experiment_id === choice.id &&
          item.variant.variant_key === choice.variant &&
          item.variant.result_run_id === choice.run
        )
      })
      if (result.items.length !== choices.length || !matches) throw new Error(msg('experiment.reselect'))
      return result
    },
    enabled: selected.length > 0,
    retry: false,
    gcTime: 0,
  })
  const toolbarFilters = (
    <>
      <div className="flex items-center gap-3 text-sm">
        <label>
          {msg('experiment.start')}
          <Input
            aria-label={msg('experiment.start')}
            type="date"
            value={period.start}
            onChange={(event) => {
              setPeriod((current) => ({ ...current, start: event.target.value }))
              resetPage()
            }}
          />
        </label>
        <label>
          {msg('experiment.endExclusive')}
          <Input
            aria-label={msg('experiment.end')}
            type="date"
            value={period.end_exclusive}
            onChange={(event) => {
              setPeriod((current) => ({ ...current, end_exclusive: event.target.value }))
              resetPage()
            }}
          />
        </label>
        <span className="text-muted-foreground">
          {msg('experiment.total', { v0: query.data?.total ?? '…' })}
        </span>
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <label className="text-sm">
          {msg('experiment.comparisonGroup')}
          <Input
            aria-label={msg('experiment.comparisonGroup')}
            value={group}
            onChange={(event) => {
              setGroup(event.target.value)
              setSelection({})
              resetPage()
            }}
          />
        </label>
        <label className="text-sm">
          {msg('common.label')}
          <Input
            aria-label={msg('experiment.experimentTags')}
            value={tag}
            onChange={(event) => {
              setTag(event.target.value)
              setSelection({})
              resetPage()
            }}
          />
        </label>
        <Button
          variant="outline"
          disabled={
            !(group || tag) ||
            !query.data ||
            query.data.total < 1 ||
            query.data.total > 8 ||
            rows.some((row) => !comparisonVariant(row)?.result_run_id)
          }
          onClick={() => setSelection(Object.fromEntries(rows.map((row) => [row.experiment_id, true])))}
        >
          {msg('experiment.compareGroupUpTo8')}
        </Button>
      </div>
    </>
  )
  return (
    <>
      <PageHeader
        title={mode === 'research' ? msg('terms.factorExperiments') : msg('terms.strategyBacktests')}
        actions={
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <GitCompareArrows className="size-4" />
            {msg('experiment.selected8', { v0: selected.length })}
          </div>
        }
      />

      <Section
        title={
          mode === 'research' ? msg('experiment.factorExperiments') : msg('experiment.strategyBacktests')
        }
      >
        {query.isPending ? (
          <LoadingState>{msg('experiment.loadingExperimentSummaries')}</LoadingState>
        ) : query.isError && !query.data ? null : query.data ? (
          <DataTable
            columns={categoryColumns(
              mode,
              rows.some((row) => row.variant_count > 1),
            )}
            data={rows}
            server={server}
            toolbarFilters={toolbarFilters}
            onResetToolbarFilters={
              period.start || period.end_exclusive || group || tag
                ? () => {
                    setPeriod({ start: '', end_exclusive: '' })
                    setGroup('')
                    setTag('')
                    setSelection({})
                    resetPage()
                  }
                : undefined
            }
            filters={serverFilters}
            searchPlaceholder={msg('experiment.searchExperimentsHypothesesOrStrategies')}
            getRowId={(row) => row.experiment_id}
            rowSelection={selection}
            onRowSelectionChange={setSelection}
            canSelectRow={(row) =>
              Boolean(selection[row.experiment_id]) ||
              (selected.length < 8 && Boolean(comparisonVariant(row)?.result_run_id))
            }
            onRowClick={(row) =>
              navigate({
                to: '/experiments/$experimentId',
                params: { experimentId: row.experiment_id },
              })
            }
          />
        ) : (
          <EmptyState>{msg('experiment.noExperimentsInThisCategory')}</EmptyState>
        )}
      </Section>
      {compare !== undefined && (
        <div className="flex items-center gap-2">
          {(!parsed.success || comparison.isError) && <span role="alert">{msg('experiment.reselect')}</span>}
          <Button size="sm" variant="outline" onClick={() => setSelection({})}>
            {msg('experiment.resetCompare')}
          </Button>
        </div>
      )}
      {selected.length >= 2 && (
        <Button
          className="fixed bottom-6 left-1/2 z-30 -translate-x-1/2 shadow-md"
          onClick={() => document.getElementById('selected-comparison')?.scrollIntoView({ block: 'start' })}
        >
          {msg('experiment.compare', { v0: selected.length })}
        </Button>
      )}
      {selected.length > 0 && (
        <div id="selected-comparison" className="scroll-mt-16 pb-20">
          <Section title={msg('experiment.compareResults')}>
            {comparison.isSuccess ? (
              <ComparisonView comparison={comparison.data} />
            ) : comparison.isPending ? (
              <LoadingState>{msg('experiment.preparingComparison')}</LoadingState>
            ) : null}
            <QueryError error={comparison.error as Error | null} />
          </Section>
        </div>
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}
