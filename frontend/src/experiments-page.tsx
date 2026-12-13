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
import {
  formatComparisonTerms,
  formatDate,
  formatMetric,
  formatNumber,
  humanLabel,
  metricDefinitions,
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
  performance: '绩效指标',
  activity: '交易活动',
  cost: '交易成本',
} as const

type ComparisonItem = ResultComparison['items'][number]
type ColoredComparisonItem = { item: ComparisonItem; color: string }

const experimentFilters = [
  {
    columnId: 'functionalKind',
    title: '功能类型',
    options: ['independent', 'composite'].map((value) => ({
      value,
      label: humanLabel(value),
    })),
  },
  {
    columnId: 'businessFamily',
    title: '业务标签',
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
    title: '状态',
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
    header: ({ column }) => <DataTableColumnHeader column={column} title="研究" />,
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
    header: '策略',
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
          <span>因子研究</span>
        )}
      </div>
    ),
  },
  {
    id: 'functionalKind',
    accessorFn: (row) => row.strategy_functional_kind,
    header: '功能类型',
    cell: ({ row }) => <Badge variant="secondary">{humanLabel(row.original.strategy_functional_kind)}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    id: 'businessFamily',
    accessorFn: (row) => row.strategy_business_family ?? 'other',
    header: '业务标签',
    cell: ({ row }) => <Badge variant="outline">{humanLabel(row.original.strategy_business_family)}</Badge>,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
  {
    accessorKey: 'status',
    header: '状态',
    cell: ({ row }) => <StatusBadge status={row.original.status} />,
    filterFn: (row, id, values: string[]) => values.includes(row.getValue(id)),
  },
]

const selectionColumn: ColumnDef<ExperimentSummary> = {
  id: 'selection',
  header: '选择状态',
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
            header: '声明目标',
            cell: ({ row }: { row: { original: ExperimentSummary } }) => (
              <span className="block max-w-56 whitespace-normal">
                {row.original.research_targets.join('、') || '无标签或旧评价合同'}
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
            header: ({ column }) => <DataTableColumnHeader column={column} title="历史选择夏普" />,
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
      header: ({ column }) => <DataTableColumnHeader column={column} title="参数方案" />,
      cell: ({ row }) => (
        <span>
          {row.original.completed_variant_count}/{row.original.variant_count}
        </span>
      ),
    },
    {
      accessorKey: 'created_at',
      header: ({ column }) => <DataTableColumnHeader column={column} title="创建日期" />,
      cell: ({ row }) => formatDate(row.original.created_at),
    },
  ]
}

function ComparisonHeader({ items }: { items: ColoredComparisonItem[] }) {
  return (
    <TableRow>
      <TableHead className="sticky left-0 z-10 min-w-64 bg-background">指标</TableHead>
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
  const definitions = metricDefinitions.filter((metric) => metric.group === group)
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
                    className={`text-right font-mono font-medium tabular-nums ${marketMetricClass(metric.key, item.variant.metrics?.[metric.key])}`}
                    key={item.experiment_id}
                  >
                    {formatMetric(
                      item.variant.metrics?.[metric.key] as number | null | undefined,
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
  return (
    <div>
      <h3 className="mb-2 text-sm font-medium">因子统计指标</h3>
      <div className="overflow-x-auto">
        <Table>
          <TableHeader>
            <ComparisonHeader items={items} />
          </TableHeader>
          <TableBody>
            <TableRow>
              <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                历史选择口径
              </TableCell>
              {items.map(({ item }) => (
                <TableCell className="whitespace-normal" key={item.experiment_id}>
                  {item.selection_status === 'single'
                    ? '单方案'
                    : item.selection
                      ? `${humanLabel(String(item.selection.metric))} / ${String(item.selection.stage ?? '旧路径')} / ${String(item.selection.label_key ?? '未知标签')} / 历史日期切片`
                      : '未声明选择规则，仅浏览默认'}
                  <div>{humanLabel(item.selection_status)}</div>
                </TableCell>
              ))}
            </TableRow>
            <TableRow>
              <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                历史选择指标
              </TableCell>
              {items.map(({ item }) => (
                <TableCell className="font-mono font-medium tabular-nums" key={item.experiment_id}>
                  {formatNumber(item.variant.research_metric)}
                </TableCell>
              ))}
            </TableRow>
            <TableRow>
              <TableCell className="sticky left-0 z-10 bg-background text-muted-foreground">
                有效相关期数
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

export function ComparisonView({ comparison }: { comparison: ResultComparison }) {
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
    item.curve_basis === 'realized_balance' ? `${item.experiment_name}（已实现余额）` : item.experiment_name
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
      {backtests.length > 1 && (
        <div className="space-y-3">
          <label className="flex items-center gap-3 text-sm">
            基准列
            <select
              className="max-w-64 rounded border bg-background p-1"
              value={baseline?.experiment_id ?? ''}
              onChange={(e) => setBenchmark(e.target.value)}
            >
              <option value="">按勾选顺序</option>
              {backtests.map(({ item }) => (
                <option key={item.experiment_id} value={item.experiment_id}>
                  {item.strategy_id === 'equal_weight_buy_hold' ? '买入持有 · ' : ''}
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
                    <th className="sticky left-0 bg-background py-2 pr-3 whitespace-nowrap">参数差异</th>
                    {ordered.map((i) => (
                      <th className="min-w-36 max-w-64 px-2 py-2 align-top" key={i.experiment_id}>
                        {i === baseline ? '基准 · ' : ''}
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
            <div className="text-sm text-muted-foreground">所选方案参数相同</div>
          )}
        </div>
      )}
      {comparison.overlap_start && (
        <p className="text-xs text-muted-foreground">
          共同观察区间：{comparison.overlap_start} 至 {comparison.overlap_end}
          ，收益按共同区间首个观测点归零定基。
        </p>
      )}
      <div
        className={`flex items-start gap-2 border-l-2 px-4 py-3 text-sm ${comparison.comparable ? 'border-emerald-500 text-emerald-700 dark:text-emerald-400' : 'border-amber-500 text-amber-700 dark:text-amber-400'}`}
      >
        <ComparisonStatusIcon className="mt-0.5 size-4 shrink-0" />
        <div>
          <div className="font-medium">{comparison.comparable ? '严格可比' : '参考比较'}</div>
          {comparison.comparable ? (
            <div>冻结数据、时间、评价目标、阶段、分段及适用成本口径一致。</div>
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
                ? '已验账日终权益'
                : item.engine.evidence_tier === 'trades_only'
                  ? '仅成交'
                  : '—',
            cost: formatComparisonTerms(
              (item.engine.comparison as Record<string, unknown> | undefined)?.cost_model ?? null,
            ),
            performance: formatComparisonTerms(
              (item.engine.comparison as Record<string, unknown> | undefined)?.performance ?? null,
            ),
          }))}
          columns={[
            { accessorKey: 'experiment', header: '实验' },
            { accessorKey: 'engine', header: '引擎' },
            { accessorKey: 'evidence', header: '证据等级' },
            {
              accessorKey: 'cost',
              header: '费用口径',
              cell: ({ getValue }) => (
                <span className="block max-w-lg whitespace-normal">{String(getValue())}</span>
              ),
            },
            {
              accessorKey: 'performance',
              header: '年化口径',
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
            <h3 className="text-sm font-medium">回测结果</h3>
          </div>
          {(['performance', 'activity', 'cost'] as const).map((group) => (
            <MetricComparisonTable key={group} items={backtests} group={group} />
          ))}
          {curves.length > 0 && (
            <div className="grid gap-8 xl:grid-cols-2">
              <div>
                <h3 className="mb-3 text-sm font-medium">累计收益率（Cumulative Return）</h3>
                <TradingChart percentage series={returnSeries} />
              </div>
              <div>
                <h3 className="mb-3 text-sm font-medium">回撤</h3>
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

function CategoryExperimentsPage({ mode }: { mode: 'research' | 'backtest' }) {
  const [selection, setSelection] = useState<RowSelectionState>({})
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
    queryKey: ['experiments', mode, filters],
    queryFn: ({ signal }) => api.experiments(signal, mode, filters),
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  })
  const rows = query.data?.items ?? []
  const resetPage = () => setPagination((current) => ({ ...current, pageIndex: 0 }))
  const facets = query.data?.facets
  const serverFilters = [
    ...experimentFilters,
    {
      columnId: 'strategy_name',
      title: '策略',
      options: (facets?.strategies ?? []).map(([value, label]) => ({ value, label })),
    },
    {
      columnId: 'source_id',
      title: '数据来源',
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
  const selected = Object.keys(selection)
    .filter((key) => selection[key])
    .slice(0, 8)
  const comparison = useQuery({
    queryKey: ['comparison', selected],
    queryFn: ({ signal }) => api.comparison(selected, signal),
    enabled: selected.length > 0,
    staleTime: Number.POSITIVE_INFINITY,
  })
  const toolbarFilters = (
    <>
      <div className="flex items-center gap-3 text-sm">
        <label>
          区间起点
          <Input
            aria-label="区间起点"
            type="date"
            value={period.start}
            onChange={(event) => {
              setPeriod((current) => ({ ...current, start: event.target.value }))
              resetPage()
            }}
          />
        </label>
        <label>
          区间终点（不含）
          <Input
            aria-label="区间终点"
            type="date"
            value={period.end_exclusive}
            onChange={(event) => {
              setPeriod((current) => ({ ...current, end_exclusive: event.target.value }))
              resetPage()
            }}
          />
        </label>
        <span className="text-muted-foreground">共 {query.data?.total ?? '…'} 项</span>
      </div>
      <div className="flex flex-wrap items-end gap-3">
        <label className="text-sm">
          对照分组
          <Input
            aria-label="对照分组"
            value={group}
            onChange={(event) => {
              setGroup(event.target.value)
              setSelection({})
              resetPage()
            }}
          />
        </label>
        <label className="text-sm">
          标签
          <Input
            aria-label="实验标签"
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
            rows.some(
              (row) => row.integrity_status !== 'ok' || !(row.representative_variant ?? row.browser_variant),
            )
          }
          onClick={() => setSelection(Object.fromEntries(rows.map((row) => [row.experiment_id, true])))}
        >
          比较本组（最多 8 项）
        </Button>
      </div>
    </>
  )
  return (
    <>
      <PageHeader
        title={mode === 'research' ? '因子统计实验' : '策略回测实验'}
        actions={
          <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <GitCompareArrows className="size-4" />
            已选择 {selected.length}/8
          </div>
        }
      />

      <Section title={mode === 'research' ? '因子统计实验列表' : '策略回测实验列表'}>
        {query.isPending ? (
          <LoadingState>正在读取实验摘要…</LoadingState>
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
            searchPlaceholder="按实验、假设或策略搜索…"
            getRowId={(row) => row.experiment_id}
            rowSelection={selection}
            onRowSelectionChange={(next) => setSelection(Object.fromEntries(Object.entries(next).slice(-8)))}
            canSelectRow={(row) =>
              row.integrity_status === 'ok' && Boolean(row.representative_variant ?? row.browser_variant)
            }
            onRowClick={(row) =>
              navigate({
                to: '/experiments/$experimentId',
                params: { experimentId: row.experiment_id },
              })
            }
          />
        ) : (
          <EmptyState>尚无该类别的实验。</EmptyState>
        )}
      </Section>
      {selected.length >= 2 && (
        <Button
          className="fixed bottom-6 left-1/2 z-30 -translate-x-1/2 shadow-md"
          onClick={() => document.getElementById('selected-comparison')?.scrollIntoView({ block: 'start' })}
        >
          查看对比 · {selected.length} 项
        </Button>
      )}
      {selected.length > 0 && (
        <div id="selected-comparison" className="scroll-mt-16 pb-20">
          <Section title="结果比较">
            {comparison.data ? (
              <ComparisonView comparison={comparison.data} />
            ) : comparison.isPending ? (
              <LoadingState>正在整理比较结果…</LoadingState>
            ) : null}
            <QueryError error={comparison.error as Error | null} />
          </Section>
        </div>
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}
