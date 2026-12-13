import { msg, useMessages } from '@/lib/i18n'
import { RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import type { ColumnDef } from '@tanstack/react-table'
import { DataTable, DataTableColumnHeader } from '@/components/data-table'
import { LoadingState, EmptyState, PageHeader, QueryError, TagList } from '@/components/domain'
import { Badge } from '@/components/ui/badge'
import { api } from '@/lib/api'
import { descriptionSummary, formatDate, humanLabel } from '@/lib/format'
import type { StrategySummary } from '@/lib/schemas'

const strategyFilters = [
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
]

const columns: Array<ColumnDef<StrategySummary>> = [
  {
    accessorKey: 'name',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('terms.strategy')} />,
    cell: ({ row }) => (
      <div className="max-w-xl whitespace-normal">
        <Link
          className="font-medium hover:underline"
          to="/strategies/$strategyId"
          params={{ strategyId: row.original.strategy_id }}
        >
          {row.original.name}
        </Link>
        <div className="mt-1 line-clamp-2 text-xs text-muted-foreground">
          {descriptionSummary(row.original.description)}
        </div>
        <code className="mt-1 block text-[11px] text-muted-foreground">{row.original.strategy_id}</code>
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
    id: 'market',
    accessorFn: (row) => row.compatibility.markets.join('、'),
    getUniqueValues: (row) => row.compatibility.markets,
    header: () => msg('common.market'),
    cell: ({ row }) => <TagList values={row.original.compatibility.markets} />,
    filterFn: (row, id, values: string[]) =>
      values.some((value) => String(row.getValue(id)).split('、').includes(value)),
  },
  {
    id: 'frequency',
    accessorFn: (row) => row.compatibility.frequencies.join('、'),
    getUniqueValues: (row) => row.compatibility.frequencies,
    header: () => msg('experiment.frequency'),
    cell: ({ row }) => row.original.compatibility.frequencies.join('、'),
    filterFn: (row, id, values: string[]) =>
      values.some((value) => String(row.getValue(id)).split('、').includes(value)),
  },
  {
    accessorKey: 'backtest_engines',
    header: () => msg('common.executionSource'),
    cell: ({ row }) => row.original.backtest_engines.map((engine) => humanLabel(engine)).join('、'),
    getUniqueValues: (row) => [...row.backtest_engines],
    filterFn: 'arrIncludesSome',
  },
  {
    accessorKey: 'experiment_count',
    header: ({ column }) => (
      <DataTableColumnHeader column={column} title={msg('common.relatedExperiments')} />
    ),
    cell: ({ row }) => <span className="font-mono tabular-nums">{row.original.experiment_count}</span>,
  },
  {
    accessorKey: 'last_experiment_at',
    header: ({ column }) => <DataTableColumnHeader column={column} title={msg('common.latestExperiment')} />,
    cell: ({ row }) => formatDate(row.original.last_experiment_at),
  },
]

const dynamicOptions = (values: string[]) =>
  [...new Set(values)].sort().map((value) => ({ value, label: humanLabel(value) }))

export function StrategiesPage() {
  const msg = useMessages()
  const navigate = useNavigate()
  const query = useQuery({
    queryKey: ['strategies'],
    queryFn: ({ signal }) => api.strategies(signal),
    staleTime: 300_000,
  })
  const filters = useMemo(
    () => [
      ...strategyFilters,
      {
        columnId: 'market',
        title: msg('common.market'),
        options: dynamicOptions((query.data ?? []).flatMap((row) => row.compatibility.markets)),
      },
      {
        columnId: 'frequency',
        title: msg('experiment.frequency'),
        options: dynamicOptions((query.data ?? []).flatMap((row) => row.compatibility.frequencies)),
      },
      {
        columnId: 'backtest_engines',
        title: msg('common.executionSource'),
        options: dynamicOptions((query.data ?? []).flatMap((row) => row.backtest_engines)),
      },
    ],
    [msg, query.data],
  )
  return (
    <>
      <PageHeader
        title={msg('terms.strategyLibrary')}
        actions={
          <Button
            variant="ghost"
            size="icon-sm"
            aria-label={msg('experiment.refreshStrategies')}
            disabled={query.isFetching}
            onClick={() => void query.refetch()}
          >
            <RefreshCw className={query.isFetching ? 'animate-spin' : undefined} />
          </Button>
        }
      />
      {query.isPending ? (
        <LoadingState>{msg('experiment.loadingStrategies')}</LoadingState>
      ) : query.isError && !query.data ? null : query.data?.length ? (
        <DataTable
          columns={columns}
          data={query.data}
          filters={filters}
          searchPlaceholder={msg('experiment.searchNameIdOrDescription')}
          getRowId={(row) => row.strategy_id}
          onRowClick={(row) =>
            navigate({ to: '/strategies/$strategyId', params: { strategyId: row.strategy_id } })
          }
          initialSorting={[{ id: 'last_experiment_at', desc: true }]}
        />
      ) : (
        <EmptyState>{msg('experiment.noStrategyDefinitions')}</EmptyState>
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}
